"""Stage D-2 fix: conflict re-check replay + request fingerprint.

Concurrent same-key execute/rollback: the DB unique key and the
conditional version update make the business change happen once;
every legitimate duplicate must still receive the winner's persisted
result (not a bare 409). The key is bound to a fingerprint of kind,
plan, version, actor and business parameters: a different actor or
different parameters reusing the key is a 409 and never sees the
original result. SQLite file DB, threads and processes; PostgreSQL
concurrency remains unverified.
"""
import multiprocessing as mp
import os
import threading
import uuid
from concurrent.futures import ProcessPoolExecutor

import pytest
from sqlalchemy import func, inspect, select, text

os.environ["SUPPLYMIND_DATABASE_URL"] = "sqlite:////tmp/supplymind-test.db"

from fastapi.testclient import TestClient  # noqa: E402

from app import workflow  # noqa: E402
from app.db import init_db, make_engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    AuditLog, ExecutionRecord, Inventory, Plan, ProductionOrder)
from app.plans import PlanError, generate_and_persist_idempotent  # noqa: E402
from app.seed import seed  # noqa: E402

client = TestClient(app)


def _approved_plan(factory, key):
    with factory() as session:
        seed(session)
        order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.code == "WO-2027-001"))
        plans, _ = generate_and_persist_idempotent(
            session, order, created_by="planner",
            idempotency_key=key, scope="order:WO-2027-001")
        plan = plans[0]
        workflow.validate_plan(session, plan.id, "planner", plan.version)
        workflow.submit_plan(session, plan.id, "planner", plan.version)
        workflow.approve_plan(session, plan.id, "manager", plan.version)
        return plan.id, plan.version


def _inventory(factory):
    with factory() as session:
        return {(i.factory_id, i.material_id): (i.on_hand, i.allocated)
                for i in session.scalars(select(Inventory))}


def _record_count(factory, kind):
    with factory() as session:
        return session.scalar(select(func.count()).select_from(
            ExecutionRecord).where(ExecutionRecord.kind == kind))


def _concurrent(factory, fn, plan_id, key, version, workers):
    barrier = threading.Barrier(workers)
    results, errors = [], []

    def run():
        barrier.wait(timeout=30)
        try:
            with factory() as session:
                results.append(fn(session, plan_id, "manager", key, version))
        except Exception as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not any(t.is_alive() for t in threads)
    return results, errors


@pytest.mark.parametrize("workers", [2, 8])
def test_concurrent_execute_same_key_all_get_same_result(tmp_path, workers):
    factory = init_db(make_engine(f"sqlite:///{tmp_path}/c.db"))
    plan_id, version = _approved_plan(factory, f"fix-gen-{workers}")
    before = _inventory(factory)
    results, errors = _concurrent(
        factory, workflow.execute_plan, plan_id,
        f"fix-exec-{workers}", version, workers)
    assert errors == []
    assert len(results) == workers
    # Exactly one real execution; every duplicate replays its result.
    assert sum(r["idempotent_replay"] is False for r in results) == 1
    assert len({r["executed_actions"] for r in results}) == 1
    assert all(r["status"] == "EXECUTED" for r in results)
    assert _record_count(factory, "execute") == 1
    with factory() as session:
        plan = session.get(Plan, plan_id)
        assert plan.version == version + 1  # bumped once
        assert session.scalar(select(func.count()).select_from(AuditLog)
                              .where(AuditLog.action == "execute")) == 1
    assert _inventory(factory) != before  # applied, once (record count)


def test_concurrent_rollback_same_key_all_get_same_result(tmp_path):
    factory = init_db(make_engine(f"sqlite:///{tmp_path}/r.db"))
    plan_id, version = _approved_plan(factory, "fix-gen-rb")
    before = _inventory(factory)
    with factory() as session:
        workflow.execute_plan(session, plan_id, "manager",
                              "fix-exec-rb", version)
        rb_version = session.get(Plan, plan_id).version
    results, errors = _concurrent(
        factory, workflow.rollback_plan, plan_id,
        "fix-rb", rb_version, 8)
    assert errors == []
    assert sum(r["idempotent_replay"] is False for r in results) == 1
    assert len({r["rolled_back_actions"] for r in results}) == 1
    assert _record_count(factory, "rollback") == 1
    assert _inventory(factory) == before  # compensated exactly once


def _process_execute(args):
    db_path, plan_id, key, version = args
    factory = init_db(make_engine(f"sqlite:///{db_path}"))
    with factory() as session:
        return workflow.execute_plan(session, plan_id, "manager",
                                     key, version)


def test_dual_process_execute_same_key(tmp_path):
    db = tmp_path / "p.db"
    factory = init_db(make_engine(f"sqlite:///{db}"))
    plan_id, version = _approved_plan(factory, "fix-gen-proc")
    args = [(str(db), plan_id, "fix-exec-proc", version)] * 2
    with ProcessPoolExecutor(
            max_workers=2, mp_context=mp.get_context("fork")) as pool:
        results = list(pool.map(_process_execute, args, timeout=120))
    assert sum(r["idempotent_replay"] is False for r in results) == 1
    assert len({r["executed_actions"] for r in results}) == 1
    assert _record_count(factory, "execute") == 1


def test_same_key_different_actor_or_version_rejected(tmp_path):
    factory = init_db(make_engine(f"sqlite:///{tmp_path}/f.db"))
    plan_id, version = _approved_plan(factory, "fix-gen-fp")
    with factory() as session:
        workflow.execute_plan(session, plan_id, "manager",
                              "fix-fp", version)
        after = _inventory(factory)
        # Different actor, same key: 409, no result leaked, no re-run.
        with pytest.raises(workflow.ConflictError, match="幂等键已被其他"):
            workflow.execute_plan(session, plan_id, "other-manager",
                                  "fix-fp", version)
        # Same actor, different version parameter: 409.
        with pytest.raises(workflow.ConflictError, match="幂等键已被其他"):
            workflow.execute_plan(session, plan_id, "manager",
                                  "fix-fp", version + 1)
        # Same actor + same parameters: legitimate replay.
        replay = workflow.execute_plan(session, plan_id, "manager",
                                       "fix-fp", version)
        assert replay["idempotent_replay"] is True
        record = session.scalar(select(ExecutionRecord).where(
            ExecutionRecord.idempotency_key == "fix-fp"))
        assert record.request_fingerprint
        assert record.plan_version == version
    assert _inventory(factory) == after
    assert _record_count(factory, "execute") == 1


def test_generation_key_binds_exception_case_id(session):
    order = session.scalar(select(ProductionOrder).where(
        ProductionOrder.code == "WO-2027-001"))
    generate_and_persist_idempotent(
        session, order, created_by="planner",
        idempotency_key="fix-gen-exc", scope="order:WO-2027-001",
        exception_case_id=None)
    with pytest.raises(PlanError, match="幂等键已被其他"):
        generate_and_persist_idempotent(
            session, order, created_by="planner",
            idempotency_key="fix-gen-exc", scope="order:WO-2027-001",
            exception_case_id=5)


def test_api_fingerprint_mismatch_is_409():
    suffix = uuid.uuid4().hex[:8]  # shared test DB: fresh intent per run
    body = {"created_by": "planner",
            "idempotency_key": f"fix-api-gen-{suffix}"}
    plans = client.post("/orders/WO-2027-001/plans/generate",
                        json=body).json()["plans"]
    plan = plans[0]
    for verb, actor in (("validate", "planner"), ("submit", "planner"),
                        ("approve", "manager")):
        resp = client.post(f"/plans/{plan['id']}/{verb}", json={
            "actor": actor, "expected_version": plan["version"]})
        assert resp.status_code == 200, resp.text
        plan = resp.json()
    payload = {"actor": "manager", "idempotency_key": f"fix-api-exec-{suffix}",
               "expected_version": plan["version"]}
    first = client.post(f"/plans/{plan['id']}/execute", json=payload)
    assert first.status_code == 200, first.text
    replay = client.post(f"/plans/{plan['id']}/execute", json=payload)
    assert replay.status_code == 200
    assert replay.json()["idempotent_replay"] is True
    other = client.post(f"/plans/{plan['id']}/execute", json={
        **payload, "actor": "other-manager"})
    assert other.status_code == 409, other.text
    assert "executed_actions" not in other.text  # result not leaked
    # Restore shared test-DB state for later API tests.
    current = client.get(f"/plans/{plan['id']}").json()
    rolled = client.post(f"/plans/{plan['id']}/rollback", json={
        "actor": "manager", "idempotency_key": f"fix-api-rb-{suffix}",
        "expected_version": current["version"]})
    assert rolled.status_code == 200, rolled.text


def test_old_db_migration_and_legacy_replay(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path}/old.db")
    factory = init_db(engine)
    plan_id, version = _approved_plan(factory, "fix-gen-old")
    with factory() as session:
        workflow.execute_plan(session, plan_id, "manager",
                              "fix-old-exec", version)
    counts_before = _record_count(factory, "execute")
    inventory_before = _inventory(factory)
    # Roll schema back to the pre-fix shape (legacy record, no
    # fingerprint), then upgrade in place.
    with engine.begin() as conn:
        conn.execute(text(
            "ALTER TABLE execution_records DROP COLUMN request_fingerprint"))
        conn.execute(text(
            "ALTER TABLE execution_records DROP COLUMN plan_version"))
        conn.execute(text(
            "ALTER TABLE plan_generation_records "
            "DROP COLUMN exception_case_id"))
    factory = init_db(engine)
    columns = {c["name"] for c in inspect(engine).get_columns(
        "execution_records")}
    assert {"request_fingerprint", "plan_version"} <= columns
    assert _record_count(factory, "execute") == counts_before
    assert _inventory(factory) == inventory_before  # data intact
    with factory() as session:
        # Legacy record replays only for its recorded actor.
        replay = workflow.execute_plan(session, plan_id, "manager",
                                       "fix-old-exec", version)
        assert replay["idempotent_replay"] is True
        with pytest.raises(workflow.ConflictError, match="幂等键已被其他"):
            workflow.execute_plan(session, plan_id, "other-manager",
                                  "fix-old-exec", version)


def test_transaction_failure_leaves_no_record_and_retry_works(
        tmp_path, monkeypatch):
    factory = init_db(make_engine(f"sqlite:///{tmp_path}/t.db"))
    plan_id, version = _approved_plan(factory, "fix-gen-tx")
    before = _inventory(factory)
    real_transition = workflow._transition

    def boom(session, plan, verb, actor, expected_version=None):
        if verb == "execute":
            raise RuntimeError("simulated crash mid-transaction")
        return real_transition(session, plan, verb, actor, expected_version)

    monkeypatch.setattr(workflow, "_transition", boom)
    with factory() as session:
        with pytest.raises(RuntimeError, match="simulated crash"):
            workflow.execute_plan(session, plan_id, "manager",
                                  "fix-tx", version)
    monkeypatch.undo()
    # Nothing applied, no idempotency record occupying the key.
    assert _inventory(factory) == before
    assert _record_count(factory, "execute") == 0
    with factory() as session:
        result = workflow.execute_plan(session, plan_id, "manager",
                                       "fix-tx", version)
        assert result["idempotent_replay"] is False
        assert workflow.execute_plan(
            session, plan_id, "manager", "fix-tx",
            version)["idempotent_replay"] is True


def test_processing_response_when_winner_not_visible(tmp_path, monkeypatch):
    factory = init_db(make_engine(f"sqlite:///{tmp_path}/w.db"))
    plan_id, version = _approved_plan(factory, "fix-gen-wait")
    with factory() as session:
        workflow.execute_plan(session, plan_id, "manager",
                              "fix-wait-a", version)

    def conflict(*args, **kwargs):
        raise workflow.ConflictError("并发修改冲突: 方案已被其他操作更新")

    monkeypatch.setattr(workflow, "_execute_once", conflict)
    monkeypatch.setattr(workflow, "_REPLAY_POLL_ATTEMPTS", 3)
    with factory() as session:
        with pytest.raises(workflow.ConflictError, match="处理中"):
            workflow.execute_plan(session, plan_id, "manager",
                                  "fix-wait-b", version)

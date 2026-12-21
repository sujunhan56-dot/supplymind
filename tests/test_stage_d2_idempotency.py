"""Stage D-2: duplicate-submit protection and backend idempotency.

Three layers, asserted separately: frontend busy guard (static),
stable/intent idempotency keys (static), and backend enforcement --
plan generation replays by key without stacking drafts (new
plan_generation_records), execute/rollback keys distinguish action,
plan and version. Frontend disabling alone is never the guarantee.
"""
import os
import pathlib

import pytest
from sqlalchemy import func, select

os.environ["SUPPLYMIND_DATABASE_URL"] = "sqlite:////tmp/supplymind-test.db"

from fastapi.testclient import TestClient  # noqa: E402

from app import workflow  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Plan, PlanGenerationRecord, ProductionOrder  # noqa: E402
from app.plans import PlanError, generate_and_persist_idempotent  # noqa: E402

client = TestClient(app)
HTML = (pathlib.Path(__file__).parent.parent
        / "app" / "static" / "index.html").read_text(encoding="utf-8")


def _order(session):
    return session.scalar(select(ProductionOrder).where(
        ProductionOrder.code == "WO-2027-001"))


def _plan_count(session):
    return session.scalar(select(func.count()).select_from(Plan))


def test_generation_same_key_replays_without_stacking(session):
    order = _order(session)
    first, replayed1 = generate_and_persist_idempotent(
        session, order, created_by="planner",
        idempotency_key="d2-gen-1", scope="order:WO-2027-001")
    assert first and replayed1 is False
    count = _plan_count(session)
    # Double click / lost-response retry with the same intent key.
    second, replayed2 = generate_and_persist_idempotent(
        session, order, created_by="planner",
        idempotency_key="d2-gen-1", scope="order:WO-2027-001")
    assert replayed2 is True
    assert [p.id for p in second] == [p.id for p in first]
    assert _plan_count(session) == count  # no duplicate drafts
    assert session.scalar(select(func.count()).select_from(
        PlanGenerationRecord)) == 1


def test_generation_new_key_is_intentional_new_batch(session):
    order = _order(session)
    first, _ = generate_and_persist_idempotent(
        session, order, created_by="planner",
        idempotency_key="d2-gen-a", scope="order:WO-2027-001")
    second, replayed = generate_and_persist_idempotent(
        session, order, created_by="planner",
        idempotency_key="d2-gen-b", scope="order:WO-2027-001")
    assert replayed is False
    assert {p.id for p in second}.isdisjoint(p.id for p in first)


def test_generation_key_reuse_other_scope_or_creator_rejected(session):
    order = _order(session)
    generate_and_persist_idempotent(
        session, order, created_by="planner",
        idempotency_key="d2-gen-x", scope="order:WO-2027-001")
    count = _plan_count(session)
    with pytest.raises(PlanError, match="幂等键已被其他"):
        generate_and_persist_idempotent(
            session, order, created_by="planner",
            idempotency_key="d2-gen-x", scope="exception:EXC-1")
    with pytest.raises(PlanError, match="幂等键已被其他"):
        generate_and_persist_idempotent(
            session, order, created_by="manager",
            idempotency_key="d2-gen-x", scope="order:WO-2027-001")
    assert _plan_count(session) == count


def test_generation_api_replay_and_message():
    body = {"created_by": "planner", "idempotency_key": "d2-api-gen-1"}
    first = client.post("/orders/WO-2027-001/plans/generate", json=body)
    assert first.status_code == 200, first.text
    second = client.post("/orders/WO-2027-001/plans/generate", json=body)
    assert second.status_code == 200, second.text
    assert second.json()["idempotent_replay"] is True
    assert "未重复生成" in second.json()["message"]
    assert [p["id"] for p in second.json()["plans"]] == \
        [p["id"] for p in first.json()["plans"]]


def test_exception_generation_api_replay():
    excs = client.get("/workbench").json()["exceptions"]
    code = next(e["id"] for e in excs if e["order_code"] == "WO-2027-001")
    body = {"actor": "planner", "idempotency_key": "d2-api-exc-1"}
    first = client.post(f"/exceptions/{code}/plans/generate", json=body)
    assert first.status_code == 200, first.text
    second = client.post(f"/exceptions/{code}/plans/generate", json=body)
    assert second.status_code == 200, second.text
    assert second.json()["idempotent_replay"] is True
    assert [p["id"] for p in second.json()["generated_plans"]] == \
        [p["id"] for p in first.json()["generated_plans"]]


def test_execute_rollback_keys_distinguish_action_plan_version(session):
    order = _order(session)
    plans, _ = generate_and_persist_idempotent(
        session, order, created_by="planner",
        idempotency_key="d2-exec-gen", scope="order:WO-2027-001")
    plan = plans[0]
    workflow.validate_plan(session, plan.id, "planner", plan.version)
    workflow.submit_plan(session, plan.id, "planner", plan.version)
    workflow.approve_plan(session, plan.id, "manager", plan.version)
    exec_version = plan.version
    exec_key = f"ui-execute-plan{plan.id}-v{exec_version}"
    result = workflow.execute_plan(session, plan.id, "manager",
                                   exec_key, exec_version)
    assert result["idempotent_replay"] is False
    # Same stable key + same parameters retried (double click / lost
    # response): replay. The fingerprint binds the original version.
    replay = workflow.execute_plan(session, plan.id, "manager",
                                   exec_key, exec_version)
    assert replay["idempotent_replay"] is True
    # The execute key must not double as a rollback key.
    with pytest.raises(workflow.WorkflowError, match="幂等键已被其他操作使用"):
        workflow.rollback_plan(session, plan.id, "manager",
                               exec_key, plan.version)
    rb_version = plan.version
    rb_key = f"ui-rollback-plan{plan.id}-v{rb_version}"
    rolled = workflow.rollback_plan(session, plan.id, "manager",
                                    rb_key, rb_version)
    assert rolled["idempotent_replay"] is False
    assert workflow.rollback_plan(
        session, plan.id, "manager", rb_key,
        rb_version)["idempotent_replay"] is True


def test_frontend_busy_and_stable_keys():
    # Busy guard: same key in flight is ignored, buttons disabled.
    assert "async function withBusy(key,btn,fn)" in HTML
    assert "if(busyKeys.has(key))return;" in HTML
    assert "data-busy=" in HTML and "处理中…" in HTML
    # Execute/rollback key is stable per action+plan+version, never
    # a fresh timestamp per click.
    assert "`ui-${action}-plan${id}-v${plan.version}`" in HTML
    assert "ui-${action}-${id}-${Date.now()}" not in HTML
    # Generation / decision use one intent key, cleared only on
    # success so a failed/lost request retries with the same key.
    assert "function intentKey(scope)" in HTML
    assert "idempotency_key:intentKey(scope)" in HTML
    assert "clearIntent(scope)" in HTML
    assert '"ui-decision-"+code+"-"+Date.now()' not in HTML
    # Replay is surfaced to the user, not silently swallowed.
    assert "未重复生效" in HTML

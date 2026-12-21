"""Audit hardening: multi-attempt settlement, reserved TTL recovery,
per-attempt daily-cap pre-check. File SQLite, independent sessions,
fault injection. Mock/Fake only; no real model call."""
import datetime as dt
import threading
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, inspect, select, update
from sqlalchemy.orm import sessionmaker

from app.db import init_db
from app.llm import (AuditPersistenceError, BudgetExceeded,
                     BudgetPolicy, PricingConfig, RuntimeBudget,
                     SqlAlchemyAuditSink, governed_provider)
from app.llm.provider import LLMResult
from app.models import LLMCallRecord

MSG = [{"role": "user", "content": "x" * 80}]
PRICING = PricingConfig.from_dict({
    "pricing_version": "test-v1", "currency": "USD",
    "models": {"m1": {"input_price": 2, "output_price": 8,
                      "unit_tokens": 1_000_000,
                      "source": "test fixture, not a real price"}}})
USAGE = {"prompt_tokens": 1000, "completion_tokens": 500,
         "total_tokens": 1500}


class FakeReal:
    name = "fake-real"
    model = "m1"
    available = True

    def __init__(self):
        self.calls = 0

    def complete_structured(self, *, task, messages, schema_name,
                            max_output_tokens=None, timeout_s=None):
        self.calls += 1
        return LLMResult(payload={"a": 1}, provider=self.name,
                         model=self.model, usage=USAGE)


@pytest.fixture()
def factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/audit.db")
    return init_db(engine)


def _rows(factory):
    with factory() as s:
        rows = list(s.scalars(select(LLMCallRecord).order_by(
            LLMCallRecord.id)))
        for r in rows:
            s.expunge(r)
        return rows


def _budget(factory, **kw):
    return RuntimeBudget(BudgetPolicy(pricing=PRICING, **kw),
                         audit_sink=SqlAlchemyAuditSink(factory))


def _reserve(budget):
    return budget.reserve_logical_call(
        operation="extract_exception", messages=MSG,
        provider="fake-real", model="m1")


def _backdate(factory, logical_call_id, seconds=3600):
    old = dt.datetime.now(dt.timezone.utc).replace(
        tzinfo=None) - dt.timedelta(seconds=seconds)
    with factory() as s:
        s.execute(update(LLMCallRecord).where(
            LLMCallRecord.logical_call_id == logical_call_id)
            .values(created_at=old))
        s.commit()


def test_multi_attempt_each_settled_usage_only_on_success(factory):
    budget = _budget(factory)
    reservation = _reserve(budget)
    budget.mark_network_sent(reservation)
    assert budget.settle_attempt_error(
        reservation, 1, error_code="PROVIDER_TIMEOUT") is True
    # Duplicate settlement is an idempotent no-op.
    assert budget.settle_attempt_error(
        reservation, 1, error_code="OTHER") is False
    assert budget.reserve_attempt(reservation) == 2
    budget.mark_network_sent(reservation)
    budget.settle_success(reservation, USAGE)
    budget._finish_audit(reservation)
    budget._finish_audit(reservation)  # idempotent re-run
    first, second = _rows(factory)
    assert first.status == "error" and first.outcome_unknown is True
    assert first.input_tokens is None and first.output_tokens is None
    assert first.estimated_cost is None  # unknown, never zero/copied
    assert second.status == "success"
    assert second.input_tokens == 1000 and second.output_tokens == 500
    sink = SqlAlchemyAuditSink(factory)
    # Daily total = attempt1 reserved (unknown) + attempt2 actual.
    assert sink.daily_committed("USD") == (
        Decimal(first.reserved_cost) + Decimal(second.estimated_cost))


def test_superseded_attempt_without_explicit_settle_is_unknown(factory):
    budget = _budget(factory)
    reservation = _reserve(budget)
    budget.reserve_attempt(reservation)
    budget.settle_success(reservation, USAGE)
    budget._finish_audit(reservation)
    first, second = _rows(factory)
    assert first.status == "error" and first.estimated_cost is None
    assert first.input_tokens is None
    assert second.status == "success" and second.input_tokens == 1000


def test_ttl_recovery_releases_unsent_and_unknowns_sent(factory):
    budget = _budget(factory)
    unsent = _reserve(budget)
    sent = _reserve(budget)
    budget.mark_network_sent(sent)
    _backdate(factory, unsent.record.logical_call_id)
    _backdate(factory, sent.record.logical_call_id)
    sink = SqlAlchemyAuditSink(factory)
    result = sink.recover_stale_reserved(ttl_s=60)
    assert len(result["released_ids"]) == 1
    assert len(result["unknown_ids"]) == 1
    rows = {r.logical_call_id: r for r in _rows(factory)}
    released = rows[unsent.record.logical_call_id]
    unknown = rows[sent.record.logical_call_id]
    assert released.status == "released"
    assert released.recovery_reason == "reserved_ttl_not_sent"
    assert released.recovered_at is not None
    assert unknown.status == "unknown"
    assert unknown.outcome_unknown is True
    assert unknown.estimated_cost is None
    assert unknown.recovery_reason == "reserved_ttl_sent_unknown"
    # Sent-unknown keeps its reserved cost in the daily ledger;
    # released does not.
    assert sink.daily_committed("USD") == Decimal(unknown.reserved_cost)
    # Repeated recovery is idempotent.
    again = sink.recover_stale_reserved(ttl_s=60)
    assert again == {"released_ids": [], "unknown_ids": []}


def test_reserve_attempt_rechecks_daily_cap_before_network(factory):
    # One attempt's reservation fits the cap; the second attempt's
    # independent pre-check must reject before any network call.
    budget = _budget(factory, daily_cost_cap=0.01)
    reservation = _reserve(budget)
    budget.mark_network_sent(reservation)
    budget.settle_attempt_error(
        reservation, 1, error_code="PROVIDER_TIMEOUT")
    with pytest.raises(BudgetExceeded) as exc:
        budget.reserve_attempt(reservation)
    assert exc.value.reason == "daily_cost_limit"
    assert [r.attempt_no for r in _rows(factory)] == [1]
    assert reservation.record.attempts == 1


def test_concurrent_settle_vs_recovery_single_transition(factory):
    budget = _budget(factory)
    reservation = _reserve(budget)
    budget.mark_network_sent(reservation)
    _backdate(factory, reservation.record.logical_call_id)
    outcome = reservation.record.to_dict()
    outcome.update(status="success", network_sent=True,
                   input_tokens=1000, output_tokens=500,
                   usage_source="provider_reported",
                   usage_available=True, estimated_cost="0.006",
                   settled_tokens=1500)
    barrier = threading.Barrier(2)
    errors = []

    def settle():
        barrier.wait()
        try:
            SqlAlchemyAuditSink(factory).finish_attempt(outcome, 1)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def recover():
        barrier.wait()
        try:
            SqlAlchemyAuditSink(factory).recover_stale_reserved(ttl_s=60)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=settle),
               threading.Thread(target=recover)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    row = _rows(factory)[0]
    # Exactly one effective transition wins; never overwritten after.
    assert row.status in ("success", "unknown")
    if row.status == "unknown":
        assert row.estimated_cost is None
    SqlAlchemyAuditSink(factory).recover_stale_reserved(ttl_s=60)
    assert _rows(factory)[0].status == row.status


def test_model_success_settlement_failure_then_ttl_unknown(factory):
    class FinishBroken(SqlAlchemyAuditSink):
        def finish_attempt(self, *a, **kw):
            raise AuditPersistenceError("settle failed")

    inner = FakeReal()
    budget = RuntimeBudget(BudgetPolicy(pricing=PRICING),
                           audit_sink=FinishBroken(factory))
    provider = governed_provider(inner, budget=budget)
    with pytest.raises(AuditPersistenceError):
        provider.complete_structured(
            task="t", messages=MSG, schema_name="S")
    assert inner.calls == 1
    row = _rows(factory)[0]
    assert row.status == "reserved" and row.network_sent is True
    _backdate(factory, row.logical_call_id)
    SqlAlchemyAuditSink(factory).recover_stale_reserved(ttl_s=60)
    row = _rows(factory)[0]
    assert row.status == "unknown" and row.estimated_cost is None


def test_mark_sent_failure_blocks_network(factory):
    class MarkBroken(SqlAlchemyAuditSink):
        def mark_sent(self, *a, **kw):
            raise AuditPersistenceError("mark failed")

    inner = FakeReal()
    budget = RuntimeBudget(BudgetPolicy(pricing=PRICING),
                           audit_sink=MarkBroken(factory))
    provider = governed_provider(inner, budget=budget)
    with pytest.raises(AuditPersistenceError):
        provider.complete_structured(
            task="t", messages=MSG, schema_name="S")
    assert inner.calls == 0


def test_daily_boundary_and_shared_sum(factory):
    day = ["2026-12-21"]
    sink = SqlAlchemyAuditSink(factory, day_provider=lambda: day[0])
    budget = RuntimeBudget(BudgetPolicy(pricing=PRICING),
                           audit_sink=sink)
    first = _reserve(budget)
    second = _reserve(budget)
    budget.settle_success(first, USAGE)
    budget._finish_audit(first)
    rows = _rows(factory)
    assert sink.daily_committed("USD") == sum(
        Decimal(r.estimated_cost or r.reserved_cost) for r in rows)
    day[0] = "2026-12-22"
    assert sink.daily_committed("USD") == Decimal(0)
    assert second.record.logical_call_id != first.record.logical_call_id


def test_old_audit_table_gains_recovery_columns(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/old.db")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE llm_call_records (id INTEGER PRIMARY KEY)")
    init_db(engine)
    init_db(engine)  # repeat init is a no-op
    columns = {c["name"] for c in inspect(engine).get_columns(
        "llm_call_records")}
    assert {"network_sent_at", "recovery_reason",
            "recovered_at"} <= columns


def test_startup_recovery_scans_only_stale_rows(factory):
    from app.llm import startup_audit_recovery
    budget = _budget(factory)
    stale_sent = _reserve(budget)
    budget.mark_network_sent(stale_sent)
    stale_unsent = _reserve(budget)
    fresh = _reserve(budget)  # within TTL: must stay untouched
    _backdate(factory, stale_sent.record.logical_call_id)
    _backdate(factory, stale_unsent.record.logical_call_id)
    result = startup_audit_recovery(factory, ttl_s=300)
    assert len(result["released_ids"]) == 1
    assert len(result["unknown_ids"]) == 1
    rows = {r.logical_call_id: r for r in _rows(factory)}
    assert rows[stale_sent.record.logical_call_id].status == "unknown"
    assert rows[stale_unsent.record.logical_call_id].status == "released"
    assert rows[fresh.record.logical_call_id].status == "reserved"
    # Sent-unknown keeps conservative daily occupation.
    sink = SqlAlchemyAuditSink(factory)
    unknown = rows[stale_sent.record.logical_call_id]
    assert sink.daily_committed("USD") == (
        Decimal(unknown.reserved_cost)
        + Decimal(rows[fresh.record.logical_call_id].reserved_cost))


def test_concurrent_startup_recovery_single_transition(factory):
    from app.llm import startup_audit_recovery
    budget = _budget(factory)
    reservation = _reserve(budget)
    _backdate(factory, reservation.record.logical_call_id)
    barrier = threading.Barrier(4)
    results, errors = [], []

    def scan():
        barrier.wait()
        try:
            results.append(startup_audit_recovery(factory, ttl_s=60))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=scan) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    # Exactly one scan wins the transition; no double release.
    assert sum(len(r["released_ids"]) for r in results) == 1
    assert _rows(factory)[0].status == "released"


def test_startup_recovery_failure_is_nonfatal_and_conservative(factory):
    from app.llm import startup_audit_recovery
    budget = _budget(factory)
    reservation = _reserve(budget)
    budget.mark_network_sent(reservation)
    _backdate(factory, reservation.record.logical_call_id)

    def broken_factory():
        raise RuntimeError("db down")

    assert startup_audit_recovery(broken_factory, ttl_s=60) is None
    assert startup_audit_recovery(factory, ttl_s=0) is None
    # Row untouched: still reserved, still counts toward daily cap.
    row = _rows(factory)[0]
    assert row.status == "reserved"
    assert SqlAlchemyAuditSink(factory).daily_committed("USD") == Decimal(
        row.reserved_cost)

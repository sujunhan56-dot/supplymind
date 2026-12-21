"""Stage 3D-B audit table: per-attempt persistence, persistent
daily cap, audit-failure policy. Mock/Fake only; no real model."""
import threading
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db import init_db
from app.llm import (AuditPersistenceError, BudgetExceeded,
                     BudgetPolicy, MockProvider, PricingConfig,
                     RuntimeBudget, SqlAlchemyAuditSink,
                     governed_provider)
from app.llm.provider import LLMError, LLMResult, provider_from_env
from app.models import LLMCallRecord

MSG = [{"role": "user", "content": "secret-user-text " + "x" * 80}]
PRICING = PricingConfig.from_dict({
    "pricing_version": "test-v1", "currency": "USD",
    "models": {"m1": {"input_price": 2, "output_price": 8,
                      "unit_tokens": 1_000_000,
                      "source": "test fixture, not a real price"}}})


class FakeReal:
    name = "fake-real"
    model = "m1"
    available = True

    def __init__(self, error=None):
        self.error = error
        self.calls = 0

    def complete_structured(self, *, task, messages, schema_name,
                            max_output_tokens=None, timeout_s=None):
        self.calls += 1
        if self.error:
            raise self.error
        return LLMResult(payload={"a": 1}, provider=self.name,
                         model=self.model,
                         usage={"prompt_tokens": 1000,
                                "completion_tokens": 500,
                                "total_tokens": 1500})


@pytest.fixture()
def factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/audit.db")
    return init_db(engine)


def _rows(factory):
    with factory() as s:
        return list(s.scalars(select(LLMCallRecord).order_by(
            LLMCallRecord.id)))


def _provider(inner, factory, **policy_kw):
    policy = BudgetPolicy(pricing=PRICING, **policy_kw)
    budget = RuntimeBudget(policy,
                           audit_sink=SqlAlchemyAuditSink(factory))
    return governed_provider(inner, budget=budget), budget


def _call(provider):
    return provider.complete_structured(
        task="extract_exception", messages=MSG, schema_name="S")


def test_success_attempt_row_settled_with_ids_and_no_secrets(factory):
    provider, budget = _provider(FakeReal(), factory)
    _call(provider)
    rows = _rows(factory)
    assert len(rows) == 1
    row = rows[0]
    assert row.status == "success" and row.attempt_no == 1
    assert row.network_sent is True
    assert row.runtime_run_id == budget.runtime_run_id
    assert row.logical_call_id.startswith("call-")
    assert row.operation == "extract_exception"
    assert row.input_tokens == 1000 and row.output_tokens == 500
    assert row.usage_source == "provider_reported"
    assert row.estimated_cost is not None
    assert row.pricing_version == "test-v1"
    assert row.finished_at is not None
    assert budget.summary()["audit_configured"] is True
    assert budget.records()[0]["audit_status"] == "settled"
    # No prompt / raw user text anywhere in the row.
    blob = " ".join(str(getattr(row, c.name))
                    for c in LLMCallRecord.__table__.columns)
    assert "secret-user-text" not in blob


def test_error_attempt_row_unknown_cost_not_zero(factory):
    inner = FakeReal(error=LLMError("PROVIDER_TIMEOUT", "t"))
    provider, _ = _provider(inner, factory)
    with pytest.raises(LLMError):
        _call(provider)
    row = _rows(factory)[0]
    assert row.status == "error"
    assert row.error_code == "PROVIDER_TIMEOUT"
    assert row.outcome_unknown is True
    assert row.estimated_cost is None  # unknown, never zero
    assert row.usage_source == "unavailable"


def test_budget_rejection_recorded_attempt_zero_not_sent(factory):
    provider, _ = _provider(FakeReal(), factory, max_logical_calls=1)
    _call(provider)
    with pytest.raises(BudgetExceeded):
        _call(provider)
    rows = _rows(factory)
    assert [r.status for r in rows] == ["success", "rejected"]
    assert rows[1].attempt_no == 0
    assert rows[1].network_sent is False
    assert rows[1].rejection_reason == "logical_call_limit"


def test_daily_cap_persistent_across_budgets_and_sinks(factory):
    # Reserved estimate per call > 0.005; cap admits exactly one.
    first, _ = _provider(FakeReal(), factory, daily_cost_cap=0.01)
    _call(first)
    # New budget + new sink (simulates restart/other process):
    # the table, not process memory, enforces the cap.
    second_inner = FakeReal()
    second, _ = _provider(second_inner, factory, daily_cost_cap=0.01)
    with pytest.raises(BudgetExceeded) as exc:
        _call(second)
    assert exc.value.reason == "daily_cost_limit"
    assert second_inner.calls == 0  # rejected before network
    rows = _rows(factory)
    assert rows[-1].status == "rejected"
    assert rows[-1].rejection_reason == "daily_cost_limit"
    sink = SqlAlchemyAuditSink(factory)
    assert sink.daily_committed("USD") > Decimal(0)


def test_daily_cap_concurrent_reservations_one_wins(factory):
    results = []

    def worker():
        provider, _ = _provider(FakeReal(), factory,
                                daily_cost_cap=0.01)
        try:
            _call(provider)
            results.append("ok")
        except BudgetExceeded:
            results.append("rejected")

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == ["ok", "rejected"]


class BrokenSink:
    def begin_attempt(self, *a, **kw):
        raise RuntimeError("db down")

    def finish_attempt(self, *a, **kw):
        raise RuntimeError("db down")

    def record_rejection(self, *a, **kw):
        raise RuntimeError("db down")


def test_audit_begin_failure_fail_closed_no_model_call():
    inner = FakeReal()
    budget = RuntimeBudget(BudgetPolicy(pricing=PRICING),
                           audit_sink=BrokenSink())
    provider = governed_provider(inner, budget=budget)
    with pytest.raises(RuntimeError):
        _call(provider)
    assert inner.calls == 0  # never an unrecorded model call
    assert budget.records()[0]["audit_status"] == "settlement_failed"


def test_audit_finish_failure_raises_row_stays_reserved(factory):
    class FinishBroken(SqlAlchemyAuditSink):
        def finish_attempt(self, *a, **kw):
            raise AuditPersistenceError("settle failed")

    budget = RuntimeBudget(BudgetPolicy(pricing=PRICING),
                           audit_sink=FinishBroken(factory))
    provider = governed_provider(FakeReal(), budget=budget)
    with pytest.raises(AuditPersistenceError):
        _call(provider)
    row = _rows(factory)[0]
    assert row.status == "reserved"  # traceable, not fake success
    assert budget.summary()["audit_incomplete_calls"] == 1


def test_reserve_attempt_creates_second_attempt_row(factory):
    provider, budget = _provider(MockProvider([{"a": 1}]), factory)
    reservation = budget.reserve_logical_call(
        operation="extract_exception", messages=MSG,
        provider="mock", model="mock-model", cost_exempt=True)
    assert budget.reserve_attempt(reservation) == 2
    rows = _rows(factory)
    assert [r.attempt_no for r in rows] == [1, 2]
    assert rows[0].logical_call_id == rows[1].logical_call_id
    assert rows[0].runtime_run_id == rows[1].runtime_run_id


def test_provider_from_env_wires_audit_sink(factory):
    provider = provider_from_env(
        {"SUPPLYMIND_LLM_API_KEY": "placeholder"},
        session_factory=factory)
    assert provider.budget.audit_sink is not None
    bare = provider_from_env({"SUPPLYMIND_LLM_API_KEY": "placeholder"})
    assert bare.budget.audit_sink is None


def test_old_database_gains_audit_table_via_init_db(tmp_path):
    # Pre-audit database: only an unrelated table exists.
    engine = create_engine(f"sqlite:///{tmp_path}/old.db")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE factories (id INTEGER PRIMARY KEY, "
            "code VARCHAR(32), name VARCHAR(128), city VARCHAR(64))")
    factory = init_db(engine)
    init_db(engine)  # repeat init is a no-op
    provider, _ = _provider(FakeReal(), factory)
    _call(provider)
    assert len(_rows(factory)) == 1

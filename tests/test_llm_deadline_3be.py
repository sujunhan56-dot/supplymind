"""3B-E: one shared 60s deadline across retries/repair/internal calls.

Fake clock/sleep only; no real waiting, no real model call.
"""
import pytest
from sqlalchemy import create_engine, select

from app.db import init_db
from app.llm import (BudgetExceeded, BudgetPolicy, MockProvider,
                     RuntimeBudget, SqlAlchemyAuditSink,
                     explain_pareto_candidates, extract_exception,
                     governed_provider, start_clarification)
from app.llm.provider import LLMError
from app.models import LLMCallRecord

MSG = [{"role": "user", "content": "hello"}]


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _err(status=503, retry_after=None, code="PROVIDER_HTTP_ERROR"):
    return LLMError(code, "fake", http_status=status,
                    retry_after_s=retry_after,
                    error_kind="http" if status else "timeout")


def _provider(clock, responses, factory=None, sleeps=None, **policy_kw):
    policy_kw.setdefault("total_timeout_s", 60)
    policy_kw.setdefault("request_timeout_s", 15)
    budget = RuntimeBudget(
        BudgetPolicy(**policy_kw), clock=clock,
        audit_sink=SqlAlchemyAuditSink(factory) if factory else None)
    inner = MockProvider(responses)
    sleep = (lambda s: (sleeps.append(s), clock.advance(s))) \
        if sleeps is not None else clock.advance
    return governed_provider(inner, budget=budget, sleep=sleep,
                             rng=lambda a, b: b), inner, budget


def _call(provider, **kw):
    return provider.complete_structured(
        task="extract_exception", messages=MSG, schema_name="S", **kw)


@pytest.fixture()
def factory(tmp_path):
    return init_db(create_engine(f"sqlite:///{tmp_path}/audit.db"))


def _rows(factory):
    with factory() as s:
        return list(s.scalars(select(LLMCallRecord).order_by(
            LLMCallRecord.id)))


def test_single_request_timeout_capped_by_remaining():
    clock = Clock(); clock.advance(52)
    # Budget starts at construction; construct after advance would
    # reset, so instead advance via a first internal call below.
    clock = Clock()
    def slow(task, messages, schema):
        clock.advance(52); return {"a": 1}
    provider, inner, _ = _provider(clock, [slow, {"b": 2}])
    _call(provider); _call(provider)
    assert [c["timeout_s"] for c in inner.calls] == [15, 8]


def test_two_retries_share_one_deadline_and_timeouts_shrink():
    clock = Clock(); sleeps = []
    def fail(seconds):
        def item(task, messages, schema):
            clock.advance(seconds); raise _err(503)
        return item
    provider, inner, _ = _provider(
        clock, [fail(20), fail(20), {"ok": True}], sleeps=sleeps,
        retry_base_delay_s=5, retry_max_delay_s=5)
    assert _call(provider).payload == {"ok": True}
    # t=0 timeout15; fail at20, sleep5 ->25 timeout15; fail45,
    # sleep5 ->50 timeout10 (remaining), never a fresh 60/15.
    assert [c["timeout_s"] for c in inner.calls] == [15, 15, 10]
    assert sleeps == [5, 5]


@pytest.mark.parametrize("retry_after", [61, 60])
def test_retry_after_ge_remaining_no_sleep_no_extra_attempt(
        factory, retry_after):
    clock = Clock(); sleeps = []
    provider, inner, budget = _provider(
        clock, [_err(503, retry_after=retry_after), {"ok": True}],
        factory=factory, sleeps=sleeps)
    with pytest.raises(LLMError) as caught:
        _call(provider)
    assert caught.value.http_status == 503  # original error preserved
    assert sleeps == [] and len(inner.calls) == 1
    rows = _rows(factory)
    assert len(rows) == 1 and rows[0].status == "error"
    assert rows[0].rejection_reason == "retry_delay_exceeds_deadline"


def test_backoff_sleep_overshoot_deadline_no_next_request(factory):
    clock = Clock()
    def oversleep(seconds):
        clock.advance(seconds + 60)
    budget = RuntimeBudget(BudgetPolicy(), clock=clock,
                           audit_sink=SqlAlchemyAuditSink(factory))
    inner = MockProvider([_err(503), {"ok": True}])
    provider = governed_provider(inner, budget=budget,
                                 sleep=oversleep, rng=lambda a, b: b)
    with pytest.raises(BudgetExceeded) as caught:
        _call(provider)
    assert caught.value.reason == "total_timeout"
    assert len(inner.calls) == 1
    rows = _rows(factory)
    assert len(rows) == 1 and rows[0].rejection_reason == "total_timeout"


def test_late_success_settled_but_not_returned(factory):
    clock = Clock()
    def late(task, messages, schema):
        clock.advance(61); return {"a": 1}
    provider, inner, budget = _provider(clock, [late], factory=factory)
    with pytest.raises(BudgetExceeded) as caught:
        _call(provider)
    assert caught.value.reason == "total_timeout"
    rows = _rows(factory)
    assert len(rows) == 1 and rows[0].status == "success"
    assert rows[0].network_sent is True
    assert budget.records()[0]["status"] == "success"


def test_deadline_exhausted_before_send_no_transport(factory):
    clock = Clock()
    provider, inner, budget = _provider(
        clock, [{"a": 1}, {"b": 2}], factory=factory)
    def slow(task, messages, schema):
        clock.advance(60); return {"a": 1}
    inner._queue = [slow, {"b": 2}]
    with pytest.raises(BudgetExceeded):
        _call(provider)  # late success discarded at t=60
    with pytest.raises(BudgetExceeded) as caught:
        _call(provider)
    assert caught.value.reason == "total_timeout"
    assert len(inner.calls) == 1  # second never sent
    # rejection row attempt_no=0 only; no extra transport attempt row
    assert [r.attempt_no for r in _rows(factory)] == [1, 0]


def test_sent_timeout_keeps_unknown_reservation(factory):
    clock = Clock()
    timeout = LLMError("PROVIDER_TIMEOUT", "t", error_kind="timeout")
    provider, inner, budget = _provider(
        clock, [timeout], factory=factory,
        max_retries_per_logical_call=0)
    with pytest.raises(LLMError):
        _call(provider)
    row = _rows(factory)[0]
    assert row.status == "error" and row.outcome_unknown is True
    assert row.settled_tokens == row.reserved_tokens
    assert budget.summary()["tokens_committed"] == row.reserved_tokens


def test_schema_repair_inherits_deadline_extraction(session):
    clock = Clock()
    def bad_slow(task, messages, schema):
        clock.advance(59); return {"delay_days": "not-int"}
    provider, inner, budget = _provider(clock, [bad_slow, {"x": 1}])
    result = extract_exception(session, "电芯延期", provider=provider)
    # Repair is a new logical call but same budget: timeout capped
    # at remaining 1s, not a fresh 60s.
    assert inner.calls[1]["timeout_s"] == 1
    assert budget.summary()["logical_calls"] == 2
    assert budget.summary()["repair_calls"] == 1


def test_schema_repair_rejected_when_deadline_gone_extraction(session):
    clock = Clock()
    def bad_late(task, messages, schema):
        clock.advance(60); return {"delay_days": "not-int"}
    provider, inner, _ = _provider(clock, [bad_late, {"x": 1}])
    result = extract_exception(session, "电芯延期", provider=provider)
    # Late success discarded as BudgetExceeded -> deterministic
    # fallback, repair never sent.
    assert result["llm_used"] is False
    assert len(inner.calls) == 1


def test_clarification_internal_calls_share_deadline(session):
    clock = Clock()
    slots = {"exception_type": "供应商延期", "material_code": "M001",
             "factory_code": None, "order_code": None,
             "supplier_code": None, "purchase_order_code": None,
             "delay_days": None, "risk_level": None,
             "confidence": 0.9, "evidence_spans": [], "unknowns": []}
    def extract(task, messages, schema):
        clock.advance(55); return slots
    budget = RuntimeBudget(BudgetPolicy(), clock=clock)
    inner = MockProvider(responses_by_task={
        "extract_exception": extract,
        "clarification_question": {"question": "请补充延期天数？" }})
    provider = governed_provider(inner, budget=budget,
                                 sleep=clock.advance)
    started = start_clarification(session, "供应商延期",
                                  provider=provider)
    assert [c["task"] for c in inner.calls] == [
        "extract_exception", "clarification_question"]
    assert [c["timeout_s"] for c in inner.calls] == [15, 5]
    assert started["status"] == "needs_clarification"


def test_explanation_repair_shares_deadline():
    clock = Clock()
    candidates = [{"rank": 1, "strategy": "optimized", "title": "x",
                   "recommended": True, "producible_before": 140,
                   "producible_after": 200, "planned_qty": 200,
                   "total_cost": 1.0, "lead_time_impact_days": 1,
                   "risk_score": 0.1, "score": 90.0,
                   "fully_covers": True}]
    def bad(task, messages, schema):
        clock.advance(58); return {"bogus": 1}
    budget = RuntimeBudget(BudgetPolicy(), clock=clock)
    inner = MockProvider(responses_by_task={
        "explain_pareto": [bad, {"bogus": 2}]})
    provider = governed_provider(inner, budget=budget,
                                 sleep=clock.advance)
    result = explain_pareto_candidates(candidates, provider=provider)
    assert [c["timeout_s"] for c in inner.calls] == [15, 2]
    assert result["llm_used"] is False  # template fallback


def test_multiple_internal_calls_no_fresh_sixty():
    clock = Clock()
    def slow(task, messages, schema):
        clock.advance(30); return {"a": 1}
    provider, inner, _ = _provider(clock, [slow, slow, {"c": 3}])
    _call(provider)
    with pytest.raises(BudgetExceeded):
        _call(provider)  # returns at t=60: late, discarded
    with pytest.raises(BudgetExceeded) as caught:
        _call(provider)
    assert caught.value.reason == "total_timeout"
    assert len(inner.calls) == 2


def test_orchestrator_suggestion_and_explanation_share_deadline(session):
    pytest.importorskip("ortools")
    from app import exception_cases as exc
    from app.decision import run_decision
    case, _ = exc.create_manual(
        session, type="物料短缺", material_code="M001",
        factory_code="F-SH", description="先看加急",
        order_code="WO-2027-001")
    clock = Clock()
    def suggest(task, messages, schema):
        clock.advance(55)
        return {"tool": "probe_expedites",
                "args": {"order_code": "WO-2027-001"},
                "reason": "先确认加急能力"}
    draft = {"segments": [
        {"text_template": "恢复 {0}/{1}，成本 {2}。",
         "metric_refs": [
             {"candidate_key": "rank:1", "field": "producible_after"},
             {"candidate_key": "rank:1", "field": "planned_qty"},
             {"candidate_key": "rank:1", "field": "total_cost"}]},
        {"text_template": "备选成本 {0}。",
         "metric_refs": [
             {"candidate_key": "rank:2", "field": "total_cost"}]}]}
    budget = RuntimeBudget(BudgetPolicy(), clock=clock)
    inner = MockProvider(responses_by_task={
        "tool_suggestion": suggest, "explain_pareto": draft})
    provider = governed_provider(inner, budget=budget,
                                 sleep=clock.advance)
    run = run_decision(session, case.code, actor="planner",
                       optimization_mode="pareto",
                       llm_provider=provider,
                       use_llm_suggestions=True,
                       use_llm_explanation=True)
    assert [c["task"] for c in inner.calls] == [
        "tool_suggestion", "explain_pareto"]
    assert [c["timeout_s"] for c in inner.calls] == [15, 5]
    assert run["conclusion"]["pareto_explanation"]["llm_used"] is True

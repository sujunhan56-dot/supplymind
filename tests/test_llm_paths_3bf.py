"""3B-F: four business paths x twelve governance scenarios.

Real business entry points with governed MockProvider (Fake
Clock/sleep, file-SQLite audit): extraction, clarification
(extraction+question), suggestion (run_decision branch),
explanation. No real model call.
"""
import pytest
from sqlalchemy import create_engine, select

from app import exception_cases as exc
from app.db import init_db
from app.decision import run_decision
from app.llm import (AuditPersistenceError, BudgetPolicy, MockProvider,
                     RuntimeBudget, SqlAlchemyAuditSink,
                     explain_pareto_candidates, extract_exception,
                     governed_provider, start_clarification)
from app.llm.provider import LLMError
from app.models import LLMCallRecord

PATHS = ["extraction", "clarification", "suggestion", "explanation"]
TASK = {"extraction": "extract_exception",
        "clarification": "extract_exception",
        "suggestion": "tool_suggestion",
        "explanation": "explain_pareto"}
SLOTS = {"exception_type": "供应商延期", "material_code": "M001",
         "factory_code": "F-SH", "order_code": "WO-2027-001",
         "supplier_code": "S-CELL", "purchase_order_code": "PO-1002",
         "delay_days": 14, "risk_level": "高", "confidence": 0.9,
         "evidence_spans": [], "unknowns": []}
CANDIDATES = [
    {"rank": 1, "strategy": "optimized", "title": "x",
     "recommended": True, "producible_before": 140,
     "producible_after": 200, "planned_qty": 200, "total_cost": 1.0,
     "lead_time_impact_days": 1, "risk_score": 0.1, "score": 90.0,
     "fully_covers": True},
    {"rank": 2, "strategy": "expedite", "title": "y",
     "recommended": False, "producible_before": 140,
     "producible_after": 200, "planned_qty": 200, "total_cost": 2.0,
     "lead_time_impact_days": 1, "risk_score": 0.2, "score": 80.0,
     "fully_covers": True}]
DRAFT = {"segments": [
    {"text_template": "恢复 {0}/{1}，成本 {2}。",
     "metric_refs": [
         {"candidate_key": "rank:1", "field": "producible_after"},
         {"candidate_key": "rank:1", "field": "planned_qty"},
         {"candidate_key": "rank:1", "field": "total_cost"}]},
    {"text_template": "备选成本 {0}。",
     "metric_refs": [{"candidate_key": "rank:2",
                      "field": "total_cost"}]}]}
OK = {"extraction": SLOTS, "clarification": SLOTS,
      "suggestion": {"tool": "probe_expedites",
                     "args": {"order_code": "WO-2027-001"},
                     "reason": "先确认加急能力"},
      "explanation": DRAFT}
BAD = {"extraction": {"delay_days": "not-int"},
       "clarification": {"delay_days": "not-int"},
       "suggestion": {"tool": 123},
       "explanation": {"bogus": 1}}


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _err(status, quota="unknown", retry_after=None):
    return LLMError("PROVIDER_HTTP_ERROR", "fake", http_status=status,
                    quota_status=quota, retry_after_s=retry_after,
                    error_kind="http")


@pytest.fixture()
def factory(tmp_path):
    return init_db(create_engine(f"sqlite:///{tmp_path}/audit.db"))


def _rows(factory, task):
    with factory() as s:
        rows = list(s.scalars(select(LLMCallRecord).order_by(
            LLMCallRecord.id)))
    return [r for r in rows if r.operation == task]


def _make(path, queue, factory, clock, sleeps, sink=None, **kw):
    by_task = {TASK[path]: list(queue)}
    if path == "clarification":
        by_task["clarification_question"] = [
            {"question": "请补充延期天数？"}] * 4
    budget = RuntimeBudget(
        BudgetPolicy(**kw), clock=clock,
        audit_sink=sink or SqlAlchemyAuditSink(factory))
    inner = MockProvider(responses_by_task=by_task)
    provider = governed_provider(
        inner, budget=budget,
        sleep=lambda s: (sleeps.append(s), clock.advance(s)),
        rng=lambda a, b: b)
    return provider, inner, budget


def _invoke(path, session, provider, material="M001"):
    if path == "extraction":
        raw = extract_exception(session, "供应商延期，物料M001",
                                provider=provider)
        return raw["llm_used"], raw
    if path == "clarification":
        raw = start_clarification(session, "供应商延期，物料M001",
                                  provider=provider)
        return raw["history"][0]["llm_used"], raw
    if path == "suggestion":
        case, _ = exc.create_manual(
            session, type="物料短缺", material_code=material,
            factory_code="F-SH", description="先看加急",
            order_code="WO-2027-001")
        raw = run_decision(session, case.code, actor="planner",
                           llm_provider=provider)
        sugg = raw["conclusion"].get("llm_suggestions") or [{}]
        return bool(sugg[0].get("adopted")), raw
    raw = explain_pareto_candidates(CANDIDATES, provider=provider)
    return raw["llm_used"], raw


def _calls(inner, path):
    return [c for c in inner.calls if c["task"] == TASK[path]]


@pytest.mark.parametrize("path", PATHS)
def test_01_normal_success(session, factory, path):
    clock, sleeps = Clock(), []
    provider, inner, budget = _make(path, [OK[path]], factory, clock,
                                    sleeps)
    used, _ = _invoke(path, session, provider)
    assert used is True
    assert len(_calls(inner, path)) == 1
    rows = _rows(factory, TASK[path])
    assert [(r.attempt_no, r.status, r.network_sent) for r in rows] \
        == [(1, "success", True)]
    assert rows[0].settled_tokens is not None
    assert budget.summary()["logical_calls"] >= 1


@pytest.mark.parametrize("path", PATHS)
def test_02_503_retry_success(session, factory, path):
    clock, sleeps = Clock(), []
    provider, inner, _ = _make(path, [_err(503), OK[path]], factory,
                               clock, sleeps)
    used, _ = _invoke(path, session, provider)
    assert used is True and len(_calls(inner, path)) == 2
    rows = _rows(factory, TASK[path])
    assert [r.status for r in rows] == ["error", "success"]
    assert len({r.logical_call_id for r in rows}) == 1
    assert rows[0].settled_tokens == rows[0].reserved_tokens
    assert sleeps and sleeps[0] > 0


@pytest.mark.parametrize("path", PATHS)
def test_03_rate_limited_bounded_retry(session, factory, path):
    clock, sleeps = Clock(), []
    provider, inner, _ = _make(
        path, [_err(429, quota="rate_limited", retry_after=2),
               OK[path]], factory, clock, sleeps)
    used, _ = _invoke(path, session, provider)
    assert used is True and len(_calls(inner, path)) == 2
    assert sleeps[0] >= 2  # Retry-After honoured, never shortened
    assert [r.status for r in _rows(factory, TASK[path])] == \
        ["error", "success"]


@pytest.mark.parametrize("path", PATHS)
def test_04_quota_exhausted_no_retry(session, factory, path):
    clock, sleeps = Clock(), []
    provider, inner, _ = _make(
        path, [_err(429, quota="exhausted"), OK[path]], factory,
        clock, sleeps)
    used, _ = _invoke(path, session, provider)
    assert used is False  # deterministic fallback
    assert len(_calls(inner, path)) == 1 and sleeps == []
    rows = _rows(factory, TASK[path])
    assert len(rows) == 1 and rows[0].status == "error"


@pytest.mark.parametrize("path", PATHS)
def test_05_client_error_no_retry(session, factory, path):
    clock, sleeps = Clock(), []
    provider, inner, _ = _make(path, [_err(400), OK[path]], factory,
                               clock, sleeps)
    used, _ = _invoke(path, session, provider)
    assert used is False
    assert len(_calls(inner, path)) == 1 and sleeps == []
    assert [r.status for r in _rows(factory, TASK[path])] == ["error"]


@pytest.mark.parametrize("path", PATHS)
def test_06_timeout_unknown_reservation(session, factory, path):
    clock, sleeps = Clock(), []
    timeout = LLMError("PROVIDER_TIMEOUT", "t", error_kind="timeout")
    provider, inner, budget = _make(path, [timeout, OK[path]],
                                    factory, clock, sleeps)
    used, _ = _invoke(path, session, provider)
    assert used is True and len(_calls(inner, path)) == 2
    rows = _rows(factory, TASK[path])
    assert rows[0].outcome_unknown is True
    assert rows[0].network_sent is True
    assert rows[0].settled_tokens == rows[0].reserved_tokens
    assert rows[0].estimated_cost is None  # unknown, never zero
    assert budget.summary()["tokens_committed"] >= \
        rows[0].reserved_tokens  # not released


@pytest.mark.parametrize("path", PATHS)
def test_07_budget_insufficient_rejected_before_send(
        session, factory, path):
    clock, sleeps = Clock(), []
    provider, inner, _ = _make(path, [OK[path]], factory, clock,
                               sleeps, max_tokens=10)
    used, _ = _invoke(path, session, provider)
    assert used is False
    assert _calls(inner, path) == []  # never sent
    rows = _rows(factory, TASK[path])
    assert [(r.attempt_no, r.status) for r in rows] == \
        [(0, "rejected")]
    assert rows[0].rejection_reason == "token_limit"


@pytest.mark.parametrize("path", PATHS)
def test_08_deadline_exhausted_blocks_new_request(
        session, factory, path):
    clock, sleeps = Clock(), []
    provider, inner, _ = _make(path, [OK[path]], factory, clock,
                               sleeps)
    clock.advance(60)
    used, _ = _invoke(path, session, provider)
    assert used is False
    assert _calls(inner, path) == []
    rows = _rows(factory, TASK[path])
    assert [(r.attempt_no, r.status, r.rejection_reason)
            for r in rows] == [(0, "rejected", "total_timeout")]


@pytest.mark.parametrize("path", PATHS)
def test_09_late_success_not_given_to_business(
        session, factory, path):
    clock, sleeps = Clock(), []

    def late(task, messages, schema):
        clock.advance(61)
        return OK[path]

    provider, inner, _ = _make(path, [late], factory, clock, sleeps)
    used, _ = _invoke(path, session, provider)
    assert used is False  # settled but discarded, fallback used
    rows = _rows(factory, TASK[path])
    assert [(r.attempt_no, r.status) for r in rows] == \
        [(1, "success")]


@pytest.mark.parametrize("path", PATHS)
def test_10_audit_settlement_failure_stops_retry(
        session, factory, path):
    class FailingFinishSink(SqlAlchemyAuditSink):
        def finish_attempt(self, record, attempt_no):
            raise AuditPersistenceError("injected settlement failure")

    clock, sleeps = Clock(), []
    provider, inner, _ = _make(path, [_err(503), OK[path]], factory,
                               clock, sleeps,
                               sink=FailingFinishSink(factory))
    used, _ = _invoke(path, session, provider)
    assert used is False
    assert len(_calls(inner, path)) == 1  # never retries
    rows = _rows(factory, TASK[path])
    assert len(rows) == 1 and rows[0].status == "reserved"
    assert rows[0].network_sent is True


@pytest.mark.parametrize("path", PATHS)
def test_11_multiple_internal_calls_share_deadline(
        session, factory, path):
    clock, sleeps = Clock(), []
    if path == "clarification":
        missing = dict(SLOTS, delay_days=None, order_code=None)

        def slow_extract(task, messages, schema):
            clock.advance(55)
            return missing

        provider, inner, _ = _make(path, [slow_extract], factory,
                                   clock, sleeps)
        used, raw = _invoke(path, session, provider)
        assert [c["task"] for c in inner.calls] == [
            "extract_exception", "clarification_question"]
        assert [c["timeout_s"] for c in inner.calls] == [15, 5]
        assert raw["question_source"] == "llm"
        return

    def slow(task, messages, schema):
        clock.advance(55)
        return OK[path]

    provider, inner, _ = _make(path, [slow, OK[path]], factory,
                               clock, sleeps)
    used1, _ = _invoke(path, session, provider)
    used2, _ = _invoke(path, session, provider, material="M400")
    assert used1 is True and used2 is True
    assert [c["timeout_s"] for c in _calls(inner, path)] == [15, 5]


@pytest.mark.parametrize("path", PATHS)
def test_12_schema_repair_no_deadline_reset(session, factory, path):
    clock, sleeps = Clock(), []

    def bad_slow(task, messages, schema):
        clock.advance(58)
        return BAD[path]

    if path == "suggestion":
        # Orchestrator has no schema-repair loop by design: invalid
        # suggestion falls back deterministically, one transport,
        # no second call with a fresh deadline.
        provider, inner, _ = _make(path, [bad_slow, OK[path]],
                                   factory, clock, sleeps)
        used, _ = _invoke(path, session, provider)
        assert used is False
        assert len(_calls(inner, path)) == 1
        return
    repair_ok = (dict(SLOTS, delay_days=None, order_code=None)
                 if path == "clarification" else OK[path])
    provider, inner, budget = _make(path, [bad_slow, repair_ok],
                                    factory, clock, sleeps)
    used, _ = _invoke(path, session, provider)
    calls = _calls(inner, path)
    assert len(calls) == 2
    assert [c["timeout_s"] for c in calls] == [15, 2]
    assert budget.summary()["repair_calls"] == 1
    rows = _rows(factory, TASK[path])
    assert [r.repair for r in rows] == [False, True]
    assert len({r.logical_call_id for r in rows}) == 2

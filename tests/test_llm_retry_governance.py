"""3B-C step 1: Provider single-transport + structured classification.

Fake HTTP transport only; no real API key or model call. Retry
decisions are deliberately absent here (governance step 2).
"""
import datetime as dt
import errno
import io
import json
import socket
import urllib.error
from decimal import Decimal
from email.message import Message

import pytest
from sqlalchemy import create_engine, select

from app.db import init_db
from app.llm import (BudgetPolicy, PricingConfig, RuntimeBudget,
                     SqlAlchemyAuditSink, governed_provider)
from app.llm.provider import (LLMError, OpenAICompatibleProvider,
                              parse_retry_after)
from app.models import LLMCallRecord

MSG = [{"role": "user", "content": "hello"}]
NOW = dt.datetime(2026, 12, 21, 12, 0, tzinfo=dt.timezone.utc)
PRICING = PricingConfig.from_dict({
    "pricing_version": "test-v1", "currency": "USD",
    "models": {"m1": {"input_price": 2, "output_price": 8,
                      "unit_tokens": 1_000_000,
                      "source": "test fixture, not a real price"}}})


class TrackingBytesIO(io.BytesIO):
    def __init__(self, data=b""):
        super().__init__(data)
        self.read_sizes = []

    def read(self, size=-1):
        self.read_sizes.append(size)
        return super().read(size)


class Response:
    def __init__(self, payload=None, raw=None):
        self._raw = raw if raw is not None else json.dumps({
            "choices": [{"message": {"content": json.dumps(
                payload or {"a": 1})}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        }).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self._raw


class FakeTransport:
    def __init__(self, outcome):
        self.outcome = outcome
        self.requests = []
        self.timeouts = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        self.timeouts.append(timeout)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _http_error(code, *, body=b"", retry_after=None):
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    fp = TrackingBytesIO(body)
    exc = urllib.error.HTTPError(
        "https://provider.invalid/v1/chat/completions", code,
        "error", headers, fp)
    exc.tracking_fp = fp
    return exc


def _provider(transport, **kw):
    return OpenAICompatibleProvider(
        api_key="test-placeholder", base_url="https://provider.invalid/v1",
        model="m1", opener=transport, now_fn=lambda: NOW, **kw)


def _call(provider, **kw):
    return provider.complete_structured(
        task="extract_exception", messages=MSG, schema_name="S", **kw)


@pytest.mark.parametrize("outcome,code", [
    (Response(), None),
    (_http_error(429), "PROVIDER_HTTP_ERROR"),
    (_http_error(500), "PROVIDER_HTTP_ERROR"),
    (_http_error(400), "PROVIDER_HTTP_ERROR"),
    (urllib.error.URLError("dns failed"), "PROVIDER_NETWORK_ERROR"),
    (TimeoutError("timed out"), "PROVIDER_TIMEOUT"),
    (Response(raw=b"not-json"), "INVALID_OUTPUT"),
])
def test_provider_exactly_one_transport_per_call(outcome, code):
    transport = FakeTransport(outcome)
    if code is None:
        assert _call(_provider(transport)).payload == {"a": 1}
    else:
        with pytest.raises(LLMError) as caught:
            _call(_provider(transport))
        assert caught.value.code == code
    assert len(transport.requests) == 1


def test_request_construction_max_tokens_timeout_and_auth_not_leaked():
    transport = FakeTransport(_http_error(401, body=b"secret-body"))
    with pytest.raises(LLMError) as caught:
        _call(_provider(transport, timeout_s=15),
              max_output_tokens=321, timeout_s=4)
    request = transport.requests[0]
    assert json.loads(request.data.decode())["max_tokens"] == 321
    assert transport.timeouts == [4]
    assert request.get_header("Authorization")
    assert "test-placeholder" not in caught.value.detail
    assert "secret-body" not in caught.value.detail
    assert caught.value.http_status == 401
    assert caught.value.error_kind == "http"


@pytest.mark.parametrize("value,expected", [
    ("30", 30.0), ("0", 0.0), ("-5", 0.0),
    ("Mon, 21 Dec 2026 12:01:30 GMT", 90.0),
    ("Mon, 21 Dec 2026 11:59:00 GMT", 0.0),
    ("not-a-date", None), ("inf", None), ("nan", None),
    ("", None), (None, None),
])
def test_parse_retry_after_seconds_http_date_negative_and_illegal(
        value, expected):
    assert parse_retry_after(value, now=NOW) == expected


def test_http_error_retry_after_uses_injected_now():
    transport = FakeTransport(_http_error(
        503, retry_after="Mon, 21 Dec 2026 12:02:00 GMT"))
    with pytest.raises(LLMError) as caught:
        _call(_provider(transport))
    assert caught.value.http_status == 503
    assert caught.value.retry_after_s == 120.0


@pytest.mark.parametrize("body,expected", [
    (b"", "unknown"),  # 429 alone never proves quota exhaustion
    (json.dumps({"error": {"code": "insufficient_quota",
                            "message": "secret"}}).encode(), "exhausted"),
    (json.dumps({"error": {"type": "rate_limit_exceeded"}}).encode(),
     "rate_limited"),
    (json.dumps({"error": {"message": "insufficient quota"}}).encode(),
     "unknown"),  # free text is not a controlled signal
])
def test_quota_status_requires_controlled_signal(body, expected):
    transport = FakeTransport(_http_error(429, body=body))
    with pytest.raises(LLMError) as caught:
        _call(_provider(transport))
    assert caught.value.quota_status == expected
    assert "secret" not in caught.value.detail


def test_error_body_read_capped_at_16kb():
    body = json.dumps(
        {"error": {"code": "insufficient_quota"}}).encode() + b" " * 100_000
    error = _http_error(429, body=body)
    with pytest.raises(LLMError) as caught:
        _call(_provider(FakeTransport(error)))
    assert error.tracking_fp.read_sizes == [16 * 1024]
    assert caught.value.quota_status == "exhausted"


@pytest.mark.parametrize("error,code,kind", [
    (TimeoutError(), "PROVIDER_TIMEOUT", "timeout"),
    (socket.timeout(), "PROVIDER_TIMEOUT", "timeout"),
    (urllib.error.URLError(TimeoutError()), "PROVIDER_TIMEOUT", "timeout"),
    (urllib.error.URLError(socket.timeout()), "PROVIDER_TIMEOUT", "timeout"),
    (urllib.error.URLError(OSError(errno.ETIMEDOUT, "timeout")),
     "PROVIDER_TIMEOUT", "timeout"),
    (urllib.error.URLError("name resolution failed"),
     "PROVIDER_NETWORK_ERROR", "network"),
    (urllib.error.URLError(ConnectionRefusedError()),
     "PROVIDER_NETWORK_ERROR", "network"),
])
def test_timeout_classification_unwraps_only_real_timeouts(error, code, kind):
    with pytest.raises(LLMError) as caught:
        _call(_provider(FakeTransport(error)))
    assert caught.value.code == code
    assert caught.value.error_kind == kind


@pytest.fixture()
def factory(tmp_path):
    return init_db(create_engine(f"sqlite:///{tmp_path}/audit.db"))


def _governed(transport, factory, **policy_kw):
    # Step-1 tests assert single-transport settlement, so retry is
    # explicitly off there; 3B-D tests pass max_retries explicitly.
    policy_kw.setdefault("max_retries_per_logical_call", 0)
    budget = RuntimeBudget(
        BudgetPolicy(pricing=PRICING, **policy_kw),
        audit_sink=SqlAlchemyAuditSink(factory))
    return governed_provider(_provider(transport), budget=budget,
                             sleep=lambda s: None,
                             rng=lambda a, b: b), budget


def _rows(factory):
    with factory() as session:
        return list(session.scalars(select(LLMCallRecord).order_by(
            LLMCallRecord.id)))


def test_503_governance_audit_budget_settlement_not_released(factory):
    transport = FakeTransport(_http_error(503, retry_after="7"))
    provider, budget = _governed(transport, factory)
    with pytest.raises(LLMError) as caught:
        _call(provider)
    assert caught.value.http_status == 503
    assert caught.value.retry_after_s == 7.0
    assert len(transport.requests) == 1

    rows = _rows(factory)
    assert len(rows) == 1
    row = rows[0]
    assert row.attempt_no == 1
    assert row.status == "error"  # settled as error, never released
    assert row.network_sent is True
    assert row.error_code == "PROVIDER_HTTP_ERROR"
    assert row.outcome_unknown is False  # definite HTTP response
    assert row.reserved_tokens > 0
    assert row.settled_tokens == row.reserved_tokens
    assert row.usage_source == "unavailable"
    assert row.usage_available is False
    assert row.estimated_cost is None  # unknown, never zero
    assert Decimal(row.reserved_cost) > 0
    assert row.finished_at is not None

    record = budget.records()[0]
    assert record["status"] == "error"
    assert record["network_sent"] is True
    assert record["settled_tokens"] == record["reserved_tokens"]
    assert record["audit_status"] == "settled"
    summary = budget.summary()
    assert summary["transport_attempts"] == 1
    assert summary["tokens_committed"] == row.reserved_tokens
    assert Decimal(summary["cost_committed"]) == Decimal(row.reserved_cost)
    assert SqlAlchemyAuditSink(factory).daily_committed("USD") == \
        Decimal(row.reserved_cost)


def test_provider_timeout_governance_outcome_unknown_not_released(factory):
    transport = FakeTransport(
        urllib.error.URLError(TimeoutError("timed out")))
    provider, budget = _governed(transport, factory)
    with pytest.raises(LLMError) as caught:
        _call(provider)
    assert caught.value.code == "PROVIDER_TIMEOUT"
    assert len(transport.requests) == 1
    row = _rows(factory)[0]
    assert row.status == "error"
    assert row.network_sent is True
    assert row.error_code == "PROVIDER_TIMEOUT"
    assert row.outcome_unknown is True
    assert row.settled_tokens == row.reserved_tokens
    assert row.estimated_cost is None
    record = budget.records()[0]
    assert record["outcome_unknown"] is True
    assert record["status"] != "released"
    assert budget.summary()["tokens_committed"] == row.reserved_tokens


# ---- 3B-D unified retry governance ---------------------------------
import logging

from app.llm import (AuditPersistenceError, BudgetExceeded,
                     BudgetedProvider, MockProvider, compute_retry_delay,
                     explain_pareto_candidates, extract_exception,
                     retry_decision)
from app.llm.budget import estimate_input_tokens
from app.llm.provider import LLMUnavailable

RESERVED = estimate_input_tokens(MSG, 0.6) + 1024  # per-attempt tokens


class SeqTransport:
    """Scripted outcomes: exceptions raise, Response returns."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.requests = []
        self.timeouts = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        self.timeouts.append(timeout)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _retry_provider(transport, factory, *, sleeps=None, clock=None,
                    **policy_kw):
    policy_kw.setdefault("max_retries_per_logical_call", 2)
    budget = RuntimeBudget(
        BudgetPolicy(pricing=PRICING, **policy_kw),
        audit_sink=SqlAlchemyAuditSink(factory),
        **({"clock": clock} if clock else {}))
    provider = governed_provider(
        _provider(transport), budget=budget,
        sleep=(sleeps.append if sleeps is not None else lambda s: None),
        rng=lambda a, b: b)  # deterministic full-jitter upper bound
    return provider, budget


def test_policy_retry_defaults_env_and_validation():
    policy = BudgetPolicy()
    # 2 retries = at most 3 HTTP transports per logical call.
    assert policy.max_retries_per_logical_call == 2
    assert policy.retry_base_delay_s == 0.5
    assert policy.retry_max_delay_s == 8.0
    env_policy = BudgetPolicy.from_env({
        "SUPPLYMIND_LLM_MAX_RETRIES_PER_CALL": "0",
        "SUPPLYMIND_LLM_RETRY_BASE_DELAY_S": "1.5",
        "SUPPLYMIND_LLM_RETRY_MAX_DELAY_S": "20"})
    assert env_policy.max_retries_per_logical_call == 0
    assert env_policy.retry_base_delay_s == 1.5
    assert env_policy.retry_max_delay_s == 20.0
    for kw in ({"max_retries_per_logical_call": -1},
               {"retry_base_delay_s": -0.1},
               {"retry_max_delay_s": float("inf")}):
        with pytest.raises(ValueError):
            BudgetPolicy(**kw)


def test_compute_retry_delay_backoff_jitter_and_retry_after():
    policy = BudgetPolicy(retry_base_delay_s=0.5, retry_max_delay_s=8)
    assert compute_retry_delay(policy, 1, rng=lambda a, b: b) == 0.5
    assert compute_retry_delay(policy, 2, rng=lambda a, b: b) == 1.0
    assert compute_retry_delay(policy, 9, rng=lambda a, b: b) == 8.0
    assert compute_retry_delay(policy, 1, rng=lambda a, b: a) == 0.0
    # Retry-After is never shortened below the provider value.
    assert compute_retry_delay(
        policy, 1, retry_after_s=30, rng=lambda a, b: a) == 30.0


def test_retry_decision_structured_fields_only():
    def err(**kw):
        return LLMError(kw.pop("code", "PROVIDER_HTTP_ERROR"), "x", **kw)
    assert retry_decision(err(http_status=429,
                              quota_status="exhausted"))[0] is False
    assert retry_decision(err(http_status=429,
                              quota_status="rate_limited"))[0] is True
    assert retry_decision(err(http_status=429))[2] == \
        "quota_unknown_bounded"
    for status in (408, 500, 502, 503, 504):
        assert retry_decision(err(http_status=status))[0] is True
    for status in (400, 401, 403, 501, 404):
        assert retry_decision(err(http_status=status))[0] is False
    assert retry_decision(err(code="INVALID_OUTPUT"))[0] is False
    assert retry_decision(err(code="PROVIDER_TIMEOUT"))[:2] == \
        (True, True)


def test_503_then_success_two_transports_two_audit_rows(factory):
    sleeps = []
    transport = SeqTransport([_http_error(503), Response()])
    provider, budget = _retry_provider(transport, factory,
                                       sleeps=sleeps)
    assert _call(provider).payload == {"a": 1}
    assert len(transport.requests) == 2
    assert sleeps == [0.5]
    rows = _rows(factory)
    assert [r.attempt_no for r in rows] == [1, 2]
    first, second = rows
    assert first.status == "error" and first.network_sent is True
    assert first.usage_source == "unavailable"
    assert first.estimated_cost is None  # unknown, never zero/copied
    assert first.settled_tokens == first.reserved_tokens == RESERVED
    assert second.status == "success"
    assert second.settled_tokens == 5  # actual usage, final row only
    record = budget.records()[0]
    assert record["status"] == "success" and record["attempts"] == 2
    # Logical settled = prior reservation + final actual, once each.
    assert record["settled_tokens"] == RESERVED + 5
    summary = budget.summary()
    assert summary["logical_calls"] == 1
    assert summary["transport_attempts"] == 2
    assert summary["tokens_committed"] == RESERVED + 5
    assert SqlAlchemyAuditSink(factory).daily_committed("USD") == \
        Decimal(first.reserved_cost) + Decimal(second.estimated_cost)


@pytest.mark.parametrize("status", [408, 500, 502, 504])
def test_retryable_statuses_retry_then_success(factory, status):
    transport = SeqTransport([_http_error(status), Response()])
    provider, _ = _retry_provider(transport, factory)
    assert _call(provider).payload == {"a": 1}
    assert len(transport.requests) == 2
    assert len(_rows(factory)) == 2


@pytest.mark.parametrize("status", [400, 401, 403, 501])
def test_non_retryable_statuses_never_retry(factory, status):
    transport = SeqTransport([_http_error(status), Response()])
    provider, budget = _retry_provider(transport, factory)
    with pytest.raises(LLMError) as caught:
        _call(provider)
    assert caught.value.http_status == status
    assert len(transport.requests) == 1
    assert len(_rows(factory)) == 1
    assert budget.records()[0]["status"] == "error"


def test_429_exhausted_no_retry_rate_limited_retries(factory):
    body = json.dumps(
        {"error": {"code": "insufficient_quota"}}).encode()
    transport = SeqTransport([_http_error(429, body=body), Response()])
    provider, _ = _retry_provider(transport, factory)
    with pytest.raises(LLMError) as caught:
        _call(provider)
    assert caught.value.quota_status == "exhausted"
    assert len(transport.requests) == 1

    body = json.dumps(
        {"error": {"type": "rate_limit_exceeded"}}).encode()
    transport = SeqTransport([_http_error(429, body=body), Response()])
    provider, _ = _retry_provider(transport, factory)
    assert _call(provider).payload == {"a": 1}
    assert len(transport.requests) == 2


def test_429_unknown_quota_bounded_and_logged(factory, caplog):
    transport = SeqTransport([_http_error(429)] * 3 + [Response()])
    provider, budget = _retry_provider(transport, factory)
    with caplog.at_level(logging.WARNING, logger="app.llm.budget"):
        with pytest.raises(LLMError) as caught:
            _call(provider)
    assert caught.value.http_status == 429
    # max_retries=2 => exactly 3 transports, bounded.
    assert len(transport.requests) == 3
    assert len(_rows(factory)) == 3
    assert "unrecognized provider rate-limit" in caplog.text
    assert "hello" not in caplog.text  # no prompt in logs
    assert "test-placeholder" not in caplog.text  # no key in logs
    record = budget.records()[0]
    assert record["attempts"] == 3 and record["status"] == "error"
    assert record["settled_tokens"] == 3 * RESERVED


def test_retry_exhaustion_stops_at_three_transports(factory):
    transport = SeqTransport([_http_error(503)] * 5)
    provider, budget = _retry_provider(transport, factory)
    with pytest.raises(LLMError):
        _call(provider)
    assert len(transport.requests) == 3
    rows = _rows(factory)
    assert len(rows) == 3
    assert all(r.status == "error" for r in rows)
    assert budget.summary()["tokens_committed"] == 3 * RESERVED


@pytest.mark.parametrize("error", [
    TimeoutError("t"), urllib.error.URLError("dns")])
def test_timeout_network_retry_keeps_unknown_reservation(factory, error):
    transport = SeqTransport([error, Response()])
    provider, budget = _retry_provider(transport, factory)
    assert _call(provider).payload == {"a": 1}
    first, second = _rows(factory)
    assert first.status == "error" and first.outcome_unknown is True
    assert first.settled_tokens == RESERVED
    assert first.estimated_cost is None
    assert second.status == "success"
    # Conservative double-count, never released, usage not copied.
    assert budget.summary()["tokens_committed"] == RESERVED + 5
    assert SqlAlchemyAuditSink(factory).daily_committed("USD") == \
        Decimal(first.reserved_cost) + Decimal(second.estimated_cost)


def test_retry_after_delay_respected(factory):
    sleeps = []
    transport = SeqTransport(
        [_http_error(503, retry_after="7"), Response()])
    provider, _ = _retry_provider(transport, factory, sleeps=sleeps)
    assert _call(provider).payload == {"a": 1}
    assert sleeps == [7.0]  # not shortened to backoff


def test_retry_delay_exceeds_deadline_stops_without_sleep(factory):
    sleeps = []
    transport = SeqTransport(
        [_http_error(503, retry_after="120"), Response()])
    provider, budget = _retry_provider(transport, factory,
                                       sleeps=sleeps)
    with pytest.raises(LLMError) as caught:
        _call(provider)  # original provider error, not BudgetExceeded
    assert caught.value.http_status == 503
    assert sleeps == [] and len(transport.requests) == 1
    rows = _rows(factory)
    assert len(rows) == 1 and rows[0].status == "error"
    record = budget.records()[0]
    assert record["status"] == "error"
    assert record["rejection_reason"] == \
        "retry_delay_exceeds_deadline"
    assert record["settled_tokens"] == RESERVED
    assert budget.summary()["budget_rejections"] == 0


def test_retry_delay_equal_remaining_stops(factory):
    sleeps = []
    transport = SeqTransport(
        [_http_error(429, retry_after="60"), Response()])
    provider, budget = _retry_provider(
        transport, factory, sleeps=sleeps, total_timeout_s=60)
    with pytest.raises(LLMError):
        _call(provider)
    assert sleeps == [] and len(transport.requests) == 1
    assert budget.records()[0]["status"] == "error"


def test_retry_sleep_then_deadline_exhausted_budget_exceeded(factory):
    now = [1000.0]
    sleeps = []

    def sleep_and_advance(seconds):
        sleeps.append(seconds)
        now[0] += seconds + 60  # deadline passes during the wait

    transport = SeqTransport([_http_error(503), Response()])
    budget = RuntimeBudget(
        BudgetPolicy(pricing=PRICING, max_retries_per_logical_call=2),
        audit_sink=SqlAlchemyAuditSink(factory),
        clock=lambda: now[0])
    provider = governed_provider(_provider(transport), budget=budget,
                                 sleep=sleep_and_advance,
                                 rng=lambda a, b: b)
    with pytest.raises(BudgetExceeded) as caught:
        _call(provider)
    assert caught.value.reason == "total_timeout"
    assert len(transport.requests) == 1  # no request after deadline
    rows = _rows(factory)
    assert len(rows) == 1 and rows[0].status == "error"
    record = budget.records()[0]
    assert record["status"] == "error"
    assert record["rejection_reason"] == "total_timeout"


def _assert_midway_terminal(factory, budget, reason):
    rows = _rows(factory)
    assert all(r.status == "error" for r in rows)  # none reserved
    assert all(r.attempt_no >= 1 for r in rows)  # no rejection row
    # DB persistence, not just memory: reason lands on the last
    # settled attempt row; earlier attempts keep rejection_reason
    # None and their settlement is unchanged.
    assert rows[-1].rejection_reason == reason
    assert all(r.rejection_reason is None for r in rows[:-1])
    record = budget.records()[0]
    assert record["status"] == "error"  # logical terminal, not reserved
    assert record["rejection_reason"] == reason
    assert record["attempts"] == len(rows)
    assert record["settled_tokens"] == len(rows) * RESERVED
    assert budget.summary()["tokens_committed"] == len(rows) * RESERVED
    assert budget.summary()["budget_rejections"] >= 1
    return rows


def test_retry_midway_token_limit_terminal_settlement(factory):
    transport = SeqTransport([_http_error(503), Response()])
    provider, budget = _retry_provider(
        transport, factory, max_tokens=RESERVED)  # only 1 attempt fits
    with pytest.raises(BudgetExceeded) as caught:
        _call(provider)
    assert caught.value.reason == "token_limit"
    assert len(transport.requests) == 1
    _assert_midway_terminal(factory, budget, "token_limit")


def test_retry_midway_daily_cap_terminal_settlement(factory):
    # Reserved cost per attempt from pricing fixture; cap fits one.
    probe = RuntimeBudget(BudgetPolicy(pricing=PRICING))
    reservation = probe.reserve_logical_call(
        operation="t", messages=MSG, provider="p", model="m1")
    reserved_cost = Decimal(reservation.record.reserved_cost)
    transport = SeqTransport([_http_error(503), Response()])
    provider, budget = _retry_provider(
        transport, factory,
        daily_cost_cap=float(reserved_cost * Decimal("1.5")))
    with pytest.raises(BudgetExceeded) as caught:
        _call(provider)
    assert caught.value.reason == "daily_cost_limit"
    assert len(transport.requests) == 1
    rows = _assert_midway_terminal(factory, budget, "daily_cost_limit")
    # Prior reservation not released from the daily ledger.
    assert SqlAlchemyAuditSink(factory).daily_committed("USD") == \
        Decimal(rows[0].reserved_cost)


def test_retry_midway_attempt_limit_terminal_settlement(factory):
    transport = SeqTransport([_http_error(503), Response()])
    provider, budget = _retry_provider(
        transport, factory, max_transport_attempts=4,
        max_logical_calls=4, max_tokens=RESERVED * 4)
    # Consume 3 attempts elsewhere so only one remains in this run.
    budget._attempts = 3
    with pytest.raises(BudgetExceeded) as caught:
        _call(provider)
    assert caught.value.reason == "attempt_limit"
    assert len(transport.requests) == 1
    _assert_midway_terminal(factory, budget, "attempt_limit")


def test_retry_two_failures_then_budget_rejected(factory):
    transport = SeqTransport([_http_error(503)] * 3)
    provider, budget = _retry_provider(
        transport, factory, max_tokens=2 * RESERVED)
    with pytest.raises(BudgetExceeded) as caught:
        _call(provider)
    assert caught.value.reason == "token_limit"
    assert len(transport.requests) == 2
    rows = _assert_midway_terminal(factory, budget, "token_limit")
    assert len(rows) == 2
    assert all(r.estimated_cost is None for r in rows)
    assert all(r.settled_tokens == RESERVED for r in rows)


def test_retry_midway_rejection_reason_persisted_across_restart(
        factory, tmp_path):
    transport = SeqTransport([_http_error(503)] * 3)
    provider, budget = _retry_provider(
        transport, factory, max_tokens=2 * RESERVED)
    with pytest.raises(BudgetExceeded) as caught:
        _call(provider)
    assert caught.value.reason == "token_limit"
    assert len(transport.requests) == 2  # no fake third attempt
    before = [(r.attempt_no, r.status, r.settled_tokens,
               r.reserved_cost, r.rejection_reason)
              for r in _rows(factory)]
    assert before[0][4] is None  # prior attempt untouched
    assert before[1][4] == "token_limit"
    # Simulate restart: brand-new engine/session on the same file.
    reopened = init_db(create_engine(f"sqlite:///{tmp_path}/audit.db"))
    rows = _rows(reopened)
    assert [(r.attempt_no, r.status, r.settled_tokens,
             r.reserved_cost, r.rejection_reason) for r in rows] == before
    assert len(rows) == 2  # still no rejection/fake attempt row
    assert SqlAlchemyAuditSink(reopened).daily_committed("USD") == \
        sum(Decimal(r.reserved_cost) for r in rows)


def test_retry_timeout_then_budget_rejected_keeps_unknown(factory):
    transport = SeqTransport([TimeoutError("t"), Response()])
    provider, budget = _retry_provider(
        transport, factory, max_tokens=RESERVED)
    with pytest.raises(BudgetExceeded):
        _call(provider)
    rows = _assert_midway_terminal(factory, budget, "token_limit")
    assert rows[0].outcome_unknown is True
    assert rows[0].error_code == "PROVIDER_TIMEOUT"
    assert SqlAlchemyAuditSink(factory).daily_committed("USD") == \
        Decimal(rows[0].reserved_cost)


def test_retry_settle_attempt_audit_failure_no_retry(factory):
    class FailingFinishSink(SqlAlchemyAuditSink):
        def finish_attempt(self, record, attempt_no):
            raise AuditPersistenceError("injected settlement failure")

    transport = SeqTransport([_http_error(503), Response()])
    budget = RuntimeBudget(
        BudgetPolicy(pricing=PRICING, max_retries_per_logical_call=2),
        audit_sink=FailingFinishSink(factory))
    provider = governed_provider(_provider(transport), budget=budget,
                                 sleep=lambda s: None,
                                 rng=lambda a, b: b)
    with pytest.raises(AuditPersistenceError):
        _call(provider)
    assert len(transport.requests) == 1  # settlement failure: no retry
    row = _rows(factory)[0]
    assert row.status == "reserved" and row.network_sent is True


def test_retry_mark_sent_failure_attempt2_scheme_a(factory):
    class FailingSecondMarkSink(SqlAlchemyAuditSink):
        def mark_sent(self, logical_call_id, attempt_no):
            if attempt_no == 2:
                raise AuditPersistenceError("injected mark failure")
            return super().mark_sent(logical_call_id, attempt_no)

    transport = SeqTransport([_http_error(503), Response()])
    budget = RuntimeBudget(
        BudgetPolicy(pricing=PRICING, max_retries_per_logical_call=2),
        audit_sink=FailingSecondMarkSink(factory))
    provider = governed_provider(_provider(transport), budget=budget,
                                 sleep=lambda s: None,
                                 rng=lambda a, b: b)
    with pytest.raises(AuditPersistenceError):
        _call(provider)
    assert len(transport.requests) == 1  # second request never sent
    first, second = _rows(factory)
    assert first.status == "error"  # prior settlement preserved
    assert second.status == "reserved"
    assert second.network_sent is False  # unsent, TTL recovery releases
    # Prior conservative reservation was not released.
    assert budget.summary()["tokens_committed"] == 2 * RESERVED


def test_retry_llm_unavailable_attempt2_scheme_a(factory):
    class FlakyInner:
        name = "fake"
        model = "m1"
        available = True

        def __init__(self):
            self.calls = 0

        def complete_structured(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise LLMError("PROVIDER_HTTP_ERROR", "HTTP 503",
                               http_status=503)
            raise LLMUnavailable()

    inner = FlakyInner()
    budget = RuntimeBudget(
        BudgetPolicy(pricing=PRICING, max_retries_per_logical_call=2),
        audit_sink=SqlAlchemyAuditSink(factory))
    provider = BudgetedProvider(inner, budget=budget,
                                sleep=lambda s: None,
                                rng=lambda a, b: b)
    with pytest.raises(LLMUnavailable):
        _call(provider)
    assert inner.calls == 2
    first, second = _rows(factory)
    assert first.status == "error"  # prior sent attempt preserved
    # Prior reservation was not released via release(); the current
    # row was marked sent before the call, so TTL recovery will
    # conservatively turn it unknown rather than release it.
    assert second.status == "reserved"
    assert second.network_sent is True
    assert budget.summary()["tokens_committed"] == 2 * RESERVED
    assert budget.records()[0]["status"] != "released"


def test_retry_disabled_zero_matches_single_transport(factory):
    transport = SeqTransport([_http_error(503), Response()])
    provider, _ = _retry_provider(
        transport, factory, max_retries_per_logical_call=0)
    with pytest.raises(LLMError):
        _call(provider)
    assert len(transport.requests) == 1


def test_extraction_and_explanation_paths_retry_then_succeed(session):
    slots = {"exception_type": "供应商延期", "material_code": "M001",
             "factory_code": "F-SH", "order_code": "WO-2027-001",
             "supplier_code": "S-CELL", "purchase_order_code": "PO-1002",
             "delay_days": 14, "risk_level": "高", "confidence": 0.9,
             "evidence_spans": ["电芯延期14天"], "unknowns": []}
    error503 = LLMError("PROVIDER_HTTP_ERROR", "HTTP 503",
                        http_status=503)
    inner = MockProvider([error503, slots])
    provider = governed_provider(inner, sleep=lambda s: None,
                                 rng=lambda a, b: b)
    result = extract_exception(
        session, "上海电芯供应商延期14天", provider=provider)
    assert result["status"] == "extracted"
    assert len(inner.calls) == 2

    candidates = [
        {"rank": 1, "strategy": "optimized", "title": "优化组合",
         "recommended": True, "producible_before": 140,
         "producible_after": 200, "planned_qty": 200,
         "total_cost": 13352.34, "lead_time_impact_days": 2,
         "risk_score": 0.3, "score": 96.73, "fully_covers": True}]
    draft = {"segments": [{
        "text_template": "服务端推荐方案恢复 {0}/{1}，成本为 {2}。",
        "metric_refs": [
            {"candidate_key": "rank:1", "field": "producible_after"},
            {"candidate_key": "rank:1", "field": "planned_qty"},
            {"candidate_key": "rank:1", "field": "total_cost"}]}]}
    inner = MockProvider(responses_by_task={
        "explain_pareto": [error503, draft]})
    provider = governed_provider(inner, sleep=lambda s: None,
                                 rng=lambda a, b: b)
    result = explain_pareto_candidates(candidates, provider=provider)
    assert result["status"] == "generated"
    assert len(inner.calls) == 2

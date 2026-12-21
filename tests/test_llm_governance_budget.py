"""Stage 3D-B-A: unified LLM runtime budget framework.

All tests use Mock/Fake providers and injected clocks; no real model
call is made or claimed.
"""
import json
import threading

import pytest

from app.llm import (BudgetExceeded, BudgetPolicy, BudgetedProvider,
                     MockProvider, NullProvider, RuntimeBudget,
                     extract_exception, governed_provider)
from app.llm.budget import estimate_input_tokens
from app.llm.explanation import explain_pareto_candidates
from app.llm.provider import (LLMError, LLMResult,
                              OpenAICompatibleProvider, provider_from_env)

MSG = [{"role": "user", "content": "x" * 100}]


def _call(provider, task="extract_exception", repair=False):
    return provider.complete_structured(
        task=task, messages=MSG, schema_name="S", repair=repair)


def test_policy_defaults_and_env_and_validation():
    policy = BudgetPolicy()
    assert (policy.max_logical_calls, policy.max_transport_attempts,
            policy.max_repair_retries, policy.max_tokens,
            policy.max_output_tokens, policy.total_timeout_s) == \
        (4, 12, 1, 60_000, 1_024, 60.0)
    assert policy.max_cost_per_run is None
    assert policy.daily_cost_cap is None
    env_policy = BudgetPolicy.from_env({
        "SUPPLYMIND_LLM_MAX_CALLS_PER_RUN": "2",
        "SUPPLYMIND_LLM_TOTAL_TIMEOUT_S": "30"})
    assert env_policy.max_logical_calls == 2
    assert env_policy.total_timeout_s == 30.0
    with pytest.raises(ValueError):
        BudgetPolicy(max_logical_calls=-1)
    with pytest.raises(ValueError):
        BudgetPolicy(total_timeout_s=0)
    with pytest.raises(ValueError):
        BudgetPolicy.from_env({"SUPPLYMIND_LLM_MAX_TOKENS_PER_RUN": "abc"})


def test_logical_limit_rejects_before_network():
    inner = MockProvider([{"a": 1}] * 3)
    provider = governed_provider(
        inner, policy=BudgetPolicy(max_logical_calls=2,
                                   max_transport_attempts=12))
    _call(provider)
    _call(provider)
    with pytest.raises(BudgetExceeded) as exc:
        _call(provider)
    assert exc.value.code == "BUDGET_EXCEEDED"
    assert exc.value.reason == "logical_call_limit"
    assert len(inner.calls) == 2  # rejection happened pre-network
    assert provider.budget.summary()["budget_rejections"] == 1


def test_repair_counted_separately():
    inner = MockProvider([{"a": 1}] * 4)
    provider = governed_provider(inner)  # repair limit 1
    _call(provider)
    _call(provider, repair=True)
    with pytest.raises(BudgetExceeded) as exc:
        _call(provider, repair=True)
    assert exc.value.reason == "repair_limit"
    assert provider.budget.summary()["repair_calls"] == 1
    assert provider.budget.summary()["logical_calls"] == 2


def test_token_reservation_and_settlement_actual():
    inner = MockProvider([LLMResult(
        payload={"a": 1}, provider="mock", model="m",
        usage={"prompt_tokens": 10, "completion_tokens": 5})])
    provider = governed_provider(inner)
    _call(provider)
    record = provider.budget.records()[0]
    assert record["reserved_tokens"] == \
        estimate_input_tokens(MSG, 0.6) + 1024
    assert record["settled_tokens"] == 15
    assert record["usage_source"] == "provider_reported"
    assert provider.budget.summary()["tokens_committed"] == 15


def test_unknown_usage_settles_reserved_never_zero():
    inner = MockProvider([LLMResult(payload={"a": 1}, provider="mock",
                                    model="m", usage={})])
    provider = governed_provider(inner)
    _call(provider)
    record = provider.budget.records()[0]
    assert record["usage_source"] == "unavailable"
    assert record["settled_tokens"] == record["reserved_tokens"] > 0
    assert provider.budget.summary()["unknown_usage_calls"] == 1


def test_token_limit_rejects_before_network():
    inner = MockProvider([{"a": 1}])
    provider = governed_provider(
        inner, policy=BudgetPolicy(max_tokens=500))
    with pytest.raises(BudgetExceeded) as exc:
        _call(provider)
    assert exc.value.reason == "token_limit"
    assert inner.calls == []


def test_attempt_reservation_interface_and_limit():
    budget = RuntimeBudget(BudgetPolicy(max_transport_attempts=4,
                                        max_logical_calls=4))
    reservation = budget.reserve_logical_call(
        operation="t", messages=MSG)
    assert budget.reserve_attempt(reservation) == 2
    assert budget.reserve_attempt(reservation) == 3
    assert budget.reserve_attempt(reservation) == 4
    with pytest.raises(BudgetExceeded) as exc:
        budget.reserve_attempt(reservation)
    assert exc.value.reason == "attempt_limit"
    assert budget.summary()["transport_attempts"] == 4


def test_total_deadline_shared_across_calls_fake_clock():
    now = [1000.0]
    budget = RuntimeBudget(BudgetPolicy(total_timeout_s=60),
                           clock=lambda: now[0])
    inner = MockProvider([{"a": 1}, {"a": 1}])
    provider = BudgetedProvider(inner, budget=budget)
    _call(provider)
    now[0] += 61  # repair/retry consume the same remaining time
    with pytest.raises(BudgetExceeded) as exc:
        _call(provider, repair=True)
    assert exc.value.reason == "total_timeout"
    assert len(inner.calls) == 1


def test_timeout_outcome_unknown_not_released():
    # One-failure fallback semantics: transport retry explicitly off.
    inner = MockProvider([LLMError("PROVIDER_NETWORK_ERROR", "timeout")])
    provider = governed_provider(
        inner, policy=BudgetPolicy(max_retries_per_logical_call=0))
    with pytest.raises(LLMError):
        _call(provider)
    record = provider.budget.records()[0]
    assert record["status"] == "error"
    assert record["outcome_unknown"] is True
    assert record["settled_tokens"] == record["reserved_tokens"]
    assert provider.budget.summary()["tokens_committed"] == \
        record["reserved_tokens"]


def test_unavailable_releases_reservation():
    class Unavailable:
        name = "fake"
        model = "m"
        available = True

        def complete_structured(self, **kwargs):
            from app.llm.provider import LLMUnavailable
            raise LLMUnavailable()

    provider = governed_provider(Unavailable())
    with pytest.raises(LLMError):
        _call(provider)
    summary = provider.budget.summary()
    assert summary["logical_calls"] == 0
    assert summary["tokens_committed"] == 0
    assert provider.budget.records()[0]["status"] == "released"


def test_run_isolation_and_shared_budget():
    shared_inner = MockProvider([{"a": 1}, {"a": 1}])
    shared = governed_provider(shared_inner)
    _call(shared, task="tool_suggestion")
    _call(shared, task="explain_pareto")  # same run budget
    assert shared.budget.summary()["logical_calls"] == 2
    assert governed_provider(shared) is shared  # never split silently
    other = governed_provider(MockProvider([{"a": 1}]))
    assert other.budget.runtime_run_id != shared.budget.runtime_run_id
    assert other.budget.summary()["logical_calls"] == 0
    records = shared.budget.records()
    assert {r["operation"] for r in records} == \
        {"tool_suggestion", "explain_pareto"}
    assert len({r["logical_call_id"] for r in records}) == 2
    assert {r["runtime_run_id"] for r in records} == \
        {shared.budget.runtime_run_id}


def test_concurrent_reservation_only_one_passes():
    # Token budget fits exactly one reservation; barrier-synchronised
    # threads must not both pass the check.
    reserved = estimate_input_tokens(MSG, 0.6) + 1024
    budget = RuntimeBudget(BudgetPolicy(max_tokens=reserved))
    barrier = threading.Barrier(2)
    outcomes = []

    def worker():
        barrier.wait(timeout=5)
        try:
            budget.reserve_logical_call(operation="t", messages=MSG)
            outcomes.append("ok")
        except BudgetExceeded:
            outcomes.append("rejected")

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert sorted(outcomes) == ["ok", "rejected"]
    assert budget.summary()["logical_calls"] == 1
    assert budget.summary()["tokens_committed"] == reserved


def test_max_output_tokens_passed_to_provider():
    inner = MockProvider([{"a": 1}])
    provider = governed_provider(
        inner, policy=BudgetPolicy(max_output_tokens=777))
    _call(provider)
    assert inner.calls[0]["max_output_tokens"] == 777
    assert inner.calls[0]["timeout_s"] is not None


def test_openai_body_contains_max_tokens():
    captured = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({
                "choices": [{"message": {"content": '{"a": 1}'}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            }).encode()

    def opener(request, timeout):
        captured["body"] = json.loads(request.data.decode())
        captured["timeout"] = timeout
        return Response()

    raw = OpenAICompatibleProvider(
        api_key="placeholder", base_url="https://example.invalid/v1",
        model="m", opener=opener)
    provider = governed_provider(raw)
    _call(provider)
    assert captured["body"]["max_tokens"] == 1024
    assert captured["timeout"] <= 15


def test_provider_from_env_governs_real_and_null_without_key():
    assert isinstance(provider_from_env({}), NullProvider)
    provider = provider_from_env({"SUPPLYMIND_LLM_API_KEY": "placeholder"})
    assert isinstance(provider, BudgetedProvider)
    assert provider.available is True
    assert provider.budget.policy.max_logical_calls == 4


def test_extraction_repair_marked_and_budget_fallback(session):
    bad = {"delay_days": "not-a-number"}
    good = {"exception_type": "供应商延期", "material_code": "M001",
            "delay_days": 14}
    inner = MockProvider([bad, good])
    provider = governed_provider(inner)
    result = extract_exception(session, "M001延期14天", provider=provider)
    assert result["llm_used"] is True
    records = provider.budget.records()
    assert [r["repair"] for r in records] == [False, True]
    assert provider.budget.summary()["repair_calls"] == 1

    exhausted = governed_provider(
        MockProvider([good]), policy=BudgetPolicy(max_tokens=10))
    result = extract_exception(session, "M001延期14天",
                               provider=exhausted)
    assert result["llm_used"] is False
    assert "BUDGET_EXCEEDED" in result["fallback_reason"]


def test_explanation_budget_exhausted_template_fallback():
    candidates = [
        {"rank": 1, "strategy": "optimized", "title": "a",
         "recommended": True, "producible_before": 140,
         "producible_after": 200, "planned_qty": 200,
         "total_cost": 100.0, "lead_time_impact_days": 2,
         "risk_score": 0.3, "score": 90.0, "fully_covers": True},
        {"rank": 2, "strategy": "optimized", "title": "b",
         "recommended": False, "producible_before": 140,
         "producible_after": 200, "planned_qty": 200,
         "total_cost": 200.0, "lead_time_impact_days": 2,
         "risk_score": 0.2, "score": 80.0, "fully_covers": True},
    ]
    provider = governed_provider(
        MockProvider([{"segments": []}]),
        policy=BudgetPolicy(max_tokens=10))
    result = explain_pareto_candidates(candidates, provider=provider)
    assert result["llm_used"] is False
    assert "BUDGET_EXCEEDED" in result["fallback_reason"]
    assert result["text"]  # deterministic template still rendered

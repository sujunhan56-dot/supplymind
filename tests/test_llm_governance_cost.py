"""Stage 3D-B-B: token usage normalization + cost accounting.

Mock/Fake only; estimated cost is never a real bill and no real
model call is made or claimed. Budget concurrency guarantees are
single-process, shared-RuntimeBudget only.
"""
import json
import threading
from decimal import Decimal

import pytest

from app.llm import (BudgetExceeded, BudgetPolicy, CostEstimator,
                     DailyCostLedger, MockProvider, PricingConfig,
                     RuntimeBudget, governed_provider, normalize_usage)
from app.llm.provider import LLMError, LLMResult

MSG = [{"role": "user", "content": "x" * 100}]
PRICING = PricingConfig.from_dict({
    "pricing_version": "test-v1", "currency": "USD",
    "models": {
        "m1": {"input_price": 2, "output_price": 8,
               "cached_input_price": 0.5, "unit_tokens": 1_000_000,
               "source": "test fixture, not a real price"},
        "m2": {"input_price": 1, "output_price": 1,
               "unit_tokens": 1000},
    }})


class FakeReal:
    """Non-Mock provider: subject to real-cost limits."""
    name = "fake-real"
    model = "m1"
    available = True

    def __init__(self, usage=None, error=None):
        self.usage = usage if usage is not None else {
            "prompt_tokens": 1000, "completion_tokens": 500,
            "total_tokens": 1500}
        self.error = error
        self.calls = 0

    def complete_structured(self, *, task, messages, schema_name,
                            max_output_tokens=None, timeout_s=None):
        self.calls += 1
        if self.error:
            raise self.error
        return LLMResult(payload={"a": 1}, provider=self.name,
                         model=self.model, usage=self.usage)


def _call(provider):
    return provider.complete_structured(
        task="extract_exception", messages=MSG, schema_name="S")


def test_normalize_both_namings_and_cached_alias():
    u = normalize_usage({"prompt_tokens": 10, "completion_tokens": 5,
                         "prompt_cache_hit_tokens": 4})
    assert (u.input_tokens, u.output_tokens, u.total_tokens,
            u.cached_tokens, u.source, u.available) == \
        (10, 5, 15, 4, "provider_reported", True)
    u2 = normalize_usage({"input_tokens": 3, "output_tokens": 2,
                          "total_tokens": 5})
    assert u2.total_tokens == 5 and not u2.inconsistent


def test_normalize_inconsistent_total_recomputed_flagged():
    u = normalize_usage({"prompt_tokens": 10, "completion_tokens": 5,
                         "total_tokens": 999})
    assert u.total_tokens == 15 and u.inconsistent is True


@pytest.mark.parametrize("raw", [
    {}, None, {"prompt_tokens": -1, "completion_tokens": 5},
    {"prompt_tokens": 1.5, "completion_tokens": 5},
    {"prompt_tokens": 10},  # one side only: unusable
    {"prompt_tokens": 5, "completion_tokens": 5, "cached_tokens": 9},
])
def test_normalize_malformed_unavailable_never_zero(raw):
    u = normalize_usage(raw)
    assert u.available is False and u.source == "unavailable"
    assert u.total_tokens is None


def test_cost_formula_units_cached_and_models():
    est = CostEstimator(PRICING)
    cost = est.estimate(model="m1", input_tokens=1_000_000,
                        output_tokens=500_000, cached_tokens=200_000)
    # 0.8M*2 + 0.2M*0.5 + 0.5M*8 per 1M = 1.6+0.1+4.0
    assert cost.amount == Decimal("5.7")
    assert cost.currency == "USD" and cost.pricing_version == "test-v1"
    assert cost.cached_pricing == "priced" and cost.complete
    per_1k = est.estimate(model="m2", input_tokens=2000,
                           output_tokens=1000, cached_tokens=500)
    # input total includes cached: (1.5k+0.5k)*1 + 1k*1 per 1k = 3
    assert per_1k.amount == Decimal("3")
    assert per_1k.cached_pricing == "fallback_input_price"


def test_cost_unknown_model_or_usage_never_zero():
    est = CostEstimator(PRICING)
    unknown = est.estimate(model="nope", input_tokens=10,
                           output_tokens=10)
    assert unknown.amount is None and not unknown.complete
    missing = est.estimate(model="m1", input_tokens=None,
                           output_tokens=None)
    assert missing.amount is None
    assert CostEstimator(None).estimate(
        model="m1", input_tokens=1, output_tokens=1).amount is None


def test_pricing_config_validation_and_env():
    with pytest.raises(ValueError):
        PricingConfig.from_dict({"pricing_version": "v",
                                 "currency": "usd", "models": {}})
    with pytest.raises(ValueError):
        PricingConfig.from_dict({
            "pricing_version": "v", "currency": "USD",
            "models": {"m": {"input_price": -1, "output_price": 1}}})
    with pytest.raises(ValueError):  # mixed currency
        PricingConfig.from_dict({
            "pricing_version": "v", "currency": "USD",
            "models": {"m": {"input_price": 1, "output_price": 1,
                             "currency": "CNY"}}})
    policy = BudgetPolicy.from_env({
        "SUPPLYMIND_LLM_PRICING_CONFIG": json.dumps({
            "pricing_version": "env-v", "currency": "CNY",
            "models": {"m": {"input_price": "0.5",
                             "output_price": 2}}}),
        "SUPPLYMIND_LLM_MAX_COST_PER_RUN": "1.5"})
    assert policy.pricing.currency == "CNY"
    assert policy.max_cost_per_run == 1.5
    with pytest.raises(ValueError):
        BudgetPolicy.from_env(
            {"SUPPLYMIND_LLM_PRICING_CONFIG": "{bad json"})


def test_cost_cap_rejects_before_network_and_settles_actual():
    inner = FakeReal()
    provider = governed_provider(inner, policy=BudgetPolicy(
        pricing=PRICING, max_cost_per_run=0.001))
    with pytest.raises(BudgetExceeded) as exc:
        _call(provider)
    assert exc.value.reason == "cost_limit"
    assert inner.calls == 0

    inner2 = FakeReal()
    provider2 = governed_provider(inner2, policy=BudgetPolicy(
        pricing=PRICING, max_cost_per_run=1))
    _call(provider2)
    record = provider2.budget.records()[0]
    # (1000*2 + 500*8)/1M = 0.006, snapshot + version recorded
    assert Decimal(record["estimated_cost"]) == Decimal("0.006")
    assert record["pricing_version"] == "test-v1"
    assert record["price_snapshot"]["input_price"] == "2"
    assert record["usage_source"] == "provider_reported"
    summary = provider2.budget.summary()
    assert Decimal(summary["known_cost_total"]) == Decimal("0.006")
    assert summary["cost_data_complete"] is True
    assert summary["single_process"] is True


def test_cost_cap_fail_closed_pricing_unknown_mock_exempt():
    inner = FakeReal()
    provider = governed_provider(
        inner, policy=BudgetPolicy(max_cost_per_run=10))  # no pricing
    with pytest.raises(BudgetExceeded) as exc:
        _call(provider)
    assert exc.value.reason == "pricing_unknown"
    assert inner.calls == 0
    # Mock exempt from real-cost limit, still counted + audited.
    mock = governed_provider(
        MockProvider([{"a": 1}]),
        policy=BudgetPolicy(max_cost_per_run=0))
    _call(mock)
    record = mock.budget.records()[0]
    assert record["cost_exempt"] is True
    assert record["usage_source"] == "estimated"
    assert record["input_tokens"] > 0  # no zero-filled mock usage
    assert mock.budget.summary()["logical_calls"] == 1


def test_unknown_usage_cost_unknown_reservation_kept():
    inner = FakeReal(usage={})
    provider = governed_provider(inner, policy=BudgetPolicy(
        pricing=PRICING, max_cost_per_run=1))
    _call(provider)
    record = provider.budget.records()[0]
    assert record["usage_source"] == "unavailable"
    assert record["estimated_cost"] is None
    assert record["reserved_cost"] is not None
    summary = provider.budget.summary()
    assert summary["unknown_cost_calls"] == 1
    assert summary["cost_data_complete"] is False
    assert Decimal(summary["cost_committed"]) == \
        Decimal(record["reserved_cost"])


def test_provider_error_cost_unknown_not_zero():
    inner = FakeReal(error=LLMError("PROVIDER_HTTP_ERROR", "HTTP 500"))
    provider = governed_provider(inner, policy=BudgetPolicy(
        pricing=PRICING, max_cost_per_run=1))
    with pytest.raises(LLMError):
        _call(provider)
    record = provider.budget.records()[0]
    assert record["status"] == "error"
    assert record["estimated_cost"] is None
    assert record["settled_tokens"] == record["reserved_tokens"]


def test_daily_cap_single_process_ledger_shared_across_runs():
    ledger = DailyCostLedger(day_provider=lambda: "2026-12-19")
    policy = BudgetPolicy(pricing=PRICING, daily_cost_cap=0.01)
    first = governed_provider(FakeReal(), budget=RuntimeBudget(
        policy, daily_ledger=ledger))
    _call(first)  # settles 0.006 of 0.01 daily cap
    second_inner = FakeReal()
    second = governed_provider(second_inner, budget=RuntimeBudget(
        policy, daily_ledger=ledger))
    with pytest.raises(BudgetExceeded) as exc:
        _call(second)  # reservation alone exceeds remaining daily cap
    assert exc.value.reason == "daily_cost_limit"
    assert second_inner.calls == 0


def test_daily_cap_fail_closed_without_pricing():
    inner = FakeReal()
    provider = governed_provider(
        inner, policy=BudgetPolicy(daily_cost_cap=5))
    with pytest.raises(BudgetExceeded) as exc:
        _call(provider)
    assert exc.value.reason == "pricing_unknown"
    assert inner.calls == 0


def test_concurrent_cost_reservation_only_one_passes():
    # Cap fits exactly one reservation; barrier threads sharing one
    # RuntimeBudget (single process) must not both pass.
    budget = RuntimeBudget(BudgetPolicy(
        pricing=PRICING, max_cost_per_run=0.01))
    barrier = threading.Barrier(2)
    outcomes = []

    def worker():
        barrier.wait(timeout=5)
        try:
            budget.reserve_logical_call(
                operation="t", messages=MSG, provider="fake-real",
                model="m1")
            outcomes.append("ok")
        except BudgetExceeded:
            outcomes.append("rejected")

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert sorted(outcomes) == ["ok", "rejected"]

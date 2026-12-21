"""Token usage normalization and model cost accounting (3D-B-B).

Usage is never fabricated: provider-reported, locally estimated and
unavailable are distinct sources, unknown cost is None (never zero),
and every cost carries the pricing version + unit-price snapshot it
was computed with so later price changes cannot rewrite history.
Estimated cost is not a real bill.
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation


def estimate_input_tokens(messages: list[dict], factor: float) -> int:
    """Conservative local estimate; always labelled estimated."""
    chars = 0
    for message in messages or []:
        content = message.get("content", "") if isinstance(
            message, dict) else ""
        chars += len(content) if isinstance(content, str) else len(
            str(content))
    return max(1, math.ceil(chars * factor))


@dataclass(frozen=True)
class Usage:
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    cached_tokens: int | None
    source: str  # provider_reported|estimated|unavailable
    available: bool
    inconsistent: bool = False

    def to_dict(self) -> dict:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "cached_tokens": self.cached_tokens,
            "usage_source": self.source,
            "usage_available": self.available,
            "usage_inconsistent": self.inconsistent,
        }


def _token_value(raw: dict, *names: str):
    for name in names:
        if name in raw and raw[name] is not None:
            value = raw[name]
            if not isinstance(value, int) or isinstance(value, bool) \
                    or value < 0:
                return None, False
            return value, True
    return None, True


def normalize_usage(raw: dict | None) -> Usage:
    """Normalize provider usage at the governance boundary.

    Accepts prompt/completion and input/output naming, cached-token
    aliases, derives total when missing, recomputes total from
    input+output when inconsistent (flagged), and degrades any
    malformed value to unavailable rather than guessing.
    """
    if not isinstance(raw, dict) or not raw:
        return Usage(None, None, None, None, "unavailable", False)
    source = raw.get("usage_source") or (
        "estimated" if raw.get("estimated") else "provider_reported")
    if source not in ("provider_reported", "estimated"):
        return Usage(None, None, None, None, "unavailable", False)
    input_tokens, ok1 = _token_value(
        raw, "prompt_tokens", "input_tokens")
    output_tokens, ok2 = _token_value(
        raw, "completion_tokens", "output_tokens")
    total_tokens, ok3 = _token_value(raw, "total_tokens")
    cached_tokens, ok4 = _token_value(
        raw, "cached_tokens", "prompt_cache_hit_tokens",
        "cache_read_input_tokens")
    if not (ok1 and ok2 and ok3 and ok4):
        return Usage(None, None, None, None, "unavailable", False)
    if cached_tokens is not None and input_tokens is not None \
            and cached_tokens > input_tokens:
        return Usage(None, None, None, None, "unavailable", False)
    inconsistent = False
    if input_tokens is not None and output_tokens is not None:
        derived = input_tokens + output_tokens
        if total_tokens is None:
            total_tokens = derived
        elif total_tokens != derived:
            total_tokens = derived
            inconsistent = True
    elif total_tokens is None:
        # Only one side (or none) reported: not usable for costing.
        return Usage(input_tokens, output_tokens, None, cached_tokens,
                     "unavailable", False)
    return Usage(input_tokens, output_tokens, total_tokens,
                 cached_tokens, source, True, inconsistent)


@dataclass(frozen=True)
class ModelPrice:
    model: str
    input_price: Decimal
    output_price: Decimal
    cached_input_price: Decimal | None
    unit_tokens: int
    source: str = ""

    def snapshot(self) -> dict:
        return {
            "input_price": str(self.input_price),
            "output_price": str(self.output_price),
            "cached_input_price": (
                str(self.cached_input_price)
                if self.cached_input_price is not None else None),
            "unit_tokens": self.unit_tokens,
        }


@dataclass(frozen=True)
class PricingConfig:
    pricing_version: str
    currency: str
    models: dict  # model -> ModelPrice

    def price_for(self, model: str) -> ModelPrice | None:
        return self.models.get(model)

    @classmethod
    def from_dict(cls, data) -> "PricingConfig":
        if not isinstance(data, dict):
            raise ValueError("LLM 价格配置必须是 JSON 对象")
        version = data.get("pricing_version")
        currency = data.get("currency")
        models = data.get("models")
        if not isinstance(version, str) or not version.strip():
            raise ValueError("LLM 价格配置缺少 pricing_version")
        if not isinstance(currency, str) or len(currency) != 3 \
                or not currency.isalpha() or currency != currency.upper():
            raise ValueError("LLM 价格配置 currency 必须是 3 字母大写代码")
        if not isinstance(models, dict) or not models:
            raise ValueError("LLM 价格配置 models 不能为空")
        parsed = {}
        for model, spec in models.items():
            if not isinstance(model, str) or not model \
                    or not isinstance(spec, dict):
                raise ValueError(f"LLM 价格配置模型条目非法: {model!r}")
            if "currency" in spec and spec["currency"] != currency:
                raise ValueError("LLM 价格配置不允许混用货币")
            parsed[model] = ModelPrice(
                model=model,
                input_price=_price(spec.get("input_price"), model),
                output_price=_price(spec.get("output_price"), model),
                cached_input_price=(
                    _price(spec["cached_input_price"], model)
                    if spec.get("cached_input_price") is not None
                    else None),
                unit_tokens=_unit(spec.get("unit_tokens", 1_000_000),
                                  model),
                source=str(spec.get("source", "")))
        return cls(pricing_version=version, currency=currency,
                   models=parsed)

    @classmethod
    def from_env_value(cls, raw: str) -> "PricingConfig":
        """Inline JSON or a path to a JSON file."""
        text = raw.strip()
        if not text.startswith("{"):
            with open(text, encoding="utf-8") as handle:
                text = handle.read()
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"LLM 价格配置 JSON 非法: {exc}") from exc
        return cls.from_dict(data)


def _price(value, model: str) -> Decimal:
    if value is None or isinstance(value, bool):
        raise ValueError(f"LLM 价格配置 {model} 缺少合法单价")
    try:
        price = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(
            f"LLM 价格配置 {model} 单价非法: {value!r}") from None
    if not price.is_finite() or price < 0:
        raise ValueError(f"LLM 价格配置 {model} 单价不能为负数")
    return price


def _unit(value, model: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"LLM 价格配置 {model} unit_tokens 必须为正整数")
    return value


@dataclass(frozen=True)
class CostEstimate:
    amount: Decimal | None  # None = unknown, never zero-filled
    currency: str | None
    pricing_version: str | None
    complete: bool
    estimated: bool
    cached_pricing: str | None = None  # priced|fallback_input_price|None
    price_snapshot: dict | None = None

    def to_dict(self) -> dict:
        return {
            "estimated_cost": (str(self.amount)
                               if self.amount is not None else None),
            "currency": self.currency,
            "pricing_version": self.pricing_version,
            "cost_complete": self.complete,
            "cost_estimated": self.estimated,
            "cached_pricing": self.cached_pricing,
            "price_snapshot": self.price_snapshot,
        }


class CostEstimator:
    """Pure cost computation; no FastAPI/ORM/business dependency."""

    def __init__(self, pricing: PricingConfig | None):
        self.pricing = pricing

    def estimate(self, *, model: str, input_tokens: int | None,
                 output_tokens: int | None,
                 cached_tokens: int | None = None,
                 usage_source: str = "provider_reported"
                 ) -> CostEstimate:
        if self.pricing is None:
            return CostEstimate(None, None, None, False, False)
        price = self.pricing.price_for(model)
        if price is None:
            return CostEstimate(None, self.pricing.currency,
                                self.pricing.pricing_version,
                                False, False)
        if input_tokens is None or output_tokens is None:
            return CostEstimate(None, self.pricing.currency,
                                self.pricing.pricing_version,
                                False, False,
                                price_snapshot=price.snapshot())
        cached = cached_tokens or 0
        cached_pricing = None
        if cached_tokens is not None:
            if price.cached_input_price is not None:
                cached_price = price.cached_input_price
                cached_pricing = "priced"
            else:
                cached_price = price.input_price
                cached_pricing = "fallback_input_price"
        else:
            cached_price = price.input_price
        unit = Decimal(price.unit_tokens)
        amount = (
            Decimal(input_tokens - cached) / unit * price.input_price
            + Decimal(cached) / unit * cached_price
            + Decimal(output_tokens) / unit * price.output_price)
        return CostEstimate(
            amount=amount, currency=self.pricing.currency,
            pricing_version=self.pricing.pricing_version, complete=True,
            estimated=(usage_source == "estimated"),
            cached_pricing=cached_pricing,
            price_snapshot=price.snapshot())


def pricing_from_env(env: dict | None = None) -> PricingConfig | None:
    env = os.environ if env is None else env
    raw = env.get("SUPPLYMIND_LLM_PRICING_CONFIG")
    if raw is None or raw == "":
        return None
    return PricingConfig.from_env_value(raw)

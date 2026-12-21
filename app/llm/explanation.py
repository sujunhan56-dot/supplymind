"""Pareto explanation generation (stage 3C).

The LLM writes qualitative templates plus structured metric
references only. Every rendered number is taken by the server from a
validated candidate field. Invalid, injected, or unavailable model
output falls back to a deterministic comparison. This module is
read-only: it cannot approve, execute, persist, roll back, close an
exception, or modify inventory.
"""
from __future__ import annotations

import time
from typing import get_args

from pydantic import ValidationError

from ..decision.context import canonical_hash
from .guard import (injection_signals, normalize_candidates,
                    render_explanation, template_explanation,
                    validate_generated_explanation)
from .prompts import EXPLANATION_PROMPT_VERSION, explanation_messages
from .provider import LLMError, LLMProvider, provider_from_env
from .schemas import ExplanationDraft, MetricField

_ALLOWED_FIELDS = list(get_args(MetricField))


def _result(*, rendered: dict, candidates: list[dict], provider,
            status: str, llm_used: bool, untrusted_context: str,
            usage: dict | None = None, latency_ms: float = 0.0,
            fallback_reason: str | None = None) -> dict:
    return {
        "status": status,
        "llm_used": llm_used,
        "text": rendered["text"],
        "metric_refs": rendered["metric_refs"],
        "source": rendered["source"],
        "assumption_version": rendered["assumption_version"],
        "candidate_keys": [c["candidate_key"] for c in candidates],
        "provider": getattr(provider, "name", "null"),
        "model": getattr(provider, "model", ""),
        "prompt_version": EXPLANATION_PROMPT_VERSION,
        "input_hash": canonical_hash({
            "candidates": candidates,
            "untrusted_context_hash": canonical_hash(
                {"text": untrusted_context}),
        }),
        "output_hash": canonical_hash({
            "text": rendered["text"],
            "metric_refs": rendered["metric_refs"],
            "source": rendered["source"],
        }),
        "usage": usage or {},
        "latency_ms": latency_ms,
        "fallback_reason": fallback_reason,
        "injection_signals": injection_signals(untrusted_context),
    }


def _fallback(candidates: list[dict], provider, *,
              untrusted_context: str, reason: str,
              status: str = "fallback") -> dict:
    return _result(
        rendered=template_explanation(candidates), candidates=candidates,
        provider=provider, status=status, llm_used=False,
        untrusted_context=untrusted_context, fallback_reason=reason)


def explain_pareto_candidates(candidates: list[dict], *,
                              provider: LLMProvider | None = None,
                              untrusted_context: str = "") -> dict:
    """Explain trusted server candidates; never accept client metrics.

    Callers must pass candidates produced/persisted by the decision or
    optimisation layer. Candidate shape and ranges are validated here,
    but provenance remains the caller's server-side responsibility;
    the HTTP endpoint therefore loads candidates from an AgentRun
    instead of accepting them in the request body.
    """
    rows = normalize_candidates(candidates)
    provider = provider or provider_from_env()
    if not rows:
        return _result(
            rendered=template_explanation(rows), candidates=rows,
            provider=provider, status="no_candidates", llm_used=False,
            untrusted_context=untrusted_context,
            fallback_reason="没有 Pareto 候选可解释")
    if not getattr(provider, "available", False):
        return _fallback(
            rows, provider, untrusted_context=untrusted_context,
            reason="LLM 未配置或不可用，使用确定性模板解释",
            status="unavailable_fallback")

    started = time.monotonic()
    repair_error: str | None = None
    # One repair retry for schema/guard failures. Transport/provider
    # errors fall back immediately; provider is single-transport.
    for attempt in range(2):
        messages = explanation_messages(
            trusted_candidates=rows,
            allowed_metric_fields=_ALLOWED_FIELDS,
            untrusted_context=untrusted_context,
            repair_error=repair_error)
        try:
            # Schema repair is a new logical call; mark it so the
            # budget framework counts it separately (bare providers
            # without the flag keep the original signature).
            repair_kw = ({"repair": attempt > 0}
                         if getattr(provider, "supports_repair_flag",
                                    False) else {})
            result = provider.complete_structured(
                task="explain_pareto", messages=messages,
                schema_name="ExplanationDraft", **repair_kw)
            draft = ExplanationDraft(**result.payload)
            validate_generated_explanation(rows, draft)
            rendered = render_explanation(rows, draft)
            if rendered["source"] != "llm_structured_metric_refs":
                raise ValueError(
                    rendered.get("fallback_reason") or "解释渲染校验失败")
            return _result(
                rendered=rendered, candidates=rows, provider=provider,
                status="generated", llm_used=True,
                untrusted_context=untrusted_context, usage=result.usage,
                latency_ms=(result.latency_ms
                            or (time.monotonic() - started) * 1000))
        except (ValidationError, ValueError) as exc:
            repair_error = str(exc)
            if attempt == 1:
                return _fallback(
                    rows, provider, untrusted_context=untrusted_context,
                    reason="LLM 解释未通过结构化指标引用校验，已回退模板")
        except LLMError as exc:
            return _fallback(
                rows, provider, untrusted_context=untrusted_context,
                reason=f"LLM 调用失败（{exc.code}），已回退模板")
        except Exception as exc:  # non-critical explanation path
            return _fallback(
                rows, provider, untrusted_context=untrusted_context,
                reason=f"LLM 解释生成异常（{type(exc).__name__}），已回退模板")
    raise AssertionError("unreachable")

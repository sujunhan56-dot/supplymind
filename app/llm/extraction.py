"""Natural-language exception extraction (stage 3A).

Read-only: extraction never creates an exception, plan, approval, or
inventory change. Invalid/hallucinated entities become clarification
items. Without a key, NullProvider produces an explicit fallback.
"""
from __future__ import annotations

import time

from pydantic import ValidationError
from sqlalchemy.orm import Session

from ..decision.context import canonical_hash
from .guard import entity_catalog, injection_signals, missing_slots, validate_slots
from .prompts import EXTRACT_PROMPT_VERSION, extraction_messages
from .provider import LLMError, LLMProvider, provider_from_env
from .schemas import ExtractedSlots


def _fallback(*, text: str, known_context: dict | None, provider,
              reason: str, status: str = "fallback") -> dict:
    slots = ExtractedSlots()
    data = slots.model_dump()
    for field, value in (known_context or {}).items():
        if field in data and value is not None:
            data[field] = value
    missing = missing_slots(data)
    return {
        "status": status,
        "llm_used": False,
        "slots": data,
        "invalid_entities": [],
        "missing": missing,
        "needs_clarification": bool(missing),
        "injection_signals": injection_signals(text),
        "provider": getattr(provider, "name", "null"),
        "model": getattr(provider, "model", ""),
        "prompt_version": EXTRACT_PROMPT_VERSION,
        "input_hash": canonical_hash({"text": text}),
        "output_hash": canonical_hash(data),
        "usage": {},
        "latency_ms": 0.0,
        "fallback_reason": reason,
    }


def extract_exception(session: Session, text: str, *,
                      provider: LLMProvider | None = None,
                      known_context: dict | None = None) -> dict:
    if not text or not text.strip():
        raise ValueError("异常描述不能为空")
    if provider is None:
        from sqlalchemy.orm import sessionmaker
        provider = provider_from_env(session_factory=sessionmaker(
            bind=session.get_bind(), expire_on_commit=False))
    if not getattr(provider, "available", False):
        return _fallback(text=text, known_context=known_context,
                         provider=provider,
                         reason="LLM 未配置或不可用，使用确定性回退",
                         status="unavailable_fallback")

    catalog = entity_catalog(session)
    started = time.monotonic()
    repair_error: str | None = None
    result = None
    slots = None
    # One schema-repair retry; provider/network errors fall back at once
    # (provider is single-transport; retry governance is separate).
    for attempt in range(2):
        messages = extraction_messages(
            text, catalog, known_context, repair_error=repair_error)
        try:
            # Schema repair is a new logical call; mark it so the
            # budget framework counts it separately (bare providers
            # without the flag keep the original signature).
            repair_kw = ({"repair": attempt > 0}
                         if getattr(provider, "supports_repair_flag",
                                    False) else {})
            result = provider.complete_structured(
                task="extract_exception", messages=messages,
                schema_name="ExtractedSlots", **repair_kw)
            slots = ExtractedSlots(**result.payload)
            break
        except ValidationError as exc:
            repair_error = str(exc)
            if attempt == 1:
                return _fallback(
                    text=text, known_context=known_context, provider=provider,
                    reason="LLM 输出未通过结构化 Schema 校验，已回退")
        except LLMError as exc:
            return _fallback(
                text=text, known_context=known_context, provider=provider,
                reason=f"LLM 调用失败（{exc.code}），已回退")

    checked = validate_slots(session, slots, known_context)
    status = ("needs_clarification" if checked["needs_clarification"]
              else "extracted")
    return {
        "status": status,
        "llm_used": True,
        "slots": checked["slots"],
        "invalid_entities": checked["invalid_entities"],
        "missing": checked["missing"],
        "needs_clarification": checked["needs_clarification"],
        "injection_signals": injection_signals(text),
        "provider": result.provider,
        "model": result.model,
        "prompt_version": EXTRACT_PROMPT_VERSION,
        "input_hash": canonical_hash({"text": text}),
        "output_hash": canonical_hash(checked["slots"]),
        "usage": result.usage,
        "latency_ms": result.latency_ms or (time.monotonic() - started) * 1000,
        "fallback_reason": None,
    }

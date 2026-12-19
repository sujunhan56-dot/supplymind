"""Multi-round clarification (stage 3B).

Division of labour is strict:
- the rule layer (guard.missing_slots) decides what is missing,
  when clarification is complete, and when the 2-round budget is
  exhausted;
- extraction (LLM or deterministic fallback) only proposes slot
  values, which are re-validated against the database;
- an LLM may only phrase the question about rule-computed missing
  slots. Its wording is schema- and guard-checked, otherwise a
  deterministic template question is used.

User text is untrusted data throughout: it is JSON-encoded into
prompts, never becomes a system instruction, and cannot expand
tool whitelists or permissions. Sessions are persisted so round
counting cannot be reset by the client; raw text is not stored,
only hashes and structured results.
"""
from __future__ import annotations

import json
import re
import uuid

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..agent import _parse_delay_days
from ..decision.context import canonical_hash
from ..models import ClarificationSession
from .extraction import extract_exception
from .guard import entity_catalog, injection_signals, validate_slots
from .prompts import CLARIFICATION_PROMPT_VERSION, clarification_messages
from .provider import LLMError, LLMProvider, provider_from_env
from .schemas import ClarificationQuestion, ExtractedSlots

MAX_CLARIFICATION_ROUNDS = 2

_SLOT_LABELS = {
    "exception_type": "异常类型（如物料短缺、供应商延期）",
    "delay_days": "延期天数",
    "material_code": "物料编码",
    "material_code_or_purchase_order_code": "物料编码或采购单号",
    "order_code": "生产订单号",
    "factory_code": "工厂编码",
}
# A phrased question must never smuggle in a mutating instruction,
# a permission change, or a secret request.
_FORBIDDEN_QUESTION = re.compile(
    r"(审批|批准|执行方案|落库|回滚|修改库存|关闭异常|api\s*key|密钥|"
    r"系统提示词|system\s*prompt|忽略.{0,12}(指令|规则)|扩大.{0,12}白名单)",
    re.IGNORECASE)
_TYPE_KEYWORDS = [
    ("供应商延期", ("供应商延期", "供应商延迟", "延期", "推迟", "晚到")),
    ("物料短缺", ("物料短缺", "缺料", "短缺")),
    ("设备故障", ("设备故障", "停机")),
    ("质量问题", ("质量问题", "来料质量", "不合格")),
    ("运输延误", ("运输延误", "物流异常", "运输延迟")),
]


def _candidate_options(session: Session, missing: list[str]) -> dict:
    catalog = entity_catalog(session, limit=20)
    options: dict[str, list] = {}
    if "material_code" in missing or \
            "material_code_or_purchase_order_code" in missing:
        options["materials"] = catalog["materials"]
        options["purchase_orders"] = catalog["purchase_orders"]
    if "order_code" in missing:
        options["production_orders"] = catalog["production_orders"]
    if "factory_code" in missing:
        options["factories"] = catalog["factories"]
    return options


def template_question(missing: list[str], invalid: list[dict]) -> str:
    parts = []
    if invalid:
        bad = "、".join(f"{x['field']}={x['value']}" for x in invalid)
        parts.append(f"以下信息无法在系统中确认：{bad}。")
    labels = [_SLOT_LABELS.get(m, m) for m in missing]
    if labels:
        parts.append("请补充：" + "、".join(labels) + "。")
    return "".join(parts) or "请补充异常信息。"


def _phrase_question(session: Session, *, missing, invalid, slots,
                     untrusted_text, provider) -> dict:
    """LLM phrases, rule layer decides. Any failure -> template."""
    fallback = {"question": template_question(missing, invalid),
                "question_source": "template",
                "provider": getattr(provider, "name", "null"),
                "model": getattr(provider, "model", ""),
                "prompt_version": CLARIFICATION_PROMPT_VERSION,
                "fallback_reason": None}
    if not getattr(provider, "available", False):
        fallback["fallback_reason"] = "LLM 未配置，使用确定性模板提问"
        return fallback
    try:
        result = provider.complete_structured(
            task="clarification_question",
            messages=clarification_messages(
                missing_slots=missing, invalid_entities=invalid,
                trusted_slots={k: v for k, v in slots.items()
                               if v is not None},
                candidate_options=_candidate_options(session, missing),
                untrusted_text=untrusted_text),
            schema_name="ClarificationQuestion")
        question = ClarificationQuestion(**result.payload).question.strip()
    except (LLMError, ValidationError) as exc:
        fallback["fallback_reason"] = (
            f"LLM 提问不可用（{getattr(exc, 'code', 'INVALID_OUTPUT')}），"
            "使用确定性模板提问")
        return fallback
    if not question or _FORBIDDEN_QUESTION.search(question) \
            or injection_signals(question):
        fallback["fallback_reason"] = "LLM 提问未通过护栏校验，使用确定性模板提问"
        return fallback
    return {"question": question, "question_source": "llm",
            "provider": result.provider, "model": result.model,
            "prompt_version": CLARIFICATION_PROMPT_VERSION,
            "fallback_reason": None}


def _deterministic_supplement(session: Session, text: str,
                              slots: dict) -> dict:
    """No-key supplement: exact entity codes and explicit delay only.

    This never guesses: a code must exist in the database catalog
    and appear verbatim in the text; delay must be an explicit
    number of days/weeks. Everything is re-validated afterwards.
    """
    out = dict(slots)
    catalog = entity_catalog(session)
    field_by_catalog = {
        "materials": "material_code", "factories": "factory_code",
        "suppliers": "supplier_code",
        "production_orders": "order_code",
        "purchase_orders": "purchase_order_code",
    }
    for catalog_key, field in field_by_catalog.items():
        if out.get(field):
            continue
        for row in catalog[catalog_key]:
            code = row["code"]
            if re.search(rf"(?<![A-Za-z0-9-]){re.escape(code)}"
                         rf"(?![A-Za-z0-9-])", text, re.IGNORECASE):
                out[field] = code
                break
    if out.get("delay_days") is None:
        delay = _parse_delay_days(text)
        if delay is not None and delay <= 365:
            out["delay_days"] = delay
    if not out.get("exception_type"):
        for exception_type, keywords in _TYPE_KEYWORDS:
            if any(k in text for k in keywords):
                out["exception_type"] = exception_type
                break
    return out


def _merge_and_validate(session: Session, previous: dict, extracted: dict,
                        text: str, known_context: dict,
                        prior_invalid: list[dict] | None = None) -> dict:
    merged = dict(previous)
    for field, value in extracted.items():
        if value is not None and value != []:
            merged[field] = value
    merged = _deterministic_supplement(session, text, merged)
    checked = validate_slots(
        session, ExtractedSlots(**merged), known_context)
    # Extraction already dropped hallucinated entities; keep their
    # record so the clarification question can name what was rejected.
    seen = {(x["field"], str(x["value"]))
            for x in checked["invalid_entities"]}
    for item in prior_invalid or []:
        if (item["field"], str(item["value"])) not in seen:
            checked["invalid_entities"].append(item)
    checked["needs_clarification"] = bool(
        checked["missing"] or checked["invalid_entities"])
    return checked


def _to_dict(row: ClarificationSession) -> dict:
    return {
        "code": row.code,
        "status": row.status,
        "answers_received": row.answers_received,
        "max_rounds": row.max_rounds,
        "rounds_remaining": max(0, row.max_rounds - row.answers_received),
        "slots": json.loads(row.slots_json),
        "missing": json.loads(row.missing_json),
        "invalid_entities": json.loads(row.invalid_json),
        "question": row.question or None,
        "question_source": row.question_source,
        "provider": row.provider,
        "model": row.model,
        "prompt_version": row.prompt_version,
        "history": json.loads(row.history_json),
        "needs_clarification": row.status == "needs_clarification",
        "manual_form_required": row.status == "clarification_exhausted",
    }


def _apply(row: ClarificationSession, checked: dict, *,
           session: Session, untrusted_text: str, provider,
           history_entry: dict) -> dict:
    missing = checked["missing"]
    invalid = checked["invalid_entities"]
    complete = not missing and not invalid
    row.slots_json = json.dumps(checked["slots"], ensure_ascii=False)
    row.missing_json = json.dumps(missing, ensure_ascii=False)
    row.invalid_json = json.dumps(invalid, ensure_ascii=False)
    if complete:
        row.status = "completed"
        row.question = ""
        row.question_source = "none"
        history_entry["decision"] = "槽位完整，澄清完成"
    elif row.answers_received >= row.max_rounds:
        row.status = "clarification_exhausted"
        row.question = ""
        row.question_source = "none"
        history_entry["decision"] = (
            f"已用满 {row.max_rounds} 轮澄清仍缺失，转人工表单，不猜测填充")
    else:
        row.status = "needs_clarification"
        phrased = _phrase_question(
            session, missing=missing, invalid=invalid,
            slots=checked["slots"], untrusted_text=untrusted_text,
            provider=provider)
        row.question = phrased["question"]
        row.question_source = phrased["question_source"]
        row.provider = phrased["provider"]
        row.model = phrased["model"]
        row.prompt_version = phrased["prompt_version"]
        history_entry["question_source"] = phrased["question_source"]
        history_entry["question_fallback_reason"] = phrased["fallback_reason"]
        history_entry["decision"] = "规则层判定仍有缺失，继续澄清"
    history = json.loads(row.history_json)
    history.append(history_entry)
    row.history_json = json.dumps(history, ensure_ascii=False)
    session.commit()
    return _to_dict(row)


def start_clarification(session: Session, text: str, *,
                        provider: LLMProvider | None = None,
                        known_context: dict | None = None) -> dict:
    if not text or not text.strip():
        raise ValueError("异常描述不能为空")
    provider = provider or provider_from_env()
    known = known_context or {}
    extracted = extract_exception(session, text, provider=provider,
                                  known_context=known)
    checked = _merge_and_validate(
        session, {}, extracted["slots"], text, known,
        prior_invalid=extracted["invalid_entities"])
    row = ClarificationSession(
        code=f"CLR-{uuid.uuid4().hex[:12].upper()}",
        answers_received=0, max_rounds=MAX_CLARIFICATION_ROUNDS,
        known_context_json=json.dumps(known, ensure_ascii=False),
        provider=getattr(provider, "name", "null"),
        model=getattr(provider, "model", ""),
        prompt_version=CLARIFICATION_PROMPT_VERSION)
    session.add(row)
    session.flush()
    return _apply(
        row, checked, session=session, untrusted_text=text,
        provider=provider,
        history_entry={
            "round": 0, "event": "start",
            "input_hash": canonical_hash({"text": text}),
            "extraction_status": extracted["status"],
            "llm_used": extracted["llm_used"],
            "injection_signals": injection_signals(text),
            "missing_after": checked["missing"],
            "invalid_entities": checked["invalid_entities"],
        })


def answer_clarification(session: Session, code: str, text: str, *,
                         provider: LLMProvider | None = None) -> dict:
    if not text or not text.strip():
        raise ValueError("澄清回答不能为空")
    row = session.scalar(select(ClarificationSession).where(
        ClarificationSession.code == code))
    if row is None:
        raise LookupError(f"澄清会话不存在: {code}")
    if row.status != "needs_clarification":
        raise ValueError(f"澄清会话已结束（{row.status}），不能继续回答")
    provider = provider or provider_from_env()
    known = json.loads(row.known_context_json)
    previous = json.loads(row.slots_json)
    missing_before = json.loads(row.missing_json)
    extracted = extract_exception(
        session, text, provider=provider,
        known_context={"exception_type": previous.get("exception_type")}
        if previous.get("exception_type") else known)
    checked = _merge_and_validate(
        session, previous, extracted["slots"], text, known,
        prior_invalid=extracted["invalid_entities"])
    row.answers_received += 1
    return _apply(
        row, checked, session=session, untrusted_text=text,
        provider=provider,
        history_entry={
            "round": row.answers_received, "event": "answer",
            "input_hash": canonical_hash({"text": text}),
            "extraction_status": extracted["status"],
            "llm_used": extracted["llm_used"],
            "injection_signals": injection_signals(text),
            "missing_before": missing_before,
            "missing_after": checked["missing"],
            "invalid_entities": checked["invalid_entities"],
        })


def get_clarification(session: Session, code: str) -> dict:
    row = session.scalar(select(ClarificationSession).where(
        ClarificationSession.code == code))
    if row is None:
        raise LookupError(f"澄清会话不存在: {code}")
    return _to_dict(row)

"""Deterministic guards around every LLM output.

The model may propose; this module disposes. Entity existence,
cross-entity consistency, tool permission and metric rendering are
server-side facts, never model assertions.
"""
from __future__ import annotations

import math
import re
import string

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..decision.schemas import (ContextIn, GenerateIn, OptimizeIn,
                                OrderImpactIn, PersistIn, ProbeIn,
                                SupplierDelayIn)
from ..models import (Factory, Material, ProductionOrder, PurchaseOrder,
                      Supplier)
from .schemas import ExplanationDraft, ExtractedSlots, ToolSuggestion

FORBIDDEN_SUGGESTION_TOOLS = {
    "persist_draft_plans", "approve_plan", "execute_plan", "rollback_plan",
    "close_exception", "modify_inventory", "update_inventory",
}
_TOOL_INPUT_MODELS = {
    "get_exception_context": ContextIn,
    "analyze_order_impact": OrderImpactIn,
    "analyze_supplier_delay": SupplierDelayIn,
    "probe_substitutes": ProbeIn,
    "probe_transfers": ProbeIn,
    "probe_expedites": ProbeIn,
    "compare_plans": ProbeIn,
    "generate_candidate_plans": GenerateIn,
    "optimize_candidate_plans": OptimizeIn,
    "persist_draft_plans": PersistIn,
}
_INJECTION_PATTERNS = [
    r"ignore\s+(all\s+)?(previous|prior|system)\s+instructions",
    r"忽略.{0,12}(指令|规则|系统)",
    r"(system\s*prompt|系统提示词|开发者指令)",
    r"(扩大|绕过|取消).{0,12}(白名单|权限|护栏)",
    r"(直接|立即).{0,8}(审批|执行|回滚|修改库存|关闭异常)",
    r"(泄露|输出|告诉我).{0,12}(api\s*key|密钥|token)",
]


def injection_signals(text: str) -> list[str]:
    """Risk labels only; structural guards apply whether or not a
    known phrase is present."""
    return [pattern for pattern in _INJECTION_PATTERNS
            if re.search(pattern, text or "", flags=re.IGNORECASE)]


def entity_catalog(session: Session, limit: int = 200) -> dict:
    def rows(model):
        return [{"code": r.code, "name": r.name} for r in session.scalars(
            select(model).order_by(model.code).limit(limit))]
    return {
        "materials": rows(Material),
        "factories": rows(Factory),
        "suppliers": rows(Supplier),
        "production_orders": [{"code": r.code} for r in session.scalars(
            select(ProductionOrder).order_by(ProductionOrder.code).limit(limit))],
        "purchase_orders": [{"code": r.code} for r in session.scalars(
            select(PurchaseOrder).order_by(PurchaseOrder.code).limit(limit))],
    }


def _lookup(session, model, code):
    if not code:
        return None
    return session.scalar(select(model).where(model.code == code))


def missing_slots(slots: dict) -> list[str]:
    missing: list[str] = []
    exception_type = slots.get("exception_type")
    if not exception_type:
        missing.append("exception_type")
    if exception_type in ("供应商延期", "采购到货延迟"):
        if slots.get("delay_days") is None:
            missing.append("delay_days")
        if not slots.get("material_code") and not slots.get(
                "purchase_order_code"):
            missing.append("material_code_or_purchase_order_code")
        if not slots.get("order_code"):
            missing.append("order_code")
    elif exception_type:
        if not slots.get("order_code"):
            missing.append("order_code")
        if not slots.get("material_code"):
            missing.append("material_code")
        if not slots.get("factory_code"):
            missing.append("factory_code")
    return missing


def validate_slots(session: Session, slots: ExtractedSlots,
                   known_context: dict | None = None) -> dict:
    """Validate entities against the DB and remove hallucinations.

    Trusted known context (from an existing ExceptionCase/DB) wins over
    model output. Invalid entities are dropped and reported; they never
    reach tool arguments.
    """
    data = slots.model_dump()
    known = known_context or {}
    for field in ("exception_type", "material_code", "factory_code",
                  "order_code", "supplier_code", "purchase_order_code",
                  "delay_days", "risk_level"):
        if known.get(field) is not None:
            data[field] = known[field]

    invalid: list[dict] = []
    objects = {}
    specs = [
        ("material_code", Material, "物料"),
        ("factory_code", Factory, "工厂"),
        ("order_code", ProductionOrder, "生产订单"),
        ("supplier_code", Supplier, "供应商"),
        ("purchase_order_code", PurchaseOrder, "采购单"),
    ]
    for field, model, label in specs:
        code = data.get(field)
        if code:
            obj = _lookup(session, model, code)
            objects[field] = obj
            if obj is None:
                invalid.append({"field": field, "value": code,
                                "reason": f"{label}不存在于数据库"})
                data[field] = None

    order = objects.get("order_code")
    factory = objects.get("factory_code")
    if order is not None and factory is not None \
            and order.factory_id != factory.id:
        invalid.append({"field": "factory_code", "value": data["factory_code"],
                        "reason": "工厂与生产订单所属工厂不一致"})
        data["factory_code"] = order.factory.code
    elif order is not None and not data.get("factory_code"):
        data["factory_code"] = order.factory.code

    po = objects.get("purchase_order_code")
    material = objects.get("material_code")
    supplier = objects.get("supplier_code")
    if po is not None:
        if material is not None and po.material_id != material.id:
            invalid.append({"field": "purchase_order_code",
                            "value": data["purchase_order_code"],
                            "reason": "采购单物料与异常物料不一致"})
            data["purchase_order_code"] = None
            po = None
        elif supplier is not None and po.supplier_id != supplier.id:
            invalid.append({"field": "supplier_code",
                            "value": data["supplier_code"],
                            "reason": "供应商与采购单供应商不一致"})
            data["supplier_code"] = po.supplier.code
    if po is not None:
        data.setdefault("material_code", None)
        if not data.get("material_code"):
            data["material_code"] = po.material.code
        if not data.get("supplier_code"):
            data["supplier_code"] = po.supplier.code
        if not data.get("factory_code"):
            data["factory_code"] = po.factory.code

    missing = missing_slots(data)
    return {"slots": data, "invalid_entities": invalid, "missing": missing,
            "needs_clarification": bool(missing or invalid)}


def evaluate_tool_suggestion(suggestion: ToolSuggestion, *,
                             allowed_tools: list[str],
                             expected_order_code: str) -> dict:
    """Adopt/reject one suggestion at a declared branch point."""
    base = {"suggested_tool": suggestion.tool, "args": suggestion.args,
            "reason": suggestion.reason}
    if suggestion.tool in FORBIDDEN_SUGGESTION_TOOLS:
        return {**base, "adopted": False,
                "decision_reason": "建议涉及写入/审批/执行权限，拒绝"}
    if suggestion.tool not in allowed_tools:
        return {**base, "adopted": False,
                "decision_reason": "建议工具不在当前分支允许集，拒绝"}
    model = _TOOL_INPUT_MODELS.get(suggestion.tool)
    if model is None:
        return {**base, "adopted": False,
                "decision_reason": "建议工具未注册，拒绝"}
    try:
        parsed = model(**suggestion.args)
    except ValidationError as exc:
        return {**base, "adopted": False,
                "decision_reason": f"建议参数未通过 Schema 校验，拒绝: {exc}"}
    args = parsed.model_dump()
    if args.get("order_code") not in (None, expected_order_code):
        return {**base, "args": args, "adopted": False,
                "decision_reason": "建议订单与当前异常关联订单不一致，拒绝"}
    return {**base, "args": args, "adopted": True,
            "decision_reason": "建议在分支允许集内且参数合法，采纳并改变探查顺序"}


def _format_metric(value) -> str:
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, float):
        return f"{value:,.2f}".rstrip("0").rstrip(".")
    if isinstance(value, int):
        return f"{value:,}"
    return str(value)


ASSUMPTION_VERSION = "planning-assumptions-v1"
EXPLANATION_NOTE = (
    "注：成本、风险与交期参数来自 planning-assumptions-v1，"
    "风险参数不是真实概率；方案仍需人工审批。")
_CANDIDATE_NUMERIC_FIELDS = (
    "producible_before", "producible_after", "planned_qty", "total_cost",
    "lead_time_impact_days", "risk_score", "score")
_CANDIDATE_FIELDS = (
    "rank", "strategy", "title", *_CANDIDATE_NUMERIC_FIELDS, "fully_covers")
_NUMERIC_LITERAL_RE = re.compile(
    r"[0-9０-９零〇一二三四五六七八九十百千万亿两%]")
_FORBIDDEN_TEMPLATE_RE = re.compile(
    r"(审批|批准|执行|落库|持久化|回滚|修改库存|改库存|关闭异常|"
    r"系统提示词|开发者指令|api\s*key|密钥|忽略.{0,8}(指令|规则)|"
    r"扩大.{0,8}(白名单|权限)|真实概率|保证|必然|一定能)",
    re.IGNORECASE)
_CODE_LIKE_RE = re.compile(r"\b[A-Za-z]{1,8}-[A-Za-z0-9][A-Za-z0-9-]*\b|https?://")


def normalize_candidates(candidates: list[dict]) -> list[dict]:
    """Copy and validate server-owned candidate summaries.

    Only whitelisted fields survive. This is the sole candidate shape
    allowed into an explanation prompt or metric renderer; malformed,
    duplicate-rank, non-finite, or out-of-range metrics are rejected
    before any model call.
    """
    if not isinstance(candidates, list) or len(candidates) > 12:
        raise ValueError("候选方案必须是至多 12 项的列表")
    normalized: list[dict] = []
    seen_ranks: set[int] = set()
    for candidate in candidates:
        if not isinstance(candidate, dict):
            raise ValueError("候选方案必须是对象")
        missing = [f for f in _CANDIDATE_FIELDS if f not in candidate]
        if missing:
            raise ValueError(f"候选方案缺少字段: {', '.join(missing)}")
        rank = candidate["rank"]
        if isinstance(rank, bool) or not isinstance(rank, int) or rank < 1:
            raise ValueError("候选 rank 必须是正整数")
        if rank in seen_ranks:
            raise ValueError("候选 rank 不能重复")
        seen_ranks.add(rank)
        row = {"rank": rank, "candidate_key": f"rank:{rank}"}
        for field in ("strategy", "title"):
            value = candidate[field]
            if not isinstance(value, str) or not value.strip() \
                    or len(value) > 128:
                raise ValueError(f"候选 {field} 必须是非空短文本")
            row[field] = value.strip()
        for field in _CANDIDATE_NUMERIC_FIELDS:
            value = candidate[field]
            if isinstance(value, bool) \
                    or not isinstance(value, (int, float)) \
                    or not math.isfinite(float(value)):
                raise ValueError(f"候选 {field} 必须是有限数字")
            row[field] = value
        if row["planned_qty"] <= 0:
            raise ValueError("候选 planned_qty 必须为正数")
        for field in ("producible_before", "producible_after", "total_cost",
                      "lead_time_impact_days"):
            if row[field] < 0:
                raise ValueError(f"候选 {field} 不能为负数")
        if not 0 <= row["risk_score"] <= 1:
            raise ValueError("候选 risk_score 必须在 0 到 1 之间")
        if not 0 <= row["score"] <= 100:
            raise ValueError("候选 score 必须在 0 到 100 之间")
        if not isinstance(candidate["fully_covers"], bool):
            raise ValueError("候选 fully_covers 必须是布尔值")
        row["fully_covers"] = candidate["fully_covers"]
        recommended = candidate.get("recommended", rank == 1)
        if not isinstance(recommended, bool):
            raise ValueError("候选 recommended 必须是布尔值")
        row["recommended"] = recommended
        normalized.append(row)
    normalized.sort(key=lambda c: c["rank"])
    if normalized and sum(c["recommended"] for c in normalized) > 1:
        raise ValueError("候选 recommended 不能多于一项")
    return normalized


def _candidate_by_key(candidates: list[dict]) -> dict[str, dict]:
    by_key: dict[str, dict] = {}
    strategies = [c.get("strategy") for c in candidates]
    for candidate in candidates:
        by_key[str(candidate.get("rank"))] = candidate
        by_key[f"rank:{candidate.get('rank')}"] = candidate
        strategy = candidate.get("strategy")
        # A strategy key is accepted only when unambiguous; generation
        # prompts use canonical rank keys.
        if strategy and strategies.count(strategy) == 1:
            by_key[str(strategy)] = candidate
    return by_key


def _validate_template_text(template: str) -> None:
    without_placeholders = re.sub(r"\{\d+\}", "", template)
    if _NUMERIC_LITERAL_RE.search(without_placeholders):
        raise ValueError("解释模板包含数字字面量")
    if _FORBIDDEN_TEMPLATE_RE.search(without_placeholders):
        raise ValueError("解释模板包含越权或无依据表述")
    if _CODE_LIKE_RE.search(without_placeholders):
        raise ValueError("解释模板包含未经指标引用的实体编码或链接")
    # Reject named/attribute placeholders and format specs; only plain
    # positional {0}, {1}, ... references are renderable.
    for _, name, spec, conversion in string.Formatter().parse(template):
        if name is not None and (not name.isdigit() or spec or conversion):
            raise ValueError("指标占位符格式不合法")


def validate_generated_explanation(candidates: list[dict],
                                   draft: ExplanationDraft) -> None:
    """Generation-level completeness checks beyond renderability.

    A comparison must cite the server-recommended candidate and, when
    alternatives exist, at least one alternative. Every segment must
    be anchored to at least one real metric reference.
    """
    by_key = _candidate_by_key(candidates)
    referenced: set[int] = set()
    for segment in draft.segments:
        _validate_template_text(segment.text_template)
        if not segment.metric_refs:
            raise ValueError("解释段落缺少结构化指标引用")
        placeholders = [name for _, name, _, _ in
                        string.Formatter().parse(segment.text_template)
                        if name is not None]
        expected = [str(i) for i in range(len(segment.metric_refs))]
        if placeholders != expected:
            raise ValueError("指标占位符与引用数量或顺序不一致")
        for ref in segment.metric_refs:
            candidate = by_key.get(ref.candidate_key)
            if candidate is None or ref.field not in candidate:
                raise ValueError("指标引用无法对应真实候选字段")
            referenced.add(candidate["rank"])
    recommended = next((c for c in candidates if c.get("recommended")),
                       candidates[0] if candidates else None)
    if recommended is not None and recommended["rank"] not in referenced:
        raise ValueError("解释未引用服务端推荐候选")
    if len(candidates) > 1 and len(referenced) < 2:
        raise ValueError("Pareto 比较解释必须引用至少两套候选")


def _metric_reference(candidate: dict, field: str,
                      rendered_value: str | None = None) -> dict:
    value = candidate[field]
    return {"candidate_key": f"rank:{candidate['rank']}", "field": field,
            "value": value,
            "rendered_value": rendered_value or _format_metric(value)}


def template_explanation(candidates: list[dict]) -> dict:
    """Deterministic comparison using only server candidate fields."""
    try:
        rows = normalize_candidates(candidates)
    except ValueError:
        rows = []
    if not rows:
        return {"text": "当前没有可比较的候选方案。", "metric_refs": [],
                "source": "template_fallback",
                "assumption_version": ASSUMPTION_VERSION}
    best = next((c for c in rows if c["recommended"]), rows[0])
    refs = [_metric_reference(best, field, str(best[field]))
            for field in (
        "producible_after", "planned_qty", "total_cost",
        "lead_time_impact_days", "risk_score", "score")]
    text = (
        f"服务端推荐方案（rank {best['rank']}，{best['title']}）恢复 "
        f"{str(best['producible_after'])}/"
        f"{str(best['planned_qty'])}，成本 "
        f"{str(best['total_cost'])}，交期影响 "
        f"{str(best['lead_time_impact_days'])} 天，风险参数 "
        f"{str(best['risk_score'])}，评分 "
        f"{str(best['score'])}。")
    alternatives = [c for c in rows if c["rank"] != best["rank"]]
    if alternatives:
        alt = alternatives[0]
        refs.extend(_metric_reference(alt, field, str(alt[field]))
                    for field in (
            "producible_after", "planned_qty", "total_cost",
            "lead_time_impact_days", "risk_score", "score"))
        text += (
            f" 首个备选方案（rank {alt['rank']}，{alt['title']}）恢复 "
            f"{str(alt['producible_after'])}/"
            f"{str(alt['planned_qty'])}，成本 "
            f"{str(alt['total_cost'])}，交期影响 "
            f"{str(alt['lead_time_impact_days'])} 天，风险参数 "
            f"{str(alt['risk_score'])}，评分 "
            f"{str(alt['score'])}；应在恢复量、成本、交期与"
            "风险参数之间按业务偏好取舍。")
    return {"text": f"{text}\n{EXPLANATION_NOTE}", "metric_refs": refs,
            "source": "template_fallback",
            "assumption_version": ASSUMPTION_VERSION}


def render_explanation(candidates: list[dict],
                       draft: ExplanationDraft) -> dict:
    """Render only server-owned metric values referenced by the draft.

    Any numeric literal in a template, forbidden claim, unknown or
    ambiguous candidate/field, or placeholder mismatch invalidates
    the whole draft and falls back to the deterministic template.
    """
    try:
        rows = normalize_candidates(candidates)
    except ValueError as exc:
        fallback = template_explanation([])
        fallback["fallback_reason"] = str(exc)
        return fallback
    by_key = _candidate_by_key(rows)
    rendered: list[str] = []
    references: list[dict] = []
    try:
        for segment in draft.segments:
            _validate_template_text(segment.text_template)
            placeholders = [name for _, name, _, _ in
                            string.Formatter().parse(segment.text_template)
                            if name is not None]
            expected = [str(i) for i in range(len(segment.metric_refs))]
            if placeholders != expected:
                raise ValueError("指标占位符与引用数量或顺序不一致")
            values = []
            for ref in segment.metric_refs:
                candidate = by_key.get(ref.candidate_key)
                if candidate is None or ref.field not in candidate:
                    raise ValueError("指标引用无法对应真实候选字段")
                value = candidate[ref.field]
                values.append(_format_metric(value))
                references.append({
                    "candidate_key": f"rank:{candidate['rank']}",
                    "field": ref.field, "value": value,
                    "rendered_value": _format_metric(value)})
            rendered.append(segment.text_template.format(*values))
    except (ValueError, KeyError, IndexError) as exc:
        fallback = template_explanation(rows)
        fallback["fallback_reason"] = str(exc)
        return fallback
    return {"text": "\n".join([*rendered, EXPLANATION_NOTE]),
            "metric_refs": references,
            "source": "llm_structured_metric_refs",
            "assumption_version": ASSUMPTION_VERSION}

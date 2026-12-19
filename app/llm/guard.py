"""Deterministic guards around every LLM output.

The model may propose; this module disposes. Entity existence,
cross-entity consistency, tool permission and metric rendering are
server-side facts, never model assertions.
"""
from __future__ import annotations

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
    return str(value)


def template_explanation(candidates: list[dict]) -> dict:
    if not candidates:
        return {"text": "当前没有可比较的候选方案。", "metric_refs": [],
                "source": "template_fallback",
                "assumption_version": "planning-assumptions-v1"}
    best = candidates[0]
    return {
        "text": (f"推荐方案恢复 {best['producible_after']}/{best['planned_qty']}，"
                 f"成本 {best['total_cost']}，交期影响 "
                 f"{best['lead_time_impact_days']} 天，风险参数 "
                 f"{best['risk_score']}（planning-assumptions-v1）。"),
        "metric_refs": [], "source": "template_fallback",
        "assumption_version": "planning-assumptions-v1",
    }


def render_explanation(candidates: list[dict],
                       draft: ExplanationDraft) -> dict:
    """Render only server-owned metric values referenced by the draft.

    Any numeric literal in a template, unknown candidate/field, or
    placeholder mismatch invalidates the whole draft and falls back.
    """
    by_key: dict[str, dict] = {}
    for candidate in candidates:
        by_key[str(candidate.get("rank"))] = candidate
        by_key[f"rank:{candidate.get('rank')}"] = candidate
        if candidate.get("strategy"):
            by_key[str(candidate["strategy"])] = candidate
    rendered: list[str] = []
    references: list[dict] = []
    try:
        for segment in draft.segments:
            template_without_placeholders = re.sub(
                r"\{\d+\}", "", segment.text_template)
            if re.search(r"\d", template_without_placeholders):
                raise ValueError("解释模板包含数字字面量")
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
                references.append({"candidate_key": ref.candidate_key,
                                   "field": ref.field, "value": value})
            rendered.append(segment.text_template.format(*values))
    except (ValueError, KeyError, IndexError) as exc:
        fallback = template_explanation(candidates)
        fallback["fallback_reason"] = str(exc)
        return fallback
    return {"text": "\n".join(rendered), "metric_refs": references,
            "source": "llm_structured_metric_refs",
            "assumption_version": "planning-assumptions-v1"}

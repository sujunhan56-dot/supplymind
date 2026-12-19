"""Dynamic orchestration state machine (stage 1, no LLM).

The next step is decided from structured tool results: absorbed
impact terminates early, substitute cover skips deeper probes,
unavailable resources switch paths, all-unavailable concludes
infeasible. AgentRun state is isolated from ExceptionCase: this
module never changes the exception lifecycle.
"""
from __future__ import annotations

import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import exception_cases as exc_svc
from ..models import AgentRun
from .context import build_context
from .playbooks import PLAYBOOKS, PLAYBOOK_VERSION, STRATEGY_PARAMS
from .tools import ToolError, ToolRuntime
from .trace import create_run, finish_run, make_recorder, run_to_dict

EPS = 1e-9


def run_decision(session: Session, exception_code: str, *, actor: str,
                 persist_drafts: bool = False,
                 structured_params: dict | None = None,
                 idempotency_key: str | None = None) -> dict:
    if idempotency_key:
        existing = session.scalar(select(AgentRun).where(
            AgentRun.idempotency_key == idempotency_key))
        if existing is not None:
            return run_to_dict(session, existing)
    case = exc_svc.get_case(session, exception_code)
    playbook = PLAYBOOKS.get(case.type)
    context = build_context(session, case, structured_params)
    run = create_run(
        session, case=case,
        playbook=playbook["name"] if playbook else "unknown",
        version=PLAYBOOK_VERSION, actor=actor, context=context,
        strategy_params=STRATEGY_PARAMS, idempotency_key=idempotency_key)
    runtime = ToolRuntime(
        session, playbook["tools"] if playbook else ["get_exception_context"],
        make_recorder(session, run))
    runtime.persist_meta = {"created_by": f"agent:{run.code}",
                            "exception_case_id": case.id,
                            "agent_run_id": run.id}
    t0 = time.monotonic()
    try:
        status, conclusion = _execute(session, case, context, playbook, runtime,
                                      persist_drafts)
    except ToolError as err:
        status = ("NEEDS_CLARIFICATION" if err.code == "NEEDS_CLARIFICATION"
                  else "FAILED")
        conclusion = {"summary": err.detail, "error_code": err.code}
        finish_run(session, run, status, conclusion,
                   (time.monotonic() - t0) * 1000, err.code, err.detail)
        return run_to_dict(session, run)
    recommended_id = None
    plans = getattr(runtime, "persisted_plans", [])
    if plans:
        rec = next((c for c in runtime.candidates if c.get("recommended")), None)
        if rec:
            recommended_id = plans[rec["rank"] - 1].id
    finish_run(session, run, status, conclusion,
               (time.monotonic() - t0) * 1000,
               recommended_plan_id=recommended_id)
    return run_to_dict(session, run)


def _execute(session, case, context, playbook, rt: ToolRuntime,
             persist_drafts: bool):
    rt.call("get_exception_context", {"exception_code": case.code},
            f"异常类型={case.type}，来源={case.source}，进入对应 Playbook")
    if playbook is None:
        return "NEEDS_CLARIFICATION", {
            "summary": f"未知异常类型 {case.type}，请确认类型后重试",
            "supported_types": sorted(PLAYBOOKS)}
    if not playbook["supported"]:
        return "UNSUPPORTED", {
            "summary": f"{case.type} 阶段一暂不支持真分析，缺少域数据："
                       + "、".join(playbook["missing"]),
            "missing_data": playbook["missing"]}
    order_code = context["order_code"]
    if not order_code:
        return "NEEDS_CLARIFICATION", {
            "summary": "异常未关联生产订单，无法量化生产影响，请关联订单",
            "unknowns": ["order_code"]}

    params = context["structured_params"]
    if playbook["name"] == "supplier_delay":
        delay_days = params.get("delay_days")
        if delay_days is None:
            return "NEEDS_CLARIFICATION", {
                "summary": "供应商延期缺少结构化延期天数 delay_days，不猜测",
                "unknowns": ["delay_days"]}
        delay = rt.call("analyze_supplier_delay", {
            "material_code": context["material_code"],
            "delay_days": int(delay_days),
            "purchase_order_code": params.get("purchase_order_code"),
            "supplier_code": params.get("supplier_code")},
            "先量化延期对关联订单可产量的影响")
        affected = next((a for a in delay["affected_orders"]
                         if a["order_code"] == order_code), None)
        if affected and affected["producible_after"] >= affected["planned_qty"] - EPS:
            return "COMPLETED_NO_ACTION", {
                "summary": "延期影响可被现有库存与在途吸收，可产量仍为"
                           f" {affected['producible_after']}/{affected['planned_qty']}，"
                           "无需处置方案",
                "producible_after": affected["producible_after"],
                "planned_qty": affected["planned_qty"]}

    impact = rt.call("analyze_order_impact", {"order_code": order_code},
                     "量化叶子物料缺口与可生产数量")
    if not impact["leaf_shortages"]:
        return "COMPLETED_NO_ACTION", {
            "summary": "关联订单无叶子物料缺口，无需处置方案",
            "producible_qty": impact["producible_qty"],
            "planned_qty": impact["planned_qty"]}

    shortages = {r["material_code"]: r["net_shortage"]
                 for r in impact["leaf_shortages"]}
    sub = rt.call("probe_substitutes", {"order_code": order_code},
                  "先探查已验证替代料覆盖能力")
    sub_cover = sub["cover_by_material"]
    fully_by_sub = all(sub_cover.get(code, 0.0) >= need - EPS
                       for code, need in shortages.items())
    if fully_by_sub:
        reason = "替代料可完全覆盖全部叶子缺口，跳过调拨/加急深度探查"
    else:
        if sub["available"]:
            reason = "替代料只能部分覆盖，继续探查调拨与加急"
        else:
            reason = "替代料不可用，转向调拨与加急路径"
        rt.call("probe_transfers", {"order_code": order_code}, reason)
        rt.call("probe_expedites", {"order_code": order_code},
                "探查逾期采购单加急能力")

    ctx = rt.probe_context
    gen = rt.call("generate_candidate_plans",
                  {"order_code": order_code,
                   "probe_fingerprint": ctx.fingerprint()},
                  "用探查确认的资源生成候选（固定策略集，不含未探查/不可用资源）")
    candidates = gen["candidates"]
    rt.call("compare_plans", {"order_code": order_code},
            "按现有固定权重比较候选并给出推荐依据")
    best = candidates[0] if candidates else None
    plan_codes = []
    if persist_drafts and candidates:
        persisted = rt.call("persist_draft_plans",
                            {"order_code": order_code,
                             "candidate_count": len(candidates)},
                            "经现有服务层落 DRAFT，等待人工审批")
        plan_codes = persisted["plan_codes"]

    if best and best["fully_covers"]:
        return "COMPLETED", {
            "summary": f"推荐{best['title']}，恢复 "
                       f"{best['producible_after']}/{best['planned_qty']}，"
                       f"成本 {best['total_cost']}，评分 {best['score']}",
            "recommended_strategy": best["strategy"],
            "candidates": candidates, "plan_codes": plan_codes,
            "unavailable_strategies": ctx.unavailable,
            "capability": "动态编排+固定策略候选，无自主策略搜索/多目标优化"}
    return "COMPLETED_INFEASIBLE", {
        "summary": "当前约束下无法完全恢复生产能力"
                   + (f"，最高可产 {best['producible_after']}/{best['planned_qty']}"
                      if best else "，无可行候选"),
        "recommended_strategy": best["strategy"] if best else None,
        "remaining_leaf_shortages": (best["remaining_leaf_shortages"]
                                     if best else shortages),
        "candidates": candidates, "plan_codes": plan_codes,
        "unavailable_strategies": ctx.unavailable,
        "capability": "动态编排+固定策略候选，无自主策略搜索/多目标优化"}

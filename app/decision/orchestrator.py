"""Dynamic orchestration state machine (stage 1, no LLM).

The next step is decided from structured tool results: absorbed
impact terminates early, substitute cover skips deeper probes,
unavailable resources switch paths, all-unavailable concludes
infeasible. AgentRun state is isolated from ExceptionCase: this
module never changes the exception lifecycle.
"""
from __future__ import annotations

import time
from types import SimpleNamespace

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import exception_cases as exc_svc
from ..llm.explanation import explain_pareto_candidates
from ..llm.guard import evaluate_tool_suggestion
from ..llm.prompts import (EXPLANATION_PROMPT_VERSION,
                           SUGGESTION_PROMPT_VERSION, suggestion_messages)
from ..llm.provider import LLMError, provider_from_env
from ..llm.schemas import ToolSuggestion
from ..models import AgentRun
from .context import build_context, canonical_hash
from .playbooks import PLAYBOOKS, PLAYBOOK_VERSION, STRATEGY_PARAMS
from .tools import ToolError, ToolRuntime
from .trace import create_run, finish_run, make_recorder, run_to_dict

EPS = 1e-9


def run_decision(session: Session, exception_code: str, *, actor: str,
                 persist_drafts: bool = False,
                 structured_params: dict | None = None,
                 idempotency_key: str | None = None,
                 optimization_mode: str = "legacy",
                 preference: str = "balanced",
                 budget_cap: float | None = None,
                 lead_cap: float | None = None,
                 risk_cap: float | None = None,
                 llm_provider=None,
                 use_llm_suggestions: bool | None = None,
                 use_llm_explanation: bool = False) -> dict:
    if optimization_mode not in ("legacy", "pareto"):
        raise ValueError(f"未知 optimization_mode: {optimization_mode}")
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
        strategy_params={**STRATEGY_PARAMS,
                         "optimization_mode": optimization_mode,
                         "preference": preference,
                         "budget_cap": budget_cap, "lead_cap": lead_cap,
                         "risk_cap": risk_cap,
                         "llm": ({"provider": llm_provider.name,
                                  "model": llm_provider.model,
                                  "suggestion_prompt_version":
                                      SUGGESTION_PROMPT_VERSION,
                                  "explanation_prompt_version":
                                      EXPLANATION_PROMPT_VERSION,
                                  "use_llm_suggestions":
                                      use_llm_suggestions,
                                  "use_llm_explanation":
                                      use_llm_explanation}
                                 if llm_provider is not None
                                 else ({"provider": "null", "model": "",
                                        "explanation_prompt_version":
                                            EXPLANATION_PROMPT_VERSION,
                                        "use_llm_explanation": True}
                                       if use_llm_explanation else None))},
        idempotency_key=idempotency_key)
    runtime = ToolRuntime(
        session, playbook["tools"] if playbook else ["get_exception_context"],
        make_recorder(session, run))
    runtime.persist_meta = {"created_by": f"agent:{run.code}",
                            "exception_case_id": case.id,
                            "agent_run_id": run.id}
    t0 = time.monotonic()
    try:
        status, conclusion = _execute(
            session, case, context, playbook, runtime, persist_drafts,
            optimization_mode=optimization_mode, preference=preference,
            budget_cap=budget_cap, lead_cap=lead_cap, risk_cap=risk_cap,
            llm_provider=llm_provider,
            use_llm_suggestions=use_llm_suggestions,
            use_llm_explanation=use_llm_explanation)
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


def _llm_probe_suggestion(case, context, rt: ToolRuntime, provider,
                          order_code: str, shortages: dict):
    """Ask for a probe-order suggestion and record adopt/reject.

    Returns (first_probe_tool, suggestion_record). The suggestion can
    only reorder read-only probes at this declared branch; it cannot
    add tools, skip impact analysis, persist, approve, or execute.
    """
    allowed = ["probe_substitutes", "probe_transfers", "probe_expedites"]
    payload = {"branch_point": "resource_probe_order",
               "allowed_tools": allowed, "order_code": order_code,
               "shortages": shortages,
               "description_hash": canonical_hash(
                   {"description": case.description or ""})}
    input_hash = canonical_hash({"tool": "llm_tool_suggestion",
                                 "version": "1", "input": payload})
    spec = SimpleNamespace(name="llm_tool_suggestion", version="1",
                           permission="read")
    started = time.monotonic()
    record = {"branch_point": "resource_probe_order",
              "provider": provider.name, "model": provider.model,
              "prompt_version": SUGGESTION_PROMPT_VERSION}
    try:
        result = provider.complete_structured(
            task="tool_suggestion",
            messages=suggestion_messages(
                branch_point="resource_probe_order", allowed_tools=allowed,
                trusted_state={"order_code": order_code,
                               "shortages": shortages,
                               "exception_type": case.type},
                untrusted_description=case.description or ""),
            schema_name="ToolSuggestion")
        suggestion = ToolSuggestion(**result.payload)
        decision = evaluate_tool_suggestion(
            suggestion, allowed_tools=allowed,
            expected_order_code=order_code)
        record.update(decision)
        record["usage"] = result.usage
    except (LLMError, ValidationError) as exc:
        code = getattr(exc, "code", "INVALID_OUTPUT")
        record.update({"suggested_tool": None, "args": {}, "reason": "",
                       "adopted": False,
                       "decision_reason": f"LLM 建议不可用（{code}），走确定性默认路径",
                       "error_code": code})
    duration = (time.monotonic() - started) * 1000
    rt.record(spec, payload, input_hash, record,
              "success" if record["adopted"] else "rejected",
              record["decision_reason"], duration,
              record.get("error_code", ""))
    first = record["suggested_tool"] if record["adopted"] \
        else "probe_substitutes"
    return first, record


def _pareto_explanation(case, rt: ToolRuntime, provider, candidates,
                        optimizer_mode: str, session=None):
    """Generate/record a read-only explanation, or explain why not.

    Only genuine Pareto candidates are labelled as such. Optimiser
    fallback candidates are never rebranded for explanation.
    """
    payload = {"candidate_keys": [f"rank:{c.get('rank')}"
                                  for c in candidates],
               "candidate_count": len(candidates),
               "optimizer_mode": optimizer_mode,
               "description_hash": canonical_hash(
                   {"description": case.description or ""})}
    input_hash = canonical_hash({"tool": "llm_pareto_explanation",
                                 "version": "1", "input": payload})
    spec = SimpleNamespace(name="llm_pareto_explanation", version="1",
                           permission="read")
    started = time.monotonic()
    if optimizer_mode != "pareto" or not candidates:
        reason = ("优化器未生成 Pareto 候选，不将回退候选冒充 Pareto 解释"
                  if candidates else "没有 Pareto 候选可解释")
        output = {"status": "unavailable", "llm_used": False,
                  "source": None, "fallback_reason": reason,
                  "optimizer_mode": optimizer_mode}
        rt.record(spec, payload, input_hash, output, "rejected", reason,
                  (time.monotonic() - started) * 1000, "")
        return None, reason
    if provider is None and session is not None:
        from sqlalchemy.orm import sessionmaker
        provider = provider_from_env(session_factory=sessionmaker(
            bind=session.get_bind(), expire_on_commit=False))
    explanation = explain_pareto_candidates(
        candidates, provider=provider or provider_from_env(),
        untrusted_context=case.description or "")
    status = "success" if explanation["llm_used"] else "fallback"
    reason = (explanation["fallback_reason"]
              or "LLM 模板与结构化指标引用校验通过，数字由服务端渲染")
    rt.record(spec, payload, input_hash, explanation, status, reason,
              (time.monotonic() - started) * 1000, "")
    return explanation, explanation["fallback_reason"]


def _execute(session, case, context, playbook, rt: ToolRuntime,
             persist_drafts: bool, optimization_mode: str = "legacy",
             preference: str = "balanced", budget_cap=None, lead_cap=None,
             risk_cap=None, llm_provider=None,
             use_llm_suggestions: bool | None = None,
             use_llm_explanation: bool = False):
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
    llm_suggestions = []
    first_probe = "probe_substitutes"
    # Backward compatibility: direct 3A callers passing a provider
    # implicitly request suggestions. The HTTP layer passes an
    # explicit False when only explanation was requested.
    if use_llm_suggestions is not False and llm_provider is not None \
            and getattr(llm_provider, "available", False):
        first_probe, suggestion_record = _llm_probe_suggestion(
            case, context, rt, llm_provider, order_code, shortages)
        llm_suggestions.append(suggestion_record)

    probe_reasons = {
        "probe_substitutes": "探查已验证替代料覆盖能力",
        "probe_transfers": "探查跨工厂调拨盈余",
        "probe_expedites": "探查逾期采购单加急能力",
    }
    probe_results = {}

    def run_probe(tool: str, reason: str | None = None):
        probe_results[tool] = rt.call(
            tool, {"order_code": order_code}, reason or probe_reasons[tool])
        return probe_results[tool]

    run_probe(first_probe,
              "采纳 LLM 工具建议，先探查该资源路径"
              if llm_suggestions and llm_suggestions[0]["adopted"]
              and first_probe != "probe_substitutes" else None)
    sub = probe_results.get("probe_substitutes") or run_probe(
        "probe_substitutes")
    sub_cover = sub["cover_by_material"]
    fully_by_sub = all(sub_cover.get(code, 0.0) >= need - EPS
                       for code, need in shortages.items())
    remaining_probes = [tool for tool in (
        "probe_substitutes", "probe_transfers", "probe_expedites")
        if tool not in probe_results]
    if optimization_mode == "pareto":
        # Pareto needs the complete arc catalog: probe all resources
        # even when substitute alone covers (trace records this).
        for tool in remaining_probes:
            run_probe(tool, "Pareto 模式需完整资源弧目录，探查全部资源")
    elif fully_by_sub:
        pass  # substitute covers: skip remaining deep probes
    else:
        reason = ("替代料只能部分覆盖，继续探查其余资源路径"
                  if sub["available"] else
                  "替代料不可用，转向其余资源路径")
        for tool in remaining_probes:
            run_probe(tool, reason)

    ctx = rt.probe_context
    if optimization_mode == "pareto":
        gen = rt.call("optimize_candidate_plans",
                      {"order_code": order_code,
                       "probe_fingerprint": ctx.fingerprint(),
                       "preference": preference,
                       "budget_cap": budget_cap, "lead_cap": lead_cap,
                       "risk_cap": risk_cap},
                      "多目标 MILP 生成 Pareto 候选并经 MRP 二次验证")
    else:
        gen = rt.call("generate_candidate_plans",
                      {"order_code": order_code,
                       "probe_fingerprint": ctx.fingerprint()},
                      "用探查确认的资源生成候选（固定策略集，不含未探查/不可用资源）")
    candidates = gen["candidates"]
    rt.call("compare_plans", {"order_code": order_code},
            "比较候选并给出推荐依据")
    pareto_explanation = None
    pareto_explanation_reason = None
    if use_llm_explanation:
        pareto_explanation, pareto_explanation_reason = _pareto_explanation(
            case, rt, llm_provider, candidates, gen.get("mode", "legacy"),
            session=session)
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
            "optimization_mode": optimization_mode,
            "llm_suggestions": llm_suggestions,
            "pareto_explanation": pareto_explanation,
            "pareto_explanation_reason": pareto_explanation_reason,
            "optimizer_mode": gen.get("mode", "legacy"),
            "fallback_reason": gen.get("fallback_reason"),
            "capability": ("动态编排+多目标优化 Pareto 候选（MRP 验证）"
                           if gen.get("mode") == "pareto" else
                           "动态编排+固定策略候选"
                           + ("（优化不可用已回退）"
                              if gen.get("mode") == "fallback_legacy" else ""))}
    return "COMPLETED_INFEASIBLE", {
        "summary": "当前约束下无法完全恢复生产能力"
                   + (f"，最高可产 {best['producible_after']}/{best['planned_qty']}"
                      if best else "，无可行候选"),
        "recommended_strategy": best["strategy"] if best else None,
        "remaining_leaf_shortages": (best["remaining_leaf_shortages"]
                                     if best else shortages),
        "candidates": candidates, "plan_codes": plan_codes,
        "unavailable_strategies": ctx.unavailable,
        "optimization_mode": optimization_mode,
        "llm_suggestions": llm_suggestions,
        "pareto_explanation": pareto_explanation,
        "pareto_explanation_reason": pareto_explanation_reason,
        "optimizer_mode": gen.get("mode", "legacy"),
        "fallback_reason": gen.get("fallback_reason"),
        "capability": ("动态编排+多目标优化 Pareto 候选（MRP 验证）"
                       if gen.get("mode") == "pareto" else
                       "动态编排+固定策略候选")}

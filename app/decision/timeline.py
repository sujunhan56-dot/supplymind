"""Business-readable decision timeline (product stage C).

Pure presentation transform over the persisted trace + conclusion:
it never recomputes business numbers, never calls tools or models,
and never writes. Each step answers, in planner language: what the
system did, on what basis, and what came out. Deterministic
calculation, AI assistance and draft writes are labelled separately
so the UI cannot present model output as computed fact.
"""
from __future__ import annotations

_TITLES = {
    "get_exception_context": "读取异常上下文",
    "analyze_supplier_delay": "量化供应商延期影响",
    "analyze_order_impact": "分析订单影响与物料缺口",
    "probe_substitutes": "探查替代物料",
    "probe_transfers": "探查跨工厂调拨",
    "probe_expedites": "探查采购加急",
    "compare_plans": "比较候选方案",
    "generate_candidate_plans": "生成处置候选方案",
    "optimize_candidate_plans": "多目标优化生成 Pareto 候选",
    "persist_draft_plans": "保存草稿方案待人工审批",
    "llm_tool_suggestion": "模型建议探查顺序",
    "llm_pareto_explanation": "生成方案取舍解释",
}

_STATUS_LABEL = {
    "success": "完成", "error": "失败", "rejected": "未采纳",
    "fallback": "已回退确定性结果", "deduplicated": "复用已算结果",
}


def _kind(tool: str, permission: str) -> str:
    if tool.startswith("llm_"):
        return "ai"
    if permission == "write_draft":
        return "write_draft"
    return "deterministic"


def _fmt(value) -> str:
    if isinstance(value, float):
        return f"{value:,.2f}".rstrip("0").rstrip(".")
    return str(value)


def _result(tool: str, out: dict, status: str, error_code: str) -> str:
    if status == "error":
        return f"执行失败，错误码 {error_code or '未知'}，未产生业务变更"
    if not isinstance(out, dict) or not out:
        return "无结果返回"
    if tool == "get_exception_context":
        return f"异常 {out.get('exception_code', '-')} 上下文已载入"
    if tool == "analyze_supplier_delay":
        affected = out.get("affected_orders") or []
        if affected:
            a = affected[0]
            return (f"延期 {out.get('delay_days', '-')} 天后订单 "
                    f"{a.get('order_code', '-')} 可产量由 "
                    f"{_fmt(a.get('producible_before'))} 降至 "
                    f"{_fmt(a.get('producible_after'))}，"
                    f"涉及采购单 {len(out.get('shifted_purchase_orders') or [])} 张")
        return "延期未影响关联订单可产量"
    if tool == "analyze_order_impact":
        shortages = out.get("leaf_shortages") or []
        detail = "、".join(
            f"{s.get('material_code')} 缺 {_fmt(s.get('net_shortage'))}"
            for s in shortages[:4])
        return (f"订单 {out.get('order_code', '-')} 可生产 "
                f"{_fmt(out.get('producible_qty'))}/{_fmt(out.get('planned_qty'))} 台"
                + (f"，叶子物料缺口：{detail}" if detail else "，无叶子物料缺口"))
    if tool.startswith("probe_"):
        rows = out.get("rows") or []
        if not out.get("available"):
            return "该资源路径不可用，已排除"
        cost = sum(float(r.get("total_cost") or 0) for r in rows)
        return f"找到 {len(rows)} 条可用资源，规划成本合计 {_fmt(cost)} 元"
    if tool == "optimize_candidate_plans":
        return (f"求解器 {out.get('solver', '-')} 完成 {out.get('solves', '-')} 次求解，"
                f"{out.get('verified', '-')} 个候选通过 MRP 二次验证，"
                f"淘汰被支配候选 {out.get('dominated_eliminated', 0)} 个")
    if tool == "generate_candidate_plans":
        cands = out.get("candidates") or []
        return f"生成 {len(cands)} 套处置候选方案"
    if tool == "compare_plans":
        ranking = out.get("ranking") or []
        if ranking:
            top = ranking[0]
            return (f"首选方案评分 {_fmt(top.get('score'))}，恢复产能 "
                    f"{_fmt(top.get('producible_after'))} 台，"
                    f"成本 {_fmt(top.get('total_cost'))} 元")
        return "无可比较候选"
    if tool == "persist_draft_plans":
        codes = out.get("plan_codes") or out.get("plans") or []
        return f"已保存 {len(codes)} 套草稿方案，等待人工审批，未自动执行"
    if tool == "llm_tool_suggestion":
        if out.get("adopted"):
            return f"采纳模型建议，先探查 {out.get('suggested_tool')}"
        return "未采纳模型建议，按确定性默认顺序探查"
    if tool == "llm_pareto_explanation":
        if out.get("llm_used"):
            return "模型解释已通过结构化指标引用校验，数字由服务端渲染"
        return "模型不可用或校验未通过，使用确定性模板解释"
    return "已完成"


def build_timeline(trace: list[dict], conclusion: dict | None,
                   run_status: str = "") -> list[dict]:
    """Trace rows + conclusion -> ordered business timeline steps."""
    steps = []
    for row in trace or []:
        tool = row.get("tool", "")
        steps.append({
            "seq": row.get("seq"),
            "title": _TITLES.get(tool, tool),
            "kind": _kind(tool, row.get("permission", "")),
            "basis": row.get("decision_reason") or "",
            "result": _result(tool, row.get("output") or {},
                              row.get("status", ""),
                              row.get("error_code", "")),
            "status": row.get("status", ""),
            "status_label": _STATUS_LABEL.get(row.get("status", ""),
                                              row.get("status", "")),
            "duration_ms": row.get("duration_ms"),
        })
    conclusion = conclusion or {}
    if conclusion.get("summary"):
        steps.append({
            "seq": len(steps) + 1,
            "title": "形成决策结论",
            "kind": "deterministic",
            "basis": "汇总上述确定性计算与候选比较结果，审批仍由人工完成",
            "result": conclusion["summary"],
            "status": run_status,
            "status_label": _STATUS_LABEL.get(run_status, run_status),
            "duration_ms": None,
        })
    return steps

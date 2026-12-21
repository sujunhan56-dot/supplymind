"""Product stage C: AI in workflow, Pareto explanation, timeline.

Covers the three delivery goals without touching accepted 3B
governance, MRP/BOM, optimiser or approval semantics:
1. NL exception entry extracts a draft only; business records are
   created solely by the confirmed manual-create path.
2. Pareto explanation separates deterministic numbers, planning
   assumptions and model/template text.
3. Decision trace renders as a business timeline, not raw JSON.
"""
import datetime as dt
import pathlib

from app import exception_cases as exc
from app.decision import run_decision
from app.decision.timeline import build_timeline
from app.llm import extract_exception
from app.models import ExceptionCase

HTML = (pathlib.Path(__file__).parent.parent
        / "app" / "static" / "index.html").read_text(encoding="utf-8")


def _case(session, key="stage-c"):
    case, _ = exc.create_manual(
        session, type="供应商延期", material_code="M001",
        factory_code="F-SH", risk_level="高", expected_impact_date=None,
        description="电芯延期14天", reporter="planner",
        order_code="WO-2027-001", idempotency_key=key,
        discovered_date=dt.date(2027, 1, 4))
    return case


def test_nl_extraction_is_draft_only_no_business_record(session):
    before = session.query(ExceptionCase).count()
    result = extract_exception(
        session, "上海工厂电芯 M001 供应商延期 14 天，影响订单 WO-2027-001")
    # No key in tests: explicit deterministic fallback, never faked.
    assert result["llm_used"] is False
    assert result["status"] == "unavailable_fallback"
    assert result["fallback_reason"]
    assert session.query(ExceptionCase).count() == before


def test_confirmed_entry_creates_case_only_after_confirmation(session):
    extract_exception(session, "M001 延期")
    assert session.query(ExceptionCase).count() == 0
    case = _case(session)  # the confirmed submit path
    assert case.code
    assert session.query(ExceptionCase).count() == 1


def test_timeline_business_language_and_kinds():
    trace = [
        {"seq": 1, "tool": "analyze_order_impact", "permission": "read",
         "status": "success", "decision_reason": "量化缺口",
         "output": {"order_code": "WO-1", "planned_qty": 200,
                    "producible_qty": 140,
                    "leaf_shortages": [{"material_code": "M001",
                                        "net_shortage": 10}]},
         "error_code": "", "duration_ms": 3},
        {"seq": 2, "tool": "llm_pareto_explanation", "permission": "read",
         "status": "fallback", "decision_reason": "模板回退",
         "output": {"llm_used": False}, "error_code": "",
         "duration_ms": 1},
        {"seq": 3, "tool": "persist_draft_plans",
         "permission": "write_draft", "status": "success",
         "decision_reason": "保存草稿",
         "output": {"plan_codes": ["PLN-1"]}, "error_code": "",
         "duration_ms": 2},
    ]
    steps = build_timeline(trace, {"summary": "推荐方案"}, "COMPLETED")
    assert [s["kind"] for s in steps] == [
        "deterministic", "ai", "write_draft", "deterministic"]
    assert steps[0]["title"] == "分析订单影响与物料缺口"
    assert "M001 缺 10" in steps[0]["result"]
    assert "模板" in steps[1]["result"]
    assert "等待人工审批" in steps[2]["result"]
    assert steps[-1]["result"] == "推荐方案"
    for step in steps:  # business language, not raw JSON
        assert "{" not in step["result"]


def test_decision_run_carries_timeline_and_explanation(session):
    case = _case(session)
    run = run_decision(session, case.code, actor="planner",
                       optimization_mode="pareto",
                       structured_params={"delay_days": 14},
                       use_llm_explanation=True)
    assert run["status"] == "COMPLETED"
    timeline = run["timeline"]
    assert len(timeline) == len(run["trace"]) + 1
    kinds = {s["kind"] for s in timeline}
    assert "deterministic" in kinds and "ai" in kinds
    expl = run["conclusion"]["pareto_explanation"]
    assert expl["llm_used"] is False  # no key: template, labelled
    assert expl["assumption_version"] == "planning-assumptions-v1"
    assert "规划假设" in expl["text"] or "planning-assumptions" in expl["text"]


def test_frontend_stage_c_entry_points():
    for marker in (
            "用一句话描述异常", "抽取字段", "/llm/extract-exception",
            "确认并提交上报", "不创建异常、不修改业务数据",
            "生成方案取舍解释", "/pareto-explanation",
            "确定性计算", "规划假设", "模型解释", "模板解释",
            "决策过程", "原始轨迹记录，供审计核查",
            "run.timeline"):
        assert marker in HTML, marker
    # Extraction must not auto-submit: submit stays a separate action.
    assert HTML.count('post("/exceptions"') == 1
    assert "extractNL" in HTML and "submitReport" in HTML

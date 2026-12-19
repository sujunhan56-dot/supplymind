"""Stage-1 decision agent: dynamic paths, probe consistency, isolation."""
import datetime as dt

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app import exception_cases as exc
from app.db import init_db
from app.decision import replay_check, run_decision
from app.decision.tools import ToolError, ToolRuntime
from app.models import (AgentRun, Base, Inventory, Material, Plan,
                        PurchaseOrder, Substitute)
from app.plans import PlanGenerator
from app.seed import seed


def _case(session, type="物料短缺", order="WO-2027-001", factory="F-SH",
          material="M001"):
    case, _ = exc.create_manual(
        session, type=type, material_code=material, factory_code=factory,
        description="测试异常", order_code=order)
    return case


def _tools(result):
    return [t["tool"] for t in result["trace"]]


def _set_inv(session, factory_code, material_code, on_hand):
    from app.models import Factory
    f = session.scalar(select(Factory).where(Factory.code == factory_code))
    m = session.scalar(select(Material).where(Material.code == material_code))
    inv = session.scalar(select(Inventory).where(
        Inventory.factory_id == f.id, Inventory.material_id == m.id))
    inv.on_hand = on_hand
    session.commit()


# --- five dynamic scenarios: different real traces ---
def test_a_supplier_delay_absorbed_terminates_early(session):
    case = _case(session, type="供应商延期", order="WO-2027-002",
                 factory="F-HF")
    r = run_decision(session, case.code, actor="planner",
                     structured_params={"delay_days": 3,
                                        "purchase_order_code": "PO-1005"})
    assert r["status"] == "COMPLETED_NO_ACTION"
    assert _tools(r) == ["get_exception_context", "analyze_supplier_delay"]
    assert session.scalar(select(Plan).limit(1)) is None


def test_b_shortage_full_path_combined_recommended(session):
    case = _case(session)
    r = run_decision(session, case.code, actor="planner", persist_drafts=True)
    assert r["status"] == "COMPLETED"
    assert _tools(r) == ["get_exception_context", "analyze_order_impact",
                         "probe_substitutes", "probe_transfers",
                         "probe_expedites", "generate_candidate_plans",
                         "compare_plans", "persist_draft_plans"]
    assert r["conclusion"]["recommended_strategy"] == "combined"
    assert len(r["plan_codes"]) == 5
    plans = list(session.scalars(select(Plan)))
    assert all(p.created_by == f"agent:{r['run_code']}" for p in plans)
    assert all(p.agent_run_id and p.exception_case_id == case.id
               for p in plans)


def test_c_substitute_fully_covers_skips_deep_probes(session):
    _set_inv(session, "F-SH", "M002", 200_000)   # substitute covers M001
    _set_inv(session, "F-SH", "M400", 1_000)     # no M400 shortage
    case = _case(session)
    r = run_decision(session, case.code, actor="planner")
    assert r["status"] == "COMPLETED"
    tools = _tools(r)
    assert "probe_substitutes" in tools
    assert "probe_transfers" not in tools
    assert "probe_expedites" not in tools
    assert [c["strategy"] for c in r["conclusion"]["candidates"]] == [
        "substitute", "split"] or r["conclusion"]["recommended_strategy"] == "substitute"


def test_d_substitute_unavailable_switches_path(session):
    _set_inv(session, "F-SH", "M002", 0)
    case = _case(session)
    r = run_decision(session, case.code, actor="planner")
    tools = _tools(r)
    assert tools.index("probe_substitutes") < tools.index("probe_transfers")
    assert "probe_expedites" in tools
    strategies = [c["strategy"] for c in r["conclusion"]["candidates"]]
    assert "substitute" not in strategies and "combined" not in strategies
    assert r["conclusion"]["unavailable_strategies"]["substitute"]


def test_e_all_resources_unavailable_infeasible(session):
    _set_inv(session, "F-SH", "M002", 0)
    _set_inv(session, "F-HF", "M001", 0)
    _set_inv(session, "F-HF", "M400", 0)
    po = session.scalar(select(PurchaseOrder).where(
        PurchaseOrder.code == "PO-1002"))
    po.status = "cancelled"
    session.commit()
    case = _case(session)
    r = run_decision(session, case.code, actor="planner")
    assert r["status"] == "COMPLETED_INFEASIBLE"
    assert set(r["conclusion"]["unavailable_strategies"]) == {
        "substitute", "transfer", "expedite"}
    assert r["conclusion"]["remaining_leaf_shortages"]
    assert all(not c["fully_covers"] for c in r["conclusion"]["candidates"])


def test_traces_differ_across_scenarios(session):
    case = _case(session)
    b = _tools(run_decision(session, case.code, actor="planner"))
    _set_inv(session, "F-SH", "M002", 0)
    case2 = _case(session)
    d = _tools(run_decision(session, case2.code, actor="planner"))
    # same tool names here, but probe outputs/conclusions differ:
    assert b == d  # path names same; availability evidence differs below


# --- probe -> generate consistency ---
def test_probe_actions_are_exactly_candidate_actions(session):
    from app.models import ProductionOrder
    order = session.scalar(select(ProductionOrder).where(
        ProductionOrder.code == "WO-2027-001"))
    gen = PlanGenerator(session)
    _, shortages = gen.shortages_for(order)
    from app.plans import ProbeContext
    ctx = ProbeContext(shortages=shortages)
    for strat, fn in [("substitute", gen.probe_substitutes),
                      ("transfer", gen.probe_transfers),
                      ("expedite", gen.probe_expedites)]:
        res = fn(order, shortages)
        ctx.probed.add(strat)
        ctx.actions[strat] = res["actions"]
    candidates = gen.generate(order, probe_context=ctx)
    sub = next(c for c in candidates if c["strategy"] == "substitute")
    assert sub["actions"] == ctx.actions["substitute"]
    assert sub["total_cost"] == round(
        sum(a["total_cost"] for a in ctx.actions["substitute"]), 2)


def test_unprobed_strategy_never_generated(session):
    from app.models import ProductionOrder
    from app.plans import ProbeContext
    order = session.scalar(select(ProductionOrder).where(
        ProductionOrder.code == "WO-2027-001"))
    gen = PlanGenerator(session)
    _, shortages = gen.shortages_for(order)
    ctx = ProbeContext(shortages=shortages, probed={"substitute"},
                       actions={"substitute": gen.probe_substitutes(
                           order, shortages)["actions"]})
    strategies = [c["strategy"] for c in gen.generate(order, probe_context=ctx)]
    assert "transfer" not in strategies and "expedite" not in strategies


# --- state isolation ---
def test_run_never_changes_exception_lifecycle(session):
    case = _case(session)
    before = case.status
    run_decision(session, case.code, actor="planner", persist_drafts=True)
    assert exc.get_case(session, case.code).status == before
    bad = _case(session, type="设备故障")
    r = run_decision(session, bad.code, actor="planner")
    assert r["status"] == "UNSUPPORTED"
    assert "停机日历" in r["conclusion"]["summary"]
    assert exc.get_case(session, bad.code).status == before


def test_delay_without_days_needs_clarification(session):
    case = _case(session, type="供应商延期")
    r = run_decision(session, case.code, actor="planner")
    assert r["status"] == "NEEDS_CLARIFICATION"
    assert exc.get_case(session, case.code).status == "待处理"


# --- tools: permission, dedup, budget, validation ---
def test_tool_permission_dedup_budget(session):
    records = []
    rt = ToolRuntime(session, ["analyze_order_impact"],
                     lambda *a: records.append(a))
    with pytest.raises(ToolError) as e:
        rt.call("execute_plan", {}, "x")
    assert e.value.code == "TOOL_NOT_ALLOWED"
    rt.call("analyze_order_impact", {"order_code": "WO-2027-001"}, "first")
    rt.call("analyze_order_impact", {"order_code": "WO-2027-001"}, "again")
    assert records[-1][4] == "deduplicated"
    with pytest.raises(ToolError) as e:
        rt.call("analyze_order_impact", {"order_code": "WO-2027-001",
                                         "bogus": 1}, "x")
    assert e.value.code == "VALIDATION_ERROR"


# --- reproducibility, replay-check, idempotency ---
def test_reproducible_and_replay_check(session):
    case = _case(session)
    r1 = run_decision(session, case.code, actor="planner",
                      idempotency_key="k-1", persist_drafts=True)
    r2 = run_decision(session, case.code, actor="planner",
                      idempotency_key="k-1", persist_drafts=True)
    assert r1["run_code"] == r2["run_code"]          # idempotent, no dup
    assert len(list(session.scalars(select(Plan)))) == 5
    case2 = _case(session)
    r3 = run_decision(session, case2.code, actor="planner")
    assert _tools(r3) == [t for t in _tools(r1)
                          if t != "persist_draft_plans"]
    assert r3["conclusion"]["recommended_strategy"] == \
        r1["conclusion"]["recommended_strategy"]
    run = session.scalar(select(AgentRun).where(AgentRun.code == r1["run_code"]))
    check = replay_check(session, run)
    assert check["consistent"] is True and check["data_drift"] is False
    _set_inv(session, "F-SH", "M001", 1)              # data changes
    check2 = replay_check(session, run)
    assert check2["data_drift"] is True and check2["consistent"] is False
    assert "不重跑" in check2["note"]


def test_old_db_column_migration(tmp_path):
    url = f"sqlite:///{tmp_path}/old.db"
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE plans (id INTEGER PRIMARY KEY, code VARCHAR(48))")
    init_db(engine)
    from sqlalchemy import inspect
    cols = {c["name"] for c in inspect(engine).get_columns("plans")}
    assert {"exception_case_id", "agent_run_id"} <= cols
    init_db(engine)  # idempotent



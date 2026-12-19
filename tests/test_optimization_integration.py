"""Stage 2C/2D: decision integration, fallback, permissions, idempotency."""
import pathlib

import pytest
from sqlalchemy import select

from app.decision import run_decision
from app.decision.tools import ToolError, ToolRuntime
from app.exception_cases import sync_system_cases
from app.main import _derived_exception_rows, _order_rows, _purchase_rows
from app.models import AgentRun, Inventory, Plan


@pytest.fixture()
def exception_code(session):
    rows = _order_rows(session)
    derived = _derived_exception_rows(session, rows,
                                      _purchase_rows(session, rows))
    shortages = {o["order_code"]: o["leaf_shortages"] for o in rows}
    cases = sync_system_cases(session, derived, shortages)
    case = next(c for c in cases if c["order_code"] == "WO-2027-001"
                and c["type"] == "物料短缺")
    return case["id"]


def test_pareto_mode_trace_and_candidates(session, exception_code):
    pytest.importorskip("ortools")
    run = run_decision(session, exception_code, actor="planner",
                       optimization_mode="pareto")
    tools = [t["tool"] for t in run["trace"]]
    assert "optimize_candidate_plans" in tools
    assert "generate_candidate_plans" not in tools
    # Full probe for arc catalog.
    assert {"probe_substitutes", "probe_transfers",
            "probe_expedites"} <= set(tools)
    assert run["conclusion"]["optimizer_mode"] == "pareto"
    cands = run["conclusion"]["candidates"]
    assert len(cands) >= 3
    assert cands[0]["fully_covers"] is True


def test_legacy_mode_unchanged(session, exception_code):
    run = run_decision(session, exception_code, actor="planner")
    tools = [t["tool"] for t in run["trace"]]
    assert "generate_candidate_plans" in tools
    assert "optimize_candidate_plans" not in tools
    assert run["conclusion"]["optimization_mode"] == "legacy"


def test_pareto_persist_drafts_and_idempotency(session, exception_code):
    pytest.importorskip("ortools")
    before = {(i.factory_id, i.material_id): (i.on_hand, i.allocated)
              for i in session.scalars(select(Inventory))}
    run = run_decision(session, exception_code, actor="planner",
                       optimization_mode="pareto", persist_drafts=True,
                       idempotency_key="pareto-test-1")
    plans = list(session.scalars(select(Plan).where(
        Plan.agent_run_id.is_not(None))))
    assert plans and all(p.status == "DRAFT" for p in plans)
    assert all(p.created_by.startswith("agent:") for p in plans)
    after = {(i.factory_id, i.material_id): (i.on_hand, i.allocated)
             for i in session.scalars(select(Inventory))}
    assert before == after  # optimiser never mutates inventory
    again = run_decision(session, exception_code, actor="planner",
                         optimization_mode="pareto", persist_drafts=True,
                         idempotency_key="pareto-test-1")
    assert again["run_code"] == run["run_code"]
    assert len(list(session.scalars(select(AgentRun)))) == 1


def test_optimizer_fallback_labelled(session, exception_code, monkeypatch):
    import app.optimization.pareto as pareto_mod
    from app.optimization.solver import OptimizerUnavailable

    def boom(*a, **k):
        raise OptimizerUnavailable("ortools 未安装（模拟）")
    monkeypatch.setattr(pareto_mod, "optimize_candidates", boom)
    # tools imports optimize_candidates lazily from module each call.
    run = run_decision(session, exception_code, actor="planner",
                       optimization_mode="pareto")
    assert run["conclusion"]["optimizer_mode"] == "fallback_legacy"
    assert "回退" in run["conclusion"]["capability"]
    assert run["conclusion"]["candidates"]  # legacy candidates present
    assert all(c["strategy"] != "optimized"
               for c in run["conclusion"]["candidates"])


def test_permission_boundary(session):
    rt = ToolRuntime(session, ["optimize_candidate_plans"],
                     lambda *a, **k: None)
    for forbidden in ("approve_plan", "execute_plan", "rollback_plan",
                      "mutate_inventory", "close_exception"):
        assert forbidden not in rt.registry
        with pytest.raises(ToolError):
            rt.call(forbidden, {}, "test")
    assert rt.registry["optimize_candidate_plans"].permission == "generate"


def test_optimization_module_does_not_import_workflow():
    root = pathlib.Path(__file__).parent.parent / "app" / "optimization"
    for path in root.glob("*.py"):
        text = path.read_text()
        assert "workflow" not in text or "never" in text or \
            "不" in text or "no " in text.lower()
        assert "from ..workflow" not in text
        assert "import workflow" not in text


def test_invalid_mode_and_caps(session, exception_code):
    with pytest.raises(ValueError):
        run_decision(session, exception_code, actor="planner",
                     optimization_mode="bogus")
    pytest.importorskip("ortools")
    run = run_decision(session, exception_code, actor="planner",
                       optimization_mode="pareto", budget_cap=100.0)
    # Infeasible caps: reported via fallback, not silently relaxed.
    assert run["conclusion"]["optimizer_mode"] == "fallback_legacy"
    assert run["conclusion"]["fallback_reason"]

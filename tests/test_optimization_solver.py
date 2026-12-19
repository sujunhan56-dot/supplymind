"""Stage 2B: MILP + Pareto + MRP verification (OR-Tools optional)."""
import pytest
from sqlalchemy import select

from app.models import ProductionOrder
from app.optimization.catalog import build_catalog
from app.optimization.pareto import (optimize_candidates, pareto_filter,
                                     verify_candidate)
from app.optimization.solver import (OptimizerInfeasible, OptimizerTimeout,
                                     OptimizerUnavailable, solve,
                                     solver_available)
from app.plans import PlanGenerator

ortools = pytest.importorskip("ortools")


@pytest.fixture()
def ctx(session):
    order = session.scalar(select(ProductionOrder).where(
        ProductionOrder.code == "WO-2027-001"))
    gen = PlanGenerator(session)
    _, shortages = gen.shortages_for(order)
    return gen, order, build_catalog(gen, order, shortages)


def test_solver_available_scips_or_cbc():
    ok, info = solver_available()
    assert ok and ("SCIP" in info or "CBC" in info)


def test_min_cost_full_coverage_matches_legacy_combined(ctx):
    gen, order, cat = ctx
    sol = solve(cat, objective="min_cost", full_coverage=True)
    assert sol["status"] == "OPTIMAL"
    assert sol["model_cost"] == pytest.approx(13352.34, abs=1)


def test_pareto_seed_tradeoffs(ctx):
    gen, order, cat = ctx
    result = optimize_candidates(gen, order, cat)
    cands = result["candidates"]
    assert len(cands) >= 3
    full = [c for c in cands if c["fully_covers"]]
    # Cheapest full cover and lower-risk full cover both survive.
    assert min(c["total_cost"] for c in full) == pytest.approx(13352.34, abs=1)
    assert any(c["risk_score"] == pytest.approx(0.2)
               and c["total_cost"] > 90000 for c in full)
    # Partial-recovery cheaper tradeoffs survive too.
    assert any(not c["fully_covers"] and c["total_cost"] < 1000
               for c in cands)
    for c in cands:
        assert c["optimizer"]["mrp_verified"] is True
        assert c["optimizer"]["assumption_version"] == \
            "planning-assumptions-v1"
    # No kept candidate dominates another.
    kept, dominated = pareto_filter(cands)
    assert dominated == 0 and len(kept) == len(cands)


def test_new_combination_not_in_legacy(ctx):
    gen, order, cat = ctx
    result = optimize_candidates(gen, order, cat)
    combos = {tuple(sorted(a["action_type"] for a in c["actions"]))
              for c in result["candidates"]}
    assert ("expedite", "transfer") in combos  # legacy has no such plan


def test_mrp_verification_eliminates_inconsistent(ctx):
    gen, order, cat = ctx
    baseline, _ = gen.shortages_for(order)
    fake = {"chosen": [{"arc_id": "sub:M001->M002", "cover": 999999.0}],
            "slack": {"M001": 0.0, "M400": 5.0}, "model_cost": 1.0}
    cand, reason = verify_candidate(gen, order, baseline, cat, fake)
    assert cand is None and reason


def test_infeasible_user_caps_reported(ctx):
    gen, order, cat = ctx
    with pytest.raises(OptimizerInfeasible):
        optimize_candidates(gen, order, cat, budget_cap=100.0)


def test_unavailable_and_timeout(ctx):
    gen, order, cat = ctx
    with pytest.raises(OptimizerUnavailable):
        optimize_candidates(gen, order, cat, force_unavailable=True)
    with pytest.raises(OptimizerTimeout):
        solve(cat, time_limit_s=0)

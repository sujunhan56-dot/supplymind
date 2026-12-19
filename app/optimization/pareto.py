"""Pareto candidate generation + MRP verification (stage 2B).

Epsilon-constraint solves produce raw arc selections; every candidate
is assembled into the legacy candidate dict shape, re-simulated by the
existing MRP engine (PlanGenerator._build), checked against the model
claim, and only then non-dominated-filtered on verified metrics
(producible_after, total_cost, lead_time_impact_days, risk_score).
"""
from __future__ import annotations

from ..engine import EPS
from ..plans import (ASSUMPTION_VERSION, EXPEDITE_FIXED_COST,
                     EXPEDITE_PREMIUM_RATE, SUBSTITUTE_SWITCH_COST_RATE,
                     TRANSFER_COST_RATE, TRANSFER_FIXED_COST)
from .catalog import ArcCatalog
from .solver import OptimizerInfeasible, OptimizerTimeout, solve

MAX_CANDIDATES = 8


def _actions_for(catalog: ArcCatalog, chosen: list[dict],
                 order) -> list[dict]:
    by_id = {a.arc_id: a for a in catalog.arcs}
    actions = []
    for item in chosen:
        arc = by_id[item["arc_id"]]
        cover = item["cover"]
        t = arc.template
        if arc.kind == "substitute":
            qty = cover * arc.ratio
            actions.append({
                "action_type": "substitute", "material_id": arc.material_id,
                "substitute_id": t["substitute_id"], "qty": qty,
                "cover_qty": cover,
                "unit_cost": t["unit_price"] * SUBSTITUTE_SWITCH_COST_RATE,
                "total_cost": qty * t["unit_price"]
                * SUBSTITUTE_SWITCH_COST_RATE,
                "detail": {"ratio": arc.ratio, "validated": True,
                           "note": t.get("note"), "arc_id": arc.arc_id,
                           "assumption_version": ASSUMPTION_VERSION}})
        elif arc.kind == "transfer":
            actions.append({
                "action_type": "transfer", "material_id": arc.material_id,
                "from_factory_id": t["from_factory_id"],
                "to_factory_id": t["to_factory_id"], "qty": cover,
                "cover_qty": cover,
                "unit_cost": t["unit_price"] * TRANSFER_COST_RATE,
                "total_cost": TRANSFER_FIXED_COST
                + cover * t["unit_price"] * TRANSFER_COST_RATE,
                "detail": {"donor_usable": t["donor_usable"],
                           "donor_own_need": t["donor_own_need"],
                           "donor_surplus": t["donor_surplus"],
                           "fixed_cost": TRANSFER_FIXED_COST,
                           "arc_id": arc.arc_id,
                           "assumption_version": ASSUMPTION_VERSION}})
        else:  # expedite whole PO
            qty = t["po_qty"]
            actions.append({
                "action_type": "expedite", "material_id": arc.material_id,
                "purchase_order_id": t["purchase_order_id"], "qty": qty,
                "cover_qty": qty,
                "unit_cost": t["unit_price"] * EXPEDITE_PREMIUM_RATE,
                "total_cost": EXPEDITE_FIXED_COST
                + qty * t["unit_price"] * EXPEDITE_PREMIUM_RATE,
                "detail": {"po_code": t["po_code"], "po_qty": qty,
                           "whole_po": True,
                           "eta_before": t["eta_before"],
                           "eta_after": t["eta_after"],
                           "supplier_reliability": t["supplier_reliability"],
                           "fixed_cost": EXPEDITE_FIXED_COST,
                           "arc_id": arc.arc_id,
                           "assumption_version": ASSUMPTION_VERSION}})
    return actions


def verify_candidate(generator, order, baseline, catalog, solution) -> tuple:
    """MRP-verify one raw solution. Returns (candidate|None, reason)."""
    actions = _actions_for(catalog, solution["chosen"], order)
    if not actions:
        return None, "空动作集"
    # Pool / capacity re-check independent of the solver.
    pool_use: dict[str, float] = {}
    by_id = {a.arc_id: a for a in catalog.arcs}
    for item in solution["chosen"]:
        arc = by_id[item["arc_id"]]
        if item["cover"] > arc.capacity_cover + 1e-6:
            return None, f"弧 {arc.arc_id} 覆盖超容量"
        if arc.pool_key:
            pool_use[arc.pool_key] = (pool_use.get(arc.pool_key, 0.0)
                                      + item["cover"] * arc.ratio)
    for pool_key, used in pool_use.items():
        if used > catalog.pools[pool_key] + 1e-6:
            return None, f"替代料库存池 {pool_key} 超占 {used}>{catalog.pools[pool_key]}"
    cand = generator._build(order, baseline, "optimized",
                            "多目标优化方案", actions)
    if cand is None:
        return None, "MRP 组装失败"
    # Model-vs-MRP consistency: verified remaining shortages must match
    # solver slack (expedite overshoot may reduce slack to zero).
    for code, slack in solution["slack"].items():
        remaining = cand["remaining_leaf_shortages"].get(code, 0.0)
        if remaining > slack + 1.0:
            return None, (f"MRP 验证不一致: {code} 剩余缺口 {remaining} "
                          f"> 模型松弛 {slack}")
    if abs(cand["total_cost"] - solution["model_cost"]) > 1.0:
        return None, (f"成本对账不一致: MRP {cand['total_cost']} "
                      f"vs 模型 {solution['model_cost']:.2f}")
    # Residual split is recorded, not auto-attached: attaching the
    # delay penalty would make every partial candidate dominated and
    # hide the real cost/recovery tradeoff. attach_residual_split()
    # remains available when the user chooses split delivery.
    residual = order.qty - cand["producible_after"]
    cand["residual_split"] = (
        {"deliver_now": cand["producible_after"], "deliver_later": residual}
        if residual > EPS else None)
    return cand, ""


def _dominates(a: dict, b: dict) -> bool:
    better_or_equal = (
        a["producible_after"] >= b["producible_after"] - EPS
        and a["total_cost"] <= b["total_cost"] + EPS
        and a["lead_time_impact_days"] <= b["lead_time_impact_days"]
        and a["risk_score"] <= b["risk_score"] + EPS)
    strictly = (
        a["producible_after"] > b["producible_after"] + EPS
        or a["total_cost"] < b["total_cost"] - EPS
        or a["lead_time_impact_days"] < b["lead_time_impact_days"]
        or a["risk_score"] < b["risk_score"] - EPS)
    return better_or_equal and strictly


def pareto_filter(candidates: list[dict]) -> tuple[list[dict], int]:
    kept, dominated = [], 0
    for cand in candidates:
        if any(_dominates(other, cand) for other in candidates
               if other is not cand):
            dominated += 1
        else:
            kept.append(cand)
    return kept, dominated


def optimize_candidates(generator, order, catalog: ArcCatalog, *,
                        budget_cap=None, lead_cap=None, risk_cap=None,
                        preference: str = "balanced",
                        time_limit_s: float = 2.0,
                        force_unavailable: bool = False) -> dict:
    """Epsilon-constraint Pareto set. Raises Optimizer* on failure so
    callers can fall back; infeasible user caps are reported, not
    silently relaxed."""
    baseline, _ = generator.shortages_for(order)
    solves: list[dict] = []
    seen: set[tuple] = set()

    def run(**kwargs):
        sol = solve(catalog, time_limit_s=time_limit_s,
                    force_unavailable=force_unavailable, **kwargs)
        key = tuple(sorted((c["arc_id"], round(c["cover"], 3))
                           for c in sol["chosen"]))
        if key not in seen:
            seen.add(key)
            solves.append(sol)
        return sol

    user_caps = dict(budget_cap=budget_cap, lead_cap=lead_cap,
                     risk_cap=risk_cap)
    # Anchors under user caps first: infeasibility here is a real
    # constraint conflict, reported to the caller.
    anchor_cost = run(objective="min_cost", full_coverage=True, **user_caps)
    run(objective="min_risk", full_coverage=True, **user_caps)
    run(objective="min_lead", full_coverage=True, **user_caps)
    # Epsilon grid: risk/lead caps between anchors, budget caps below
    # full-coverage cost for partial-recovery tradeoffs.
    for rc in (0.2, 0.25, 0.3):
        if risk_cap is None or rc <= risk_cap:
            try:
                run(objective="min_cost", full_coverage=True,
                    budget_cap=budget_cap, lead_cap=lead_cap, risk_cap=rc)
            except (OptimizerInfeasible, OptimizerTimeout):
                pass
    for lc in (0, 1):
        if lead_cap is None or lc <= lead_cap:
            try:
                run(objective="min_cost", full_coverage=True,
                    budget_cap=budget_cap, lead_cap=lc, risk_cap=risk_cap)
            except (OptimizerInfeasible, OptimizerTimeout):
                pass
    if budget_cap is None:
        for frac in (0.05, 0.15, 0.4):
            try:
                run(objective="max_coverage", full_coverage=False,
                    budget_cap=anchor_cost["model_cost"] * frac,
                    lead_cap=lead_cap, risk_cap=risk_cap)
            except (OptimizerInfeasible, OptimizerTimeout):
                pass

    verified, eliminated = [], []
    for sol in solves:
        cand, reason = verify_candidate(generator, order, baseline,
                                        catalog, sol)
        if cand is None:
            eliminated.append({"chosen": sol["chosen"], "reason": reason})
            continue
        cand["optimizer"] = {
            "solver": sol["solver"], "status": sol["status"],
            "objective": sol["objective"],
            "assumption_version": ASSUMPTION_VERSION,
            "catalog_fingerprint": catalog.fingerprint(),
            "model_cost": round(sol["model_cost"], 2),
            "mrp_verified": True,
        }
        cand["detail_extra"] = {"optimizer": cand["optimizer"]}
        verified.append(cand)
    if not verified:
        raise OptimizerInfeasible("优化候选全部未通过 MRP 二次验证")
    kept, dominated = pareto_filter(verified)
    # Transparent preference ordering; front itself is complete.
    if preference == "cost":
        kept.sort(key=lambda c: (c["total_cost"], -c["producible_after"]))
    elif preference == "lead":
        kept.sort(key=lambda c: (c["lead_time_impact_days"], c["total_cost"]))
    elif preference == "risk":
        kept.sort(key=lambda c: (c["risk_score"], c["total_cost"]))
    else:  # balanced: full coverage first, then cost
        kept.sort(key=lambda c: (not c["fully_covers"], c["total_cost"]))
    kept = kept[:MAX_CANDIDATES]
    for i, cand in enumerate(kept, 1):
        cand["rank"] = i
        cand["recommended"] = i == 1
        cand["optimizer"]["pareto_rank"] = i
        cand["optimizer"]["preference"] = preference
    return {
        "candidates": kept,
        "solver": anchor_cost["solver"],
        "solves": len(solves),
        "verified": len(verified),
        "dominated_eliminated": dominated,
        "mrp_eliminated": eliminated,
        "assumption_version": ASSUMPTION_VERSION,
        "catalog_fingerprint": catalog.fingerprint(),
    }

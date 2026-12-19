"""MILP solver over the resource-arc catalog (stage 2B).

Model (see docs/ARCHITECTURE.md):
  x_a >= 0   cover from arc a (target-material units)
  y_a in {0,1} arc enabled (pays fixed cost)
  s_m >= 0   uncovered shortage slack for material m
  R, T       risk / lead-time maxima over enabled arcs
Constraints:
  sum_{a->m} x_a + s_m >= d_m          (cover; expedite may overshoot)
  x_a <= cap_a * y_a                   (capacity + fixed-fee linkage)
  x_a = cap_a * y_a  for whole arcs    (expedite whole PO)
  sum_{a in pool k} x_a * ratio_a <= pool_capacity_k
  R >= r_a*y_a, T >= l_a*y_a
  optional budget / lead / risk caps, optional full coverage (s_m = 0)

OR-Tools is optional: import is lazy, absence raises
OptimizerUnavailable and callers fall back to the legacy strategies.
"""
from __future__ import annotations

from ..engine import EPS
from .catalog import ArcCatalog


class OptimizerUnavailable(RuntimeError):
    pass


class OptimizerTimeout(RuntimeError):
    pass


class OptimizerInfeasible(RuntimeError):
    pass


def _load_solver(prefer=("SCIP", "CBC")):
    try:
        from ortools.linear_solver import pywraplp
    except ImportError as exc:
        raise OptimizerUnavailable(
            "ortools 未安装，优化不可用，回退固定策略") from exc
    for name in prefer:
        solver = pywraplp.Solver.CreateSolver(name)
        if solver is not None:
            return pywraplp, solver, name
    raise OptimizerUnavailable(f"无可用 MILP 求解器（尝试 {prefer}）")


def solver_available() -> tuple[bool, str]:
    try:
        _, _, name = _load_solver()
        import ortools
        return True, f"ortools {ortools.__version__} / {name}"
    except OptimizerUnavailable as exc:
        return False, str(exc)


def solve(catalog: ArcCatalog, *, objective: str = "min_cost",
          full_coverage: bool = True, budget_cap: float | None = None,
          lead_cap: float | None = None, risk_cap: float | None = None,
          time_limit_s: float = 2.0, force_unavailable: bool = False) -> dict:
    """One MILP solve. objective: min_cost | min_lead | min_risk |
    max_coverage (minimise normalised slack, then cost)."""
    if force_unavailable:
        raise OptimizerUnavailable("ortools 被强制标记不可用（测试/配置）")
    if time_limit_s <= 0:
        raise OptimizerTimeout("求解时间上限为 0，未启动求解")
    pywraplp, solver, solver_name = _load_solver()
    solver.SetTimeLimit(int(time_limit_s * 1000))
    arcs = catalog.arcs
    demands = catalog.demands
    x = [solver.NumVar(0, a.capacity_cover, f"x_{i}")
         for i, a in enumerate(arcs)]
    y = [solver.BoolVar(f"y_{i}") for i in range(len(arcs))]
    slack = {m: solver.NumVar(0, d, f"s_{m}") for m, d in demands.items()}
    risk_var = solver.NumVar(0, 1, "R")
    lead_var = solver.NumVar(0, 365, "T")

    for m, d in demands.items():
        solver.Add(sum(x[i] for i, a in enumerate(arcs)
                       if a.material_id == m) + slack[m] >= d - EPS)
        if full_coverage:
            solver.Add(slack[m] == 0)
    for i, a in enumerate(arcs):
        if a.whole:
            solver.Add(x[i] == a.capacity_cover * y[i])
        else:
            solver.Add(x[i] <= a.capacity_cover * y[i])
        solver.Add(risk_var >= a.risk * y[i])
        solver.Add(lead_var >= a.lead_days * y[i])
    for pool_key, cap in catalog.pools.items():
        solver.Add(sum(x[i] * a.ratio for i, a in enumerate(arcs)
                       if a.pool_key == pool_key) <= cap + EPS)

    cost_expr = sum(a.fixed_cost * y[i] + a.unit_var_cost * x[i]
                    for i, a in enumerate(arcs))
    if budget_cap is not None:
        solver.Add(cost_expr <= budget_cap)
    if lead_cap is not None:
        solver.Add(lead_var <= lead_cap)
    if risk_cap is not None:
        solver.Add(risk_var <= risk_cap)

    if objective == "min_cost":
        solver.Minimize(cost_expr + 1e-6 * lead_var)
    elif objective == "min_lead":
        solver.Minimize(1e6 * lead_var + cost_expr)
    elif objective == "min_risk":
        solver.Minimize(1e8 * risk_var + cost_expr)
    elif objective == "max_coverage":
        weighted_slack = sum(slack[m] / d for m, d in demands.items() if d > EPS)
        solver.Minimize(1e7 * weighted_slack + cost_expr)
    else:
        raise ValueError(f"未知目标: {objective}")

    status = solver.Solve()
    if status == pywraplp.Solver.INFEASIBLE:
        raise OptimizerInfeasible(
            "当前约束下无可行解（预算/交期/风险上限可能过紧）")
    if status not in (pywraplp.Solver.OPTIMAL, pywraplp.Solver.FEASIBLE):
        raise OptimizerTimeout(
            f"求解未在 {time_limit_s}s 内得到可行解（status={status}）")
    chosen = []
    for i, a in enumerate(arcs):
        if y[i].solution_value() > 0.5 and x[i].solution_value() > EPS:
            chosen.append({"arc_id": a.arc_id, "cover": x[i].solution_value()})
    return {
        "solver": solver_name,
        "status": "OPTIMAL" if status == pywraplp.Solver.OPTIMAL else "FEASIBLE",
        "objective": objective,
        "chosen": chosen,
        "model_cost": sum(a.fixed_cost + a.unit_var_cost * x[i].solution_value()
                          for i, a in enumerate(arcs)
                          if y[i].solution_value() > 0.5),
        "model_risk": risk_var.solution_value(),
        "model_lead_days": lead_var.solution_value(),
        "slack": {catalog.shortages[j]["code"]: slack[m].solution_value()
                  for j, m in enumerate(demands)},
    }

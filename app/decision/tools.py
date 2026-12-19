"""Tool registry: typed, permission-tiered, budgeted, deduplicated.

Permissions: read (no side effects) / generate (compute only) /
write_draft (only via PlanGenerator.persist). Inventory mutation,
approval, execution, rollback and exception closing are NOT in the
registry; calling them is rejected.
"""
from __future__ import annotations

import time

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..engine import DataIntegrityError, ImpactAnalyzer
from ..models import Material, ProductionOrder, PurchaseOrder, Supplier
from ..plans import PlanError, PlanGenerator, ProbeContext
from .context import canonical_hash
from .schemas import (ContextIn, GenerateIn, OptimizeIn, OrderImpactIn,
                      PersistIn, ProbeIn, SupplierDelayIn)

TOOL_VERSION = "1"
MAX_CALLS = 12
MAX_PER_TOOL = 3
TIME_BUDGET_S = 10.0


class ToolError(ValueError):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code
        self.detail = detail


class ToolSpec:
    def __init__(self, name, permission, input_model, fn):
        self.name, self.permission = name, permission
        self.input_model, self.fn = input_model, fn
        self.version = TOOL_VERSION


class ToolRuntime:
    """Executes tools for one run: whitelist, validation, dedup, budget.

    `record` callback persists each real step to the trace.
    Internal state (probe context, candidates) stays in memory and is
    handed from probe tools to the generate tool — never recomputed
    from a different resource picture.
    """

    def __init__(self, session: Session, allowed: list[str], record):
        self.session = session
        self.allowed = set(allowed)
        self.record = record
        self.calls = 0
        self.per_tool: dict[str, int] = {}
        self.cache: dict[str, dict] = {}
        self.started = time.monotonic()
        self.generator = PlanGenerator(session)
        self.probe_context: ProbeContext | None = None
        self.candidates: list[dict] = []
        self.registry = {
            "get_exception_context": ToolSpec(
                "get_exception_context", "read", ContextIn, self._context),
            "analyze_order_impact": ToolSpec(
                "analyze_order_impact", "read", OrderImpactIn, self._impact),
            "analyze_supplier_delay": ToolSpec(
                "analyze_supplier_delay", "read", SupplierDelayIn, self._delay),
            "probe_substitutes": ToolSpec(
                "probe_substitutes", "read", ProbeIn, self._probe_sub),
            "probe_transfers": ToolSpec(
                "probe_transfers", "read", ProbeIn, self._probe_transfer),
            "probe_expedites": ToolSpec(
                "probe_expedites", "read", ProbeIn, self._probe_expedite),
            "compare_plans": ToolSpec(
                "compare_plans", "read", ProbeIn, self._compare),
            "generate_candidate_plans": ToolSpec(
                "generate_candidate_plans", "generate", GenerateIn, self._generate),
            "optimize_candidate_plans": ToolSpec(
                "optimize_candidate_plans", "generate", OptimizeIn,
                self._optimize),
            "persist_draft_plans": ToolSpec(
                "persist_draft_plans", "write_draft", PersistIn, self._persist),
        }
        # Filled by orchestrator before persist.
        self.persist_meta: dict = {}

    # ---- execution wrapper ----
    def call(self, name: str, raw_input: dict, decision_reason: str) -> dict:
        spec = self.registry.get(name)
        if spec is None or name not in self.allowed:
            raise ToolError("TOOL_NOT_ALLOWED", f"工具不在允许集: {name}")
        try:
            parsed = spec.input_model(**raw_input)
        except ValidationError as exc:
            raise ToolError("VALIDATION_ERROR", str(exc)) from exc
        payload = parsed.model_dump()
        input_hash = canonical_hash({"tool": name, "version": spec.version,
                                     "input": payload})
        if input_hash in self.cache:
            out = self.cache[input_hash]
            self.record(spec, payload, input_hash, out, "deduplicated",
                        decision_reason + "（同参重复调用，返回缓存）", 0.0, "")
            return out
        if self.calls >= MAX_CALLS or self.per_tool.get(name, 0) >= MAX_PER_TOOL:
            raise ToolError("BUDGET_EXCEEDED",
                            f"工具调用预算超限: {name}")
        if time.monotonic() - self.started > TIME_BUDGET_S:
            raise ToolError("BUDGET_EXCEEDED", "运行时间预算超限")
        self.calls += 1
        self.per_tool[name] = self.per_tool.get(name, 0) + 1
        t0 = time.monotonic()
        try:
            out = spec.fn(parsed)
        except ToolError as exc:
            self.record(spec, payload, input_hash, {}, "error",
                        decision_reason, (time.monotonic() - t0) * 1000, exc.code)
            raise
        except (DataIntegrityError, PlanError) as exc:
            err = ToolError("DATA_INTEGRITY_ERROR", str(exc))
            self.record(spec, payload, input_hash, {}, "error",
                        decision_reason, (time.monotonic() - t0) * 1000, err.code)
            raise err from exc
        duration = (time.monotonic() - t0) * 1000
        self.cache[input_hash] = out
        self.record(spec, payload, input_hash, out, "success",
                    decision_reason, duration, "")
        return out

    # ---- helpers ----
    def _order(self, code: str) -> ProductionOrder:
        order = self.session.scalar(select(ProductionOrder).where(
            ProductionOrder.code == code))
        if order is None:
            raise ToolError("ENTITY_NOT_FOUND", f"生产订单不存在: {code}")
        return order

    def _ensure_probe_context(self, order) -> ProbeContext:
        if self.probe_context is None:
            _, shortages = self.generator.shortages_for(order)
            self.probe_context = ProbeContext(shortages=shortages)
        return self.probe_context

    # ---- tools ----
    def _context(self, inp: ContextIn) -> dict:
        return {"exception_code": inp.exception_code}

    def _impact(self, inp: OrderImpactIn) -> dict:
        order = self._order(inp.order_code)
        r = ImpactAnalyzer(self.session).analyze_order(order)
        return {"order_code": r["order_code"], "planned_qty": r["planned_qty"],
                "producible_qty": r["producible_qty"], "at_risk": r["at_risk"],
                "leaf_shortages": [
                    {"material_code": m["code"], "net_shortage": m["net_shortage"]}
                    for m in r["materials"]
                    if m["is_leaf"] and m["net_shortage"] > 1e-9]}

    def _delay(self, inp: SupplierDelayIn) -> dict:
        mat = self.session.scalar(select(Material).where(
            Material.code == inp.material_code))
        if mat is None:
            raise ToolError("ENTITY_NOT_FOUND", f"物料不存在: {inp.material_code}")
        supplier_id = None
        if inp.purchase_order_code:
            po = self.session.scalar(select(PurchaseOrder).where(
                PurchaseOrder.code == inp.purchase_order_code))
            if po is None:
                raise ToolError("ENTITY_NOT_FOUND",
                                f"采购单不存在: {inp.purchase_order_code}")
            if po.material_id != mat.id:
                raise ToolError("VALIDATION_ERROR",
                                "采购单物料与异常物料不一致")
            supplier_id = po.supplier_id
        elif inp.supplier_code:
            sup = self.session.scalar(select(Supplier).where(
                Supplier.code == inp.supplier_code))
            if sup is None:
                raise ToolError("ENTITY_NOT_FOUND",
                                f"供应商不存在: {inp.supplier_code}")
            supplier_id = sup.id
        else:
            suppliers = {po.supplier_id for po in self.session.scalars(
                select(PurchaseOrder).where(
                    PurchaseOrder.material_id == mat.id,
                    PurchaseOrder.status == "open"))}
            if len(suppliers) > 1:
                raise ToolError(
                    "NEEDS_CLARIFICATION",
                    "该物料有多个供应商的 open 采购单，请指定采购单或供应商，"
                    "不把全部延期冒充单供应商延期")
            supplier_id = suppliers.pop() if suppliers else None
        return ImpactAnalyzer(self.session).analyze_supplier_delay(
            mat.id, inp.delay_days, supplier_id=supplier_id)

    def _probe(self, strategy: str, order) -> dict:
        ctx = self._ensure_probe_context(order)
        fn = {"substitute": self.generator.probe_substitutes,
              "transfer": self.generator.probe_transfers,
              "expedite": self.generator.probe_expedites}[strategy]
        result = fn(order, ctx.shortages)
        ctx.probed.add(strategy)
        if result["available"]:
            ctx.actions[strategy] = result["actions"]
            ctx.unavailable.pop(strategy, None)
        else:
            ctx.actions[strategy] = []
            ctx.unavailable[strategy] = result["rejection_reason"]
        for mid, cover in result["cover_by_material"].items():
            ctx.cover_by_material[mid] = max(
                ctx.cover_by_material.get(mid, 0.0), cover)
        mats = {m.id: m.code for m in self.session.scalars(select(Material))}
        return {"strategy": strategy, "available": result["available"],
                "rows": result["rows"], "rejected": result.get("rejected", []),
                "rejection_reason": result["rejection_reason"],
                "cover_by_material": {mats.get(k, str(k)): v for k, v in
                                      result["cover_by_material"].items()},
                "probe_fingerprint": ctx.fingerprint()}

    def _probe_sub(self, inp: ProbeIn) -> dict:
        return self._probe("substitute", self._order(inp.order_code))

    def _probe_transfer(self, inp: ProbeIn) -> dict:
        return self._probe("transfer", self._order(inp.order_code))

    def _probe_expedite(self, inp: ProbeIn) -> dict:
        return self._probe("expedite", self._order(inp.order_code))

    def _generate(self, inp: GenerateIn) -> dict:
        order = self._order(inp.order_code)
        ctx = self._ensure_probe_context(order)
        if inp.probe_fingerprint != ctx.fingerprint():
            raise ToolError("VALIDATION_ERROR",
                            "探查指纹不一致，拒绝用过期探查结果生成方案")
        self.candidates = self.generator.generate(order, probe_context=ctx)
        return {"order_code": inp.order_code,
                "probe_fingerprint": ctx.fingerprint(),
                "unavailable_strategies": ctx.unavailable,
                "candidates": [{
                    "strategy": c["strategy"], "title": c["title"],
                    "rank": c["rank"], "recommended": c["recommended"],
                    "producible_before": c["producible_before"],
                    "producible_after": c["producible_after"],
                    "planned_qty": c["planned_qty"],
                    "total_cost": c["total_cost"], "risk_score": c["risk_score"],
                    "lead_time_impact_days": c["lead_time_impact_days"],
                    "score": c["score"], "fully_covers": c["fully_covers"],
                    "remaining_leaf_shortages": c["remaining_leaf_shortages"],
                } for c in self.candidates]}

    @staticmethod
    def _candidate_summary(candidates):
        return [{
            "strategy": c["strategy"], "title": c["title"],
            "rank": c["rank"], "recommended": c["recommended"],
            "producible_before": c["producible_before"],
            "producible_after": c["producible_after"],
            "planned_qty": c["planned_qty"],
            "total_cost": c["total_cost"], "risk_score": c["risk_score"],
            "lead_time_impact_days": c["lead_time_impact_days"],
            "score": c["score"], "fully_covers": c["fully_covers"],
            "remaining_leaf_shortages": c["remaining_leaf_shortages"],
            "optimizer": c.get("optimizer"),
            "residual_split": c.get("residual_split"),
            "actions": [{"action_type": a["action_type"],
                         "material_id": a["material_id"],
                         "qty": a["qty"], "cover_qty": a["cover_qty"],
                         "total_cost": round(a["total_cost"], 2)}
                        for a in c["actions"]],
        } for c in candidates]

    def _optimize(self, inp: OptimizeIn) -> dict:
        """Stage-2 Pareto optimisation. Compute-only (generate tier):
        no persistence, no inventory/approval/execution access.
        Optimiser failure falls back to legacy fixed strategies and is
        labelled fallback, never presented as optimised."""
        from ..optimization.catalog import build_catalog
        from ..optimization.pareto import optimize_candidates
        from ..optimization.solver import (OptimizerInfeasible,
                                           OptimizerTimeout,
                                           OptimizerUnavailable)
        order = self._order(inp.order_code)
        ctx = self._ensure_probe_context(order)
        if inp.probe_fingerprint != ctx.fingerprint():
            raise ToolError("VALIDATION_ERROR",
                            "探查指纹不一致，拒绝用过期探查结果优化")
        catalog = build_catalog(self.generator, order, ctx.shortages)
        try:
            result = optimize_candidates(
                self.generator, order, catalog,
                budget_cap=inp.budget_cap, lead_cap=inp.lead_cap,
                risk_cap=inp.risk_cap, preference=inp.preference,
                force_unavailable=getattr(self, "force_optimizer_unavailable",
                                          False))
        except (OptimizerUnavailable, OptimizerTimeout,
                OptimizerInfeasible) as exc:
            self.candidates = self.generator.generate(order, probe_context=ctx)
            return {"order_code": inp.order_code, "mode": "fallback_legacy",
                    "fallback_reason": str(exc),
                    "probe_fingerprint": ctx.fingerprint(),
                    "candidates": self._candidate_summary(self.candidates)}
        self.candidates = result["candidates"]
        return {"order_code": inp.order_code, "mode": "pareto",
                "solver": result["solver"], "solves": result["solves"],
                "verified": result["verified"],
                "dominated_eliminated": result["dominated_eliminated"],
                "mrp_eliminated": result["mrp_eliminated"],
                "assumption_version": result["assumption_version"],
                "catalog_fingerprint": result["catalog_fingerprint"],
                "probe_fingerprint": ctx.fingerprint(),
                "candidates": self._candidate_summary(self.candidates)}

    def _compare(self, inp: ProbeIn) -> dict:
        ranked = sorted(self.candidates, key=lambda c: c["rank"])
        return {"order_code": inp.order_code,
                "ranking": [{"strategy": c["strategy"], "score": c["score"],
                             "total_cost": c["total_cost"],
                             "producible_after": c["producible_after"],
                             "fully_covers": c["fully_covers"]}
                            for c in ranked],
                "recommended_strategy": ranked[0]["strategy"] if ranked else None,
                "scoring": "70%满足率+20%成本+10%风险（现有固定权重）"}

    def _persist(self, inp: PersistIn) -> dict:
        order = self._order(inp.order_code)
        if inp.candidate_count != len(self.candidates):
            raise ToolError("VALIDATION_ERROR", "候选数量与生成结果不一致")
        plans = self.generator.persist(
            order, self.candidates,
            created_by=self.persist_meta["created_by"],
            exception_case_id=self.persist_meta.get("exception_case_id"),
            agent_run_id=self.persist_meta.get("agent_run_id"))
        self.persisted_plans = plans
        return {"plan_codes": [p.code for p in plans],
                "status": "DRAFT", "created_by": self.persist_meta["created_by"]}

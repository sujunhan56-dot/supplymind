"""Disposition plan engine (Phase 4 / Day 3).

Generates 2-4 candidate plans for a production order with leaf shortages:
validated substitute, cross-factory transfer, purchase expedite, split
delivery, and a combined plan when single levers cannot close the gap.

Every quantity is computed by deterministic Python from BOM / inventory /
purchase-order rows (via ImpactAnalyzer simulation with extra_available).
Costs use explicit planning assumptions below plus real PO unit prices
where they exist. No LLM is involved in any number.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .engine import EPS, DataIntegrityError, ImpactAnalyzer
from .models import (
    AuditLog, Factory, Inventory, Material, Plan, PlanAction,
    PlanGenerationRecord,
    ProductionOrder,
    PurchaseOrder, Substitute,
)

# --- explicit synthetic planning assumptions (documented in DECISIONS.md) ---
FALLBACK_UNIT_PRICE = {"M002": 3.6}        # CNY/unit when no PO price exists
SUBSTITUTE_SWITCH_COST_RATE = 0.02         # of substitute value: revalidation/handling
TRANSFER_FIXED_COST = 800.0                # CNY per cross-factory shipment
TRANSFER_COST_RATE = 0.08                  # of material value: freight + handling
EXPEDITE_FIXED_COST = 5000.0               # CNY per expedited PO
EXPEDITE_PREMIUM_RATE = 0.25               # of PO value: air freight / overtime
SPLIT_DELAY_PENALTY_PER_VEHICLE_DAY = 1200.0
RISK = {"substitute": 0.30, "transfer": 0.20, "split": 0.60}
LEAD_DAYS = {"substitute": 1, "transfer": 2, "expedite": 0}
# Cost/risk/lead parameters above are synthetic planning assumptions,
# NOT calibrated enterprise rates or probabilities. Version them so
# optimiser output can cite exactly which assumption set produced it.
ASSUMPTION_VERSION = "planning-assumptions-v1"
PLANNING_ASSUMPTIONS = {
    "version": ASSUMPTION_VERSION,
    "substitute_switch_cost_rate": SUBSTITUTE_SWITCH_COST_RATE,
    "transfer_fixed_cost": TRANSFER_FIXED_COST,
    "transfer_cost_rate": TRANSFER_COST_RATE,
    "expedite_fixed_cost": EXPEDITE_FIXED_COST,
    "expedite_premium_rate": EXPEDITE_PREMIUM_RATE,
    "split_delay_penalty_per_vehicle_day": SPLIT_DELAY_PENALTY_PER_VEHICLE_DAY,
    "risk": dict(RISK), "lead_days": dict(LEAD_DAYS),
    "note": "合成规划假设，未经真实企业费率/风险概率校准",
}


class PlanError(ValueError):
    pass


def unit_price(session: Session, material: Material) -> float:
    """Latest open PO price for the material, else documented fallback."""
    po = session.scalar(select(PurchaseOrder).where(
        PurchaseOrder.material_id == material.id,
        PurchaseOrder.status == "open").order_by(PurchaseOrder.id.desc()))
    if po is not None and po.unit_price > 0:
        return po.unit_price
    if material.code in FALLBACK_UNIT_PRICE:
        return FALLBACK_UNIT_PRICE[material.code]
    raise PlanError(f"物料 {material.code} 无采购价格且无规划假设价，无法估算成本")


def _usable(inv: Inventory | None) -> float:
    if inv is None:
        return 0.0
    return max(0.0, inv.on_hand - inv.allocated - inv.safety_stock)


@dataclass
class ProbeContext:
    """Resource-probe results handed to generate() (stage-1 decision agent).

    actions holds the exact action dicts computed by the probe step
    (same private calculators as generate), so candidate quantities,
    costs and constraints are identical to what was probed. Strategies
    confirmed unavailable, or never probed, are not generated.
    """
    shortages: list[dict]
    probed: set[str] = field(default_factory=set)
    unavailable: dict[str, str] = field(default_factory=dict)
    actions: dict[str, list[dict]] = field(default_factory=dict)
    cover_by_material: dict[int, float] = field(default_factory=dict)

    def fingerprint(self) -> str:
        payload = {
            "shortages": [(r["material_id"], round(r["net_shortage"], 6))
                          for r in self.shortages],
            "probed": sorted(self.probed),
            "unavailable": self.unavailable,
            "actions": {k: [(a["action_type"], a["material_id"],
                             round(a["qty"], 6), round(a["cover_qty"], 6),
                             round(a["total_cost"], 6)) for a in v]
                        for k, v in sorted(self.actions.items())},
        }
        return hashlib.sha256(json.dumps(
            payload, sort_keys=True).encode()).hexdigest()


def _action_summary(session, actions):
    mats = {m.id: m.code for m in session.scalars(select(Material))}
    factories = {f.id: f.code for f in session.scalars(select(Factory))}
    return [{
        "action_type": a["action_type"],
        "material_code": mats.get(a["material_id"]),
        "substitute_code": mats.get(a.get("substitute_id")),
        "from_factory_code": factories.get(a.get("from_factory_id")),
        "purchase_order_code": a["detail"].get("po_code"),
        "qty": a["qty"], "cover_qty": a["cover_qty"],
        "total_cost": round(a["total_cost"], 2),
    } for a in actions]


class PlanGenerator:
    def __init__(self, session: Session):
        self.session = session
        self.analyzer = ImpactAnalyzer(session)
        self.materials = self.analyzer.bom.materials

    # ---------- surplus available at other factories ----------
    def donor_surplus(self, material_id: int, exclude_factory_id: int) -> list[dict]:
        """Usable stock at other factories minus what their own open orders
        still need from stock (demand net of on-time inbound). Conservative:
        a transfer may never starve the donor factory's own orders."""
        out = []
        factories = list(self.session.scalars(select(Factory).where(
            Factory.id != exclude_factory_id)))
        for factory in factories:
            inv = self.session.scalar(select(Inventory).where(
                Inventory.factory_id == factory.id,
                Inventory.material_id == material_id))
            usable = _usable(inv)
            if usable <= EPS:
                continue
            own_need = 0.0
            for order in self.session.scalars(select(ProductionOrder).where(
                    ProductionOrder.factory_id == factory.id,
                    ProductionOrder.status.in_(["planned", "released"]))):
                row = next((m for m in self.analyzer.analyze_order(order)["materials"]
                            if m["material_id"] == material_id), None)
                if row:
                    own_need += max(0.0, row["demand"] - row["in_transit_on_time"])
            surplus = max(0.0, usable - own_need)
            if surplus > EPS:
                out.append({"factory": factory, "usable": usable,
                            "own_need": own_need, "surplus": surplus})
        return sorted(out, key=lambda d: -d["surplus"])

    # ---------- individual levers ----------
    def substitute_usable(self, order, substitute_id: int) -> float:
        """Substitute stock usable for switching: on-hand minus allocated
        and safety stock, minus what other open orders at this factory
        still need from stock. This is the shared pool capacity."""
        inv = self.session.scalar(select(Inventory).where(
            Inventory.factory_id == order.factory_id,
            Inventory.material_id == substitute_id))
        usable = _usable(inv)
        for other in self.session.scalars(select(ProductionOrder).where(
                ProductionOrder.factory_id == order.factory_id,
                ProductionOrder.status.in_(["planned", "released"]),
                ProductionOrder.id != order.id)):
            row_o = next((m for m in self.analyzer.analyze_order(other)["materials"]
                          if m["material_id"] == substitute_id), None)
            if row_o:
                usable -= max(0.0, row_o["demand"] - row_o["in_transit_on_time"])
        return max(0.0, usable)

    def _substitute_actions(self, order, shortages) -> list[dict]:
        # Shared-pool allocation: one substitute stock pool may serve
        # several shortage materials / relations, but total consumption
        # never exceeds the pool; one shortage is never covered twice.
        actions = []
        pool_left: dict[int, float] = {}
        need_left = {r["material_id"]: r["net_shortage"] for r in shortages}
        for row in shortages:
            for sub in self.session.scalars(select(Substitute).where(
                    Substitute.material_id == row["material_id"],
                    Substitute.validated.is_(True)).order_by(Substitute.id)):
                if need_left[row["material_id"]] <= EPS:
                    break
                if sub.substitute_id not in pool_left:
                    pool_left[sub.substitute_id] = self.substitute_usable(
                        order, sub.substitute_id)
                usable = pool_left[sub.substitute_id]
                if usable <= EPS or sub.ratio <= 0:
                    continue
                cover = min(need_left[row["material_id"]], usable / sub.ratio)
                qty = cover * sub.ratio
                price = unit_price(self.session, self.materials[sub.substitute_id])
                cost = qty * price * SUBSTITUTE_SWITCH_COST_RATE
                pool_left[sub.substitute_id] -= qty
                need_left[row["material_id"]] -= cover
                actions.append({
                    "action_type": "substitute", "material_id": row["material_id"],
                    "substitute_id": sub.substitute_id, "qty": qty,
                    "cover_qty": cover, "unit_cost": price * SUBSTITUTE_SWITCH_COST_RATE,
                    "total_cost": cost,
                    "detail": {"ratio": sub.ratio, "validated": True,
                               "note": sub.note,
                               "substitute_usable": usable + qty,
                               "pool_consumed_total": qty}})
        return actions

    def _transfer_actions(self, order, shortages, remaining: dict[int, float]) -> list[dict]:
        actions = []
        for row in shortages:
            need = remaining.get(row["material_id"], row["net_shortage"])
            if need <= EPS:
                continue
            for donor in self.donor_surplus(row["material_id"], order.factory_id):
                if need <= EPS:
                    break
                qty = min(need, donor["surplus"])
                price = unit_price(self.session, self.materials[row["material_id"]])
                cost = TRANSFER_FIXED_COST + qty * price * TRANSFER_COST_RATE
                actions.append({
                    "action_type": "transfer", "material_id": row["material_id"],
                    "from_factory_id": donor["factory"].id,
                    "to_factory_id": order.factory_id, "qty": qty,
                    "cover_qty": qty,
                    "unit_cost": price * TRANSFER_COST_RATE,
                    "total_cost": cost,
                    "detail": {"donor_usable": donor["usable"],
                               "donor_own_need": donor["own_need"],
                               "donor_surplus": donor["surplus"],
                               "fixed_cost": TRANSFER_FIXED_COST}})
                need -= qty
        return actions

    def late_purchase_orders(self, order, material_id: int):
        return sorted(
            [po for po in self.session.scalars(select(PurchaseOrder).where(
                PurchaseOrder.factory_id == order.factory_id,
                PurchaseOrder.material_id == material_id,
                PurchaseOrder.status == "open")) if po.eta > order.due_date],
            key=lambda p: p.eta)

    def _expedite_actions(self, order, shortages) -> list[dict]:
        # Whole-PO semantics (stage 2A): execution moves the entire PO
        # ETA to the due date, so cover/cost are the whole PO quantity,
        # never a partial slice. Cover may exceed the shortage; the
        # surplus is simply inbound stock.
        actions = []
        for row in shortages:
            need = row["net_shortage"]
            for po in self.late_purchase_orders(order, row["material_id"]):
                if need <= EPS:
                    break
                qty = po.qty
                cost = EXPEDITE_FIXED_COST + qty * po.unit_price * EXPEDITE_PREMIUM_RATE
                actions.append({
                    "action_type": "expedite", "material_id": row["material_id"],
                    "purchase_order_id": po.id, "qty": qty, "cover_qty": qty,
                    "unit_cost": po.unit_price * EXPEDITE_PREMIUM_RATE,
                    "total_cost": cost,
                    "detail": {"po_code": po.code, "po_qty": po.qty,
                               "whole_po": True,
                               "eta_before": po.eta.isoformat(),
                               "eta_after": order.due_date.isoformat(),
                               "supplier_reliability": po.supplier.reliability,
                               "fixed_cost": EXPEDITE_FIXED_COST}})
                need -= qty
        return actions

    def _split_action(self, order, baseline, producible_after=None) -> dict | None:
        """Split-delivery action for the residual after resource actions.

        producible_after defaults to the baseline (legacy split-only
        plan); optimised candidates pass their MRP-verified producible
        quantity so split combines with resource actions (stage 2A).
        """
        deliver_now = (baseline["producible_qty"]
                       if producible_after is None else producible_after)
        remainder = order.qty - deliver_now
        if remainder <= EPS:
            return None
        # Remainder waits for the latest late PO among leaf shortages.
        late_etas = []
        for row in baseline["materials"]:
            if row["is_leaf"] and row["net_shortage"] > EPS:
                for po in self.session.scalars(select(PurchaseOrder).where(
                        PurchaseOrder.factory_id == order.factory_id,
                        PurchaseOrder.material_id == row["material_id"],
                        PurchaseOrder.status == "open")):
                    if po.eta > order.due_date:
                        late_etas.append(po.eta)
        ready = max(late_etas) if late_etas else order.due_date + dt.timedelta(days=7)
        delay_days = max(0, (ready - order.due_date).days)
        cost = remainder * delay_days * SPLIT_DELAY_PENALTY_PER_VEHICLE_DAY
        return {"action_type": "split", "material_id": order.product_id,
                "qty": remainder, "cover_qty": 0.0,
                "unit_cost": delay_days * SPLIT_DELAY_PENALTY_PER_VEHICLE_DAY,
                "total_cost": cost,
                "detail": {"deliver_now": deliver_now,
                           "deliver_later": remainder,
                           "later_due_date": ready.isoformat(),
                           "delay_days": delay_days}}

    # ---------- assembly + scoring ----------
    def _score(self, order, producible_after, total_cost, risk) -> float:
        """Explicit rule: 70% fulfilment, 20% cost, 10% risk (see DECISIONS)."""
        fulfilment = producible_after / order.qty if order.qty else 0.0
        cost_cap = max(1.0, order.qty * 5000.0)
        cost_term = 1.0 - min(total_cost / cost_cap, 1.0)
        return round(70 * fulfilment + 20 * cost_term + 10 * (1 - risk), 2)

    def _build(self, order, baseline, strategy, title, actions) -> dict | None:
        if not actions:
            return None
        extra: dict[int, float] = {}
        for a in actions:
            if a["cover_qty"] > EPS:
                extra[a["material_id"]] = extra.get(a["material_id"], 0.0) + a["cover_qty"]
        simulated = self.analyzer.analyze_order(order, extra_available=extra)
        total_cost = sum(a["total_cost"] for a in actions)
        risks = []
        for a in actions:
            if a["action_type"] == "expedite":
                risks.append(1.0 - a["detail"].get("supplier_reliability", 0.8))
            else:
                risks.append(RISK[a["action_type"]])
        risk = max(risks) if risks else 0.0
        lead = max([LEAD_DAYS.get(a["action_type"], a["detail"].get("delay_days", 0))
                    for a in actions] or [0])
        remaining = {m["code"]: m["net_shortage"] for m in simulated["materials"]
                     if m["is_leaf"] and m["net_shortage"] > EPS}
        return {
            "strategy": strategy, "title": title, "actions": actions,
            "planned_qty": order.qty,
            "producible_before": baseline["producible_qty"],
            "producible_after": simulated["producible_qty"],
            "total_cost": round(total_cost, 2), "risk_score": round(risk, 3),
            "lead_time_impact_days": int(lead),
            "score": self._score(order, simulated["producible_qty"], total_cost, risk),
            "remaining_leaf_shortages": remaining,
            "fully_covers": simulated["producible_qty"] >= order.qty - EPS,
        }

    def attach_residual_split(self, order, baseline, candidate: dict) -> dict:
        """Return candidate plus a residual split action when MRP-verified
        producible quantity still falls short of the planned quantity."""
        if candidate["producible_after"] >= order.qty - EPS:
            return candidate
        if any(a["action_type"] == "split" for a in candidate["actions"]):
            return candidate
        split = self._split_action(order, baseline,
                                   candidate["producible_after"])
        if split is None:
            return candidate
        merged = self._build(order, baseline, candidate["strategy"],
                             candidate["title"],
                             candidate["actions"] + [split])
        for key in ("detail_extra", "optimizer"):
            if key in candidate:
                merged[key] = candidate[key]
        return merged

    # ---------- read-only resource probes (decision agent stage 1) ----------
    def shortages_for(self, order):
        baseline = self.analyzer.analyze_order(order)
        shortages = [m for m in baseline["materials"]
                     if m["is_leaf"] and m["net_shortage"] > EPS]
        return baseline, shortages

    def probe_substitutes(self, order, shortages):
        actions = self._substitute_actions(order, shortages)
        cover: dict[int, float] = {}
        for a in actions:
            cover[a["material_id"]] = cover.get(a["material_id"], 0.0) + a["cover_qty"]
        rows = _action_summary(self.session, actions)
        unvalidated = []
        for row in shortages:
            for sub in self.session.scalars(select(Substitute).where(
                    Substitute.material_id == row["material_id"],
                    Substitute.validated.is_(False))):
                unvalidated.append({
                    "material_code": row["code"],
                    "substitute_code": self.materials[sub.substitute_id].code,
                    "validated": False,
                    "rejection_reason": "替代关系未验证，禁止自动切换"})
        return {"strategy": "substitute", "available": bool(actions),
                "actions": actions, "rows": rows, "cover_by_material": cover,
                "rejected": unvalidated,
                "rejection_reason": None if actions else
                "无已验证替代料可用库存（或可用量扣除其他订单需求后为零）"}

    def probe_transfers(self, order, shortages, remaining=None):
        full = {m["material_id"]: m["net_shortage"] for m in shortages}
        actions = self._transfer_actions(order, shortages, remaining or full)
        cover: dict[int, float] = {}
        for a in actions:
            cover[a["material_id"]] = cover.get(a["material_id"], 0.0) + a["cover_qty"]
        return {"strategy": "transfer", "available": bool(actions),
                "actions": actions, "rows": _action_summary(self.session, actions),
                "cover_by_material": cover,
                "rejection_reason": None if actions else
                "其他工厂扣除自身订单需求后无可调拨盈余"}

    def probe_expedites(self, order, shortages):
        actions = self._expedite_actions(order, shortages)
        cover: dict[int, float] = {}
        for a in actions:
            cover[a["material_id"]] = cover.get(a["material_id"], 0.0) + a["cover_qty"]
        return {"strategy": "expedite", "available": bool(actions),
                "actions": actions, "rows": _action_summary(self.session, actions),
                "cover_by_material": cover,
                "rejection_reason": None if actions else
                "本工厂无逾期 open 采购单可加急"}

    def generate(self, order: ProductionOrder,
                 probe_context: ProbeContext | None = None) -> list[dict]:
        """Candidate plans ranked by the explicit scoring rule. Read-only.

        Without probe_context: legacy behaviour, all fixed strategies.
        With probe_context (decision agent): only probed-and-available
        resource strategies are built, from the exact probed actions;
        confirmed-unavailable or unprobed resources never reappear.
        Strategy space stays the existing fixed set (no search/optimiser).
        """
        baseline, shortages = self.shortages_for(order)
        if not shortages:
            return []
        if probe_context is not None:
            probed_short = {(r["material_id"], round(r["net_shortage"], 6))
                            for r in probe_context.shortages}
            now_short = {(r["material_id"], round(r["net_shortage"], 6))
                         for r in shortages}
            if probed_short != now_short:
                raise PlanError("探查缺口快照与当前数据不一致，拒绝生成方案")
        plans = []
        titles = {"substitute": "合法替代料切换", "transfer": "跨工厂库存调拨",
                  "expedite": "采购加急"}
        if probe_context is None:
            sub_actions = self._substitute_actions(order, shortages)
            transfer_actions = self._transfer_actions(
                order, shortages,
                {m["material_id"]: m["net_shortage"] for m in shortages})
            expedite_actions = self._expedite_actions(order, shortages)
            allowed = {"substitute", "transfer", "expedite", "split", "combined"}
        else:
            sub_actions = probe_context.actions.get("substitute", [])
            transfer_actions = probe_context.actions.get("transfer", [])
            expedite_actions = probe_context.actions.get("expedite", [])
            allowed = set()
            for strat in ("substitute", "transfer", "expedite"):
                if strat in probe_context.probed and strat not in probe_context.unavailable:
                    allowed.add(strat)
            allowed.add("split")
            if {"substitute", "transfer"} <= allowed:
                allowed.add("combined")
        if "substitute" in allowed:
            plans.append(self._build(order, baseline, "substitute",
                                     titles["substitute"], sub_actions))
        if "transfer" in allowed:
            plans.append(self._build(order, baseline, "transfer",
                                     titles["transfer"], transfer_actions))
        if "expedite" in allowed:
            plans.append(self._build(order, baseline, "expedite",
                                     titles["expedite"], expedite_actions))
        if "split" in allowed:
            split = self._split_action(order, baseline)
            plans.append(self._build(order, baseline, "split",
                                     "拆分订单交付", [split] if split else []))
        if "combined" in allowed and sub_actions:
            covered: dict[int, float] = {}
            for a in sub_actions:
                covered[a["material_id"]] = covered.get(a["material_id"], 0.0) + a["cover_qty"]
            remaining = {m["material_id"]: max(
                0.0, m["net_shortage"] - covered.get(m["material_id"], 0.0))
                for m in shortages}
            if probe_context is None:
                combo_transfer = self._transfer_actions(order, shortages, remaining)
            else:
                # Reuse probed transfer actions, capped at remaining need,
                # so quantities/costs stay consistent with the probe.
                combo_transfer = []
                need = dict(remaining)
                for a in transfer_actions:
                    mid = a["material_id"]
                    if need.get(mid, 0.0) <= EPS:
                        continue
                    qty = min(a["qty"], need[mid])
                    if qty <= EPS:
                        continue
                    b = dict(a)
                    if qty < a["qty"]:
                        price = unit_price(self.session, self.materials[mid])
                        b["qty"] = qty
                        b["cover_qty"] = qty
                        b["total_cost"] = TRANSFER_FIXED_COST + qty * price * TRANSFER_COST_RATE
                    combo_transfer.append(b)
                    need[mid] -= qty
            combined = sub_actions + combo_transfer
            if combo_transfer:
                plans.append(self._build(order, baseline, "combined",
                                         "替代料 + 跨厂调拨组合", combined))
        ranked = [p for p in plans if p is not None]
        ranked.sort(key=lambda p: (-p["score"], p["total_cost"]))
        for i, plan in enumerate(ranked, 1):
            plan["rank"] = i
            plan["recommended"] = i == 1
        return ranked

    def persist(self, order: ProductionOrder, candidates: list[dict],
                created_by: str = "planner",
                exception_case_id: int | None = None,
                agent_run_id: int | None = None,
                commit: bool = True) -> list[Plan]:
        """Persist candidates as DRAFT plans (no inventory is touched)."""
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d%H%M%S%f")
        plans = []
        for i, cand in enumerate(candidates, 1):
            plan = Plan(
                code=f"PLN-{order.code}-{stamp}-{i}", order_id=order.id,
                strategy=cand["strategy"], title=cand["title"], status="DRAFT",
                planned_qty=cand["planned_qty"],
                producible_before=cand["producible_before"],
                producible_after=cand["producible_after"],
                total_cost=cand["total_cost"], risk_score=cand["risk_score"],
                lead_time_impact_days=cand["lead_time_impact_days"],
                score=cand["score"], created_by=created_by,
                exception_case_id=exception_case_id,
                agent_run_id=agent_run_id,
                detail=json.dumps({
                    "remaining_leaf_shortages": cand["remaining_leaf_shortages"],
                    "fully_covers": cand["fully_covers"], "rank": cand["rank"],
                    **cand.get("detail_extra", {}),
                }, ensure_ascii=False))
            self.session.add(plan)
            self.session.flush()
            for seq, a in enumerate(cand["actions"], 1):
                self.session.add(PlanAction(
                    plan_id=plan.id, seq=seq, action_type=a["action_type"],
                    material_id=a["material_id"],
                    substitute_id=a.get("substitute_id"),
                    from_factory_id=a.get("from_factory_id"),
                    to_factory_id=a.get("to_factory_id"),
                    purchase_order_id=a.get("purchase_order_id"),
                    qty=a["qty"], cover_qty=a["cover_qty"],
                    unit_cost=a["unit_cost"], total_cost=a["total_cost"],
                    detail=json.dumps(a["detail"], ensure_ascii=False)))
            plans.append(plan)
        if commit:
            self.session.commit()
        else:
            self.session.flush()
        return plans

def generate_and_persist_idempotent(
        session: Session, order: ProductionOrder, *, created_by: str,
        idempotency_key: str | None, scope: str,
        exception_case_id: int | None = None) -> tuple[list[Plan], bool]:
    """Generate + persist drafts once per idempotency key (stage D-2).

    Returns (plans, replayed). Without a key this is the legacy
    generate+persist. With a key, the PlanGenerationRecord row and the
    draft plans commit in one transaction; a replay (including a lost
    response retried by the caller, or a concurrent duplicate losing
    the unique-key race) returns the original plans and creates none.
    Key reuse for another scope/order/creator raises PlanError.
    """
    key = (idempotency_key or "").strip()
    generator = PlanGenerator(session)
    if not key:
        candidates = generator.generate(order)
        plans = (generator.persist(order, candidates, created_by=created_by,
                                   exception_case_id=exception_case_id)
                 if candidates else [])
        return plans, False

    def _replay(record: PlanGenerationRecord) -> list[Plan]:
        if (record.scope != scope or record.order_id != order.id
                or record.created_by != created_by
                or (record.exception_case_id is not None
                    and record.exception_case_id
                    != (exception_case_id
                        if exception_case_id is not None else -1))):
            raise PlanError("幂等键已被其他方案生成请求使用")
        ids = json.loads(record.plan_ids or "[]")
        by_id = {p.id: p for p in session.scalars(
            select(Plan).where(Plan.id.in_(ids)))} if ids else {}
        return [by_id[i] for i in ids if i in by_id]

    existing = session.scalar(select(PlanGenerationRecord).where(
        PlanGenerationRecord.idempotency_key == key))
    if existing is not None:
        return _replay(existing), True
    candidates = generator.generate(order)
    plans = (generator.persist(order, candidates, created_by=created_by,
                               exception_case_id=exception_case_id,
                               commit=False) if candidates else [])
    session.add(PlanGenerationRecord(
        idempotency_key=key, scope=scope, order_id=order.id,
        created_by=created_by,
        exception_case_id=(exception_case_id
                           if exception_case_id is not None else -1),
        plan_ids=json.dumps([p.id for p in plans])))
    try:
        session.commit()
    except IntegrityError:
        # Concurrent duplicate won the unique-key race: discard our
        # uncommitted drafts and replay the winner's batch.
        session.rollback()
        winner = session.scalar(select(PlanGenerationRecord).where(
            PlanGenerationRecord.idempotency_key == key))
        if winner is None:
            raise
        return _replay(winner), True
    return plans, False


def plan_to_dict(session: Session, plan: Plan) -> dict:
    materials = {m.id: m for m in session.scalars(select(Material))}
    factories = {f.id: f for f in session.scalars(select(Factory))}
    purchase_orders = {p.id: p.code for p in session.scalars(select(PurchaseOrder))}
    actions = []
    for a in session.scalars(select(PlanAction).where(
            PlanAction.plan_id == plan.id).order_by(PlanAction.seq)):
        mat = materials.get(a.material_id)
        sub = materials.get(a.substitute_id) if a.substitute_id else None
        src = factories.get(a.from_factory_id) if a.from_factory_id else None
        dst = factories.get(a.to_factory_id) if a.to_factory_id else None
        actions.append({
            "seq": a.seq, "action_type": a.action_type,
            "material": mat.code if mat else None,
            "material_name": mat.name if mat else None,
            "unit": mat.unit if mat else None,
            "substitute": sub.code if sub else None,
            "substitute_name": sub.name if sub else None,
            "from_factory": src.code if src else None,
            "from_factory_name": src.name if src else None,
            "to_factory": dst.code if dst else None,
            "to_factory_name": dst.name if dst else None,
            "purchase_order_id": a.purchase_order_id,
            "purchase_order_code": purchase_orders.get(a.purchase_order_id),
            "qty": a.qty, "cover_qty": a.cover_qty,
            "unit_cost": a.unit_cost, "total_cost": a.total_cost,
            "detail": json.loads(a.detail or "{}")})
    # Current, read-only impact summary for confirmation dialogs: values
    # are read from live inventory / PO / order rows at serialization time,
    # so execute and rollback dialogs show real current state, not the
    # stale figures captured when the plan was generated.
    order = plan.order
    inventories = {(i.factory_id, i.material_id): i
                   for i in session.scalars(select(Inventory))}
    po_rows = {p.id: p for p in session.scalars(select(PurchaseOrder))}
    impact = []
    for a in actions:
        qty = a["qty"]
        if a["action_type"] == "substitute":
            inv = inventories.get((order.factory_id,
                                   next((m.id for m in materials.values()
                                         if m.code == a["substitute"]), None))) if order else None
            impact.append({"action_type": "substitute",
                           "label": f"预留替代料 {a['substitute']} {a['substitute_name'] or ''}",
                           "current": f"已分配 {inv.allocated if inv else 0:g} {a['unit'] or ''}",
                           "execute_effect": f"已分配增加 {qty:g} 至 {(inv.allocated if inv else 0) + qty:g}",
                           "rollback_effect": f"已分配减少 {qty:g} 至 {(inv.allocated if inv else 0) - qty:g}"})
        elif a["action_type"] == "transfer":
            src_id = next((f.id for f in factories.values()
                           if f.code == a["from_factory"]), None)
            dst_id = next((f.id for f in factories.values()
                           if f.code == a["to_factory"]), None)
            mat_id = next((m.id for m in materials.values()
                           if m.code == a["material"]), None)
            src_inv = inventories.get((src_id, mat_id))
            dst_inv = inventories.get((dst_id, mat_id))
            src_on = src_inv.on_hand if src_inv else 0
            dst_on = dst_inv.on_hand if dst_inv else 0
            impact.append({"action_type": "transfer",
                           "label": f"调拨 {a['material']} {a['material_name'] or ''} {qty:g} {a['unit'] or ''}（{a['from_factory_name'] or a['from_factory']} → {a['to_factory_name'] or a['to_factory']}）",
                           "current": f"调出厂库存 {src_on:g}，调入厂库存 {dst_on:g}",
                           "execute_effect": f"调出厂 {src_on:g} → {src_on - qty:g}，调入厂 {dst_on:g} → {dst_on + qty:g}",
                           "rollback_effect": f"调出厂 {src_on:g} → {src_on + qty:g}，调入厂 {dst_on:g} → {dst_on - qty:g}"})
        elif a["action_type"] == "expedite":
            po = po_rows.get(a["purchase_order_id"])
            eta = po.eta.isoformat() if po else "-"
            due = order.due_date.isoformat() if order else "-"
            impact.append({"action_type": "expedite",
                           "label": f"采购加急 {a['purchase_order_code'] or ''} {a['material']} {a['material_name'] or ''}",
                           "current": f"采购单预计到货 {eta}，订单交付日期 {due}",
                           "execute_effect": f"预计到货提前至 {due}",
                           "rollback_effect": "预计到货恢复至执行前日期（以执行快照为准）"})
        elif a["action_type"] == "split":
            oq = order.qty if order else 0
            impact.append({"action_type": "split",
                           "label": f"拆分交付 {qty:g} 台延期 {a['detail'].get('delay_days', 0)} 天",
                           "current": f"订单 {order.code if order else '-'} 当前数量 {oq:g} 台",
                           "execute_effect": f"原订单 {oq:g} → {oq - qty:g} 台，新建拆分订单 {order.code if order else ''}-B {qty:g} 台",
                           "rollback_effect": f"删除拆分订单，原订单恢复至 {oq + qty:g} 台"})
        else:
            impact.append({"action_type": a["action_type"],
                           "label": f"{a['action_type']} {a['material'] or ''} {qty:g}",
                           "current": "-", "execute_effect": "-",
                           "rollback_effect": "-"})
    history = [{"actor": r.actor, "action": r.action, "detail": r.detail,
                "created_at": r.created_at.isoformat()}
               for r in session.scalars(select(AuditLog).where(
                   AuditLog.entity == f"plan:{plan.code}")
                   .order_by(AuditLog.id))]
    return {
        "id": plan.id, "code": plan.code, "strategy": plan.strategy,
        "title": plan.title, "status": plan.status, "version": plan.version,
        "order_id": plan.order_id,
        "order_code": plan.order.code if plan.order else None,
        "factory_code": plan.order.factory.code if plan.order else None,
        "factory_name": plan.order.factory.name if plan.order else None,
        "planned_qty": plan.planned_qty,
        "producible_before": plan.producible_before,
        "producible_after": plan.producible_after,
        "total_cost": plan.total_cost, "risk_score": plan.risk_score,
        "lead_time_impact_days": plan.lead_time_impact_days,
        "score": plan.score, "created_by": plan.created_by,
        "approved_by": plan.approved_by,
        "detail": json.loads(plan.detail or "{}"), "actions": actions,
        "impact_summary": impact, "history": history}

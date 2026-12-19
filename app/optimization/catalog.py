"""Resource-arc catalog (stage 2A).

An arc is one way to cover a leaf shortage: a validated substitute
relation, a donor-factory surplus, or one whole late purchase order.
The catalog reuses PlanGenerator's calculators (substitute pool,
donor surplus, late POs, unit prices) — no MRP formula is duplicated.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from sqlalchemy import select

from ..engine import EPS
from ..models import Substitute
from ..plans import (ASSUMPTION_VERSION, EXPEDITE_FIXED_COST,
                     EXPEDITE_PREMIUM_RATE, LEAD_DAYS, RISK,
                     SUBSTITUTE_SWITCH_COST_RATE, TRANSFER_COST_RATE,
                     TRANSFER_FIXED_COST, PlanGenerator, unit_price)


@dataclass
class ResourceArc:
    arc_id: str
    kind: str                      # substitute | transfer | expedite
    material_id: int               # shortage material covered
    material_code: str
    capacity_cover: float          # max cover in target-material units
    unit_var_cost: float           # CNY per unit of cover
    fixed_cost: float
    lead_days: int
    risk: float                    # planning assumption, not a probability
    ratio: float = 1.0             # substitute consumption per cover unit
    pool_key: str | None = None    # shared substitute stock pool
    pool_capacity: float | None = None
    whole: bool = False            # expedite: enable = whole PO
    template: dict = field(default_factory=dict)  # action identity fields

    def cost_for(self, cover: float) -> float:
        if cover <= EPS:
            return 0.0
        return self.fixed_cost + cover * self.unit_var_cost

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in (
            "arc_id", "kind", "material_code", "capacity_cover",
            "unit_var_cost", "fixed_cost", "lead_days", "risk", "ratio",
            "pool_key", "pool_capacity", "whole")}


@dataclass
class ArcCatalog:
    order_code: str
    shortages: list[dict]
    arcs: list[ResourceArc]
    pools: dict[str, float]
    price_snapshot: dict[str, float]
    assumption_version: str = ASSUMPTION_VERSION

    @property
    def demands(self) -> dict[int, float]:
        return {r["material_id"]: r["net_shortage"] for r in self.shortages}

    def fingerprint(self) -> str:
        payload = {
            "order": self.order_code,
            "demands": {str(k): round(v, 6) for k, v in self.demands.items()},
            "arcs": [a.to_dict() for a in self.arcs],
            "pools": self.pools, "prices": self.price_snapshot,
            "assumptions": self.assumption_version,
        }
        return hashlib.sha256(json.dumps(
            payload, sort_keys=True, default=str).encode()).hexdigest()


def build_catalog(generator: PlanGenerator, order, shortages) -> ArcCatalog:
    session = generator.session
    arcs: list[ResourceArc] = []
    pools: dict[str, float] = {}
    prices: dict[str, float] = {}

    def price(material_id: int) -> float:
        mat = generator.materials[material_id]
        if mat.code not in prices:
            prices[mat.code] = unit_price(session, mat)
        return prices[mat.code]

    for row in shortages:
        mid, code = row["material_id"], row["code"]
        # Substitute arcs: one per validated relation, shared pool.
        for sub in session.scalars(select(Substitute).where(
                Substitute.material_id == mid,
                Substitute.validated.is_(True)).order_by(Substitute.id)):
            usable = generator.substitute_usable(order, sub.substitute_id)
            if usable <= EPS or sub.ratio <= 0:
                continue
            sub_mat = generator.materials[sub.substitute_id]
            pool_key = f"substitute:{sub_mat.code}"
            pools[pool_key] = usable
            arcs.append(ResourceArc(
                arc_id=f"sub:{code}->{sub_mat.code}", kind="substitute",
                material_id=mid, material_code=code,
                capacity_cover=usable / sub.ratio,
                unit_var_cost=price(sub.substitute_id)
                * SUBSTITUTE_SWITCH_COST_RATE * sub.ratio,
                fixed_cost=0.0, lead_days=LEAD_DAYS["substitute"],
                risk=RISK["substitute"], ratio=sub.ratio,
                pool_key=pool_key, pool_capacity=usable,
                template={"substitute_id": sub.substitute_id,
                          "substitute_code": sub_mat.code,
                          "unit_price": price(sub.substitute_id),
                          "note": sub.note}))
        # Transfer arcs: one per donor factory, capacity = surplus.
        for donor in generator.donor_surplus(mid, order.factory_id):
            arcs.append(ResourceArc(
                arc_id=f"transfer:{code}@{donor['factory'].code}",
                kind="transfer", material_id=mid, material_code=code,
                capacity_cover=donor["surplus"],
                unit_var_cost=price(mid) * TRANSFER_COST_RATE,
                fixed_cost=TRANSFER_FIXED_COST,
                lead_days=LEAD_DAYS["transfer"], risk=RISK["transfer"],
                template={"from_factory_id": donor["factory"].id,
                          "from_factory_code": donor["factory"].code,
                          "to_factory_id": order.factory_id,
                          "donor_usable": donor["usable"],
                          "donor_own_need": donor["own_need"],
                          "donor_surplus": donor["surplus"],
                          "unit_price": price(mid)}))
        # Expedite arcs: one per late PO, whole-PO enablement.
        for po in generator.late_purchase_orders(order, mid):
            prices.setdefault(code, po.unit_price)
            arcs.append(ResourceArc(
                arc_id=f"expedite:{code}@{po.code}", kind="expedite",
                material_id=mid, material_code=code,
                capacity_cover=po.qty,
                unit_var_cost=po.unit_price * EXPEDITE_PREMIUM_RATE,
                fixed_cost=EXPEDITE_FIXED_COST,
                lead_days=LEAD_DAYS["expedite"],
                risk=round(1.0 - po.supplier.reliability, 6), whole=True,
                template={"purchase_order_id": po.id, "po_code": po.code,
                          "po_qty": po.qty, "unit_price": po.unit_price,
                          "eta_before": po.eta.isoformat(),
                          "eta_after": order.due_date.isoformat(),
                          "supplier_reliability": po.supplier.reliability}))
    return ArcCatalog(order_code=order.code, shortages=shortages,
                      arcs=arcs, pools=pools, price_snapshot=prices)

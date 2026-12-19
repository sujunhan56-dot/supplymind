"""Supply-chain impact analysis engine (Phase 3 core).

Deterministic quantity math only. Every number in a result traces back to
BOM / inventory / purchase-order rows; the engine never invents quantities.

MRP netting semantics for order analysis:
  demand for a material is first offset by usable stock
  (on_hand - allocated - safety_stock, floored at 0) and by in-transit
  purchase orders arriving on or before the order due date. Only the
  remaining net demand of a semi-finished material explodes into its
  children. Leaf net demand is the net shortage.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict, deque
from dataclasses import dataclass, field

import networkx as nx
from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import (
    BomItem, Inventory, Material, ProductionOrder, PurchaseOrder, Substitute,
)

EPS = 1e-9


class CycleError(ValueError):
    """BOM contains a cycle; calculation is refused."""

    def __init__(self, cycle: list[str]):
        self.cycle = cycle
        super().__init__("BOM 环状依赖: " + " -> ".join(cycle))


class DataIntegrityError(ValueError):
    pass


@dataclass
class Requirement:
    material_id: int
    code: str
    name: str
    kind: str
    unit: str
    gross_qty: float
    level: int
    paths: list[str] = field(default_factory=list)


class BomEngine:
    def __init__(self, session: Session):
        self.session = session
        self.materials: dict[int, Material] = {
            m.id: m for m in session.scalars(select(Material))}
        self.children: dict[int, list[BomItem]] = defaultdict(list)
        for item in session.scalars(select(BomItem)):
            self.children[item.parent_id].append(item)

    # ---------- graph / cycle ----------
    def graph(self) -> nx.DiGraph:
        g = nx.DiGraph()
        for parent_id, items in self.children.items():
            for it in items:
                g.add_edge(parent_id, it.child_id)
        return g

    def find_cycle(self) -> list[str] | None:
        """Return one cycle as material codes (first == last), or None."""
        g = self.graph()
        try:
            cycle_edges = nx.find_cycle(g)
        except nx.NetworkXNoCycle:
            return None
        codes = [self.materials[a].code for a, _ in cycle_edges]
        codes.append(codes[0])
        return codes

    def assert_acyclic(self) -> None:
        cycle = self.find_cycle()
        if cycle:
            raise CycleError(cycle)

    # ---------- gross explosion ----------
    def expand(self, product_id: int, qty: float) -> list[Requirement]:
        """Full multi-level gross requirements (no inventory netting)."""
        if qty < 0:
            raise DataIntegrityError("数量不能为负")
        self.assert_acyclic()
        if product_id not in self.materials:
            raise DataIntegrityError(f"物料不存在: id={product_id}")
        reqs: dict[int, Requirement] = {}
        # BFS by level so shared components aggregate across parents.
        queue: deque[tuple[int, float, int, str]] = deque(
            [(product_id, qty, 0, self.materials[product_id].code)])
        while queue:
            parent_id, parent_qty, level, path = queue.popleft()
            for item in self.children.get(parent_id, []):
                child = self.materials.get(item.child_id)
                if child is None:
                    raise DataIntegrityError(
                        f"BOM 断链: parent={self.materials[parent_id].code} child_id={item.child_id}")
                if item.unit != child.unit:
                    raise DataIntegrityError(
                        f"单位不一致: {child.code} BOM单位={item.unit} 物料单位={child.unit}")
                if item.qty_per <= 0:
                    raise DataIntegrityError(f"BOM 用量必须为正: {child.code} qty_per={item.qty_per}")
                need = parent_qty * item.qty_per * (1 + item.scrap_rate)
                child_path = f"{path}>{child.code}"
                req = reqs.get(child.id)
                if req is None:
                    req = Requirement(child.id, child.code, child.name, child.kind,
                                      child.unit, 0.0, level + 1, [])
                    reqs[child.id] = req
                req.gross_qty += need
                req.level = min(req.level, level + 1)
                if child_path not in req.paths:
                    req.paths.append(child_path)
                if self.children.get(child.id):
                    queue.append((child.id, need, level + 1, child_path))
        return sorted(reqs.values(), key=lambda r: (r.level, r.code))

    def where_used(self, material_id: int) -> list[str]:
        """All ancestor product codes that (transitively) consume a material."""
        g = self.graph()
        if material_id not in g:
            return []
        return sorted(self.materials[a].code for a in nx.ancestors(g, material_id))


class ImpactAnalyzer:
    def __init__(self, session: Session):
        self.session = session
        self.bom = BomEngine(session)

    def _inventory(self, factory_id: int) -> dict[int, Inventory]:
        return {i.material_id: i for i in self.session.scalars(
            select(Inventory).where(Inventory.factory_id == factory_id))}

    def _in_transit(self, factory_id: int, due: dt.date,
                    eta_shift: dict[int, int] | None = None):
        """Split open POs into arriving on-time (eta<=due) vs late."""
        on_time: dict[int, float] = defaultdict(float)
        late: dict[int, float] = defaultdict(float)
        eta_shift = eta_shift or {}
        for po in self.session.scalars(select(PurchaseOrder).where(
                PurchaseOrder.factory_id == factory_id,
                PurchaseOrder.status == "open")):
            eta = po.eta + dt.timedelta(days=eta_shift.get(po.id, 0))
            (on_time if eta <= due else late)[po.material_id] += po.qty
        return on_time, late

    def analyze_order(self, order: ProductionOrder,
                      eta_shift: dict[int, int] | None = None,
                      extra_available: dict[int, float] | None = None) -> dict:
        """MRP-netted impact of one production order. Read-only.

        extra_available: hypothetical additional usable qty per material_id
        (e.g. a proposed transfer/substitute/expedite action). It only
        simulates feasibility; nothing is persisted.
        """
        self.bom.assert_acyclic()
        inv = self._inventory(order.factory_id)
        on_time, late = self._in_transit(order.factory_id, order.due_date, eta_shift)

        rows: dict[int, dict] = {}
        # Aggregate demand per material level by level (parents before children).
        demand: dict[int, float] = defaultdict(float)
        for item in self.bom.children.get(order.product_id, []):
            demand[item.child_id] += order.qty * item.qty_per * (1 + item.scrap_rate)
        # Process in topological order of the BOM graph.
        topo = list(nx.topological_sort(self.bom.graph())) if self.bom.children else []
        order_index = {mid: i for i, mid in enumerate(topo)}
        pending = sorted(demand, key=lambda m: order_index.get(m, 0))
        seen: set[int] = set()
        while pending:
            material_id = pending.pop(0)
            if material_id in seen:
                # Demand grew after processing (shared component): re-net the delta.
                delta = demand[material_id] - rows[material_id]["demand"]
                if delta <= EPS:
                    continue
                rows[material_id]["demand"] += delta
                extra_short = max(0.0, delta - rows[material_id]["_spare"])
                rows[material_id]["_spare"] = max(0.0, rows[material_id]["_spare"] - delta)
                rows[material_id]["net_shortage"] += extra_short
                self._explode(material_id, extra_short, demand, pending, order_index)
                continue
            seen.add(material_id)
            mat = self.bom.materials[material_id]
            stock = inv.get(material_id)
            on_hand = stock.on_hand if stock else 0.0
            allocated = stock.allocated if stock else 0.0
            safety = stock.safety_stock if stock else 0.0
            usable = max(0.0, on_hand - allocated - safety)
            inbound = on_time.get(material_id, 0.0)
            extra = (extra_available or {}).get(material_id, 0.0)
            if extra < 0:
                raise DataIntegrityError("模拟可用量不能为负")
            available = usable + inbound + extra
            need = demand[material_id]
            shortage = max(0.0, need - available)
            rows[material_id] = {
                "material_id": material_id, "code": mat.code, "name": mat.name,
                "kind": mat.kind, "unit": mat.unit, "demand": need,
                "on_hand": on_hand, "allocated": allocated, "safety_stock": safety,
                "usable_stock": usable, "in_transit_on_time": inbound,
                "in_transit_late": late.get(material_id, 0.0),
                "extra_available": extra,
                "net_shortage": shortage,
                "has_inventory_record": stock is not None,
                "_spare": max(0.0, available - need),
            }
            self._explode(material_id, shortage, demand, pending, order_index)

        materials = []
        for r in rows.values():
            r = {k: v for k, v in r.items() if not k.startswith("_")}
            r["status"] = "shortage" if r["net_shortage"] > EPS else "ok"
            # Semi-finished net_shortage = qty still to produce (exploded to
            # children); only leaf net_shortage is a true material shortage.
            r["is_leaf"] = not self.bom.children.get(r["material_id"])
            materials.append(r)
        materials.sort(key=lambda r: r["code"])
        shortages = [r for r in materials if r["net_shortage"] > EPS]
        producible = self._producible(order, eta_shift, extra_available)
        return {
            "order_code": order.code,
            "factory_id": order.factory_id,
            "line_id": order.line_id,
            "product_code": self.bom.materials[order.product_id].code,
            "planned_qty": order.qty,
            "due_date": order.due_date.isoformat(),
            "producible_qty": producible,
            "at_risk": producible < order.qty - EPS,
            "shortage_materials": [r["code"] for r in shortages],
            "leaf_shortages": [r["code"] for r in shortages if r["is_leaf"]],
            "materials": materials,
        }

    def _explode(self, material_id, net_demand, demand, pending, order_index):
        if net_demand <= EPS:
            return
        for item in self.bom.children.get(material_id, []):
            child = self.bom.materials[item.child_id]
            if item.unit != child.unit:
                raise DataIntegrityError(
                    f"单位不一致: {child.code} BOM单位={item.unit} 物料单位={child.unit}")
            demand[item.child_id] += net_demand * item.qty_per * (1 + item.scrap_rate)
            if item.child_id not in pending:
                pending.append(item.child_id)
        pending.sort(key=lambda m: order_index.get(m, 0))

    def _feasible(self, order: ProductionOrder, qty: float,
                  eta_shift: dict[int, int] | None,
                  extra_available: dict[int, float] | None = None) -> bool:
        probe = ProductionOrder(
            code=order.code, factory_id=order.factory_id, line_id=order.line_id,
            product_id=order.product_id, qty=qty, due_date=order.due_date)
        # Reuse netting without recursion into producible search.
        saved = self._producible
        self._producible = lambda o, s=None, e=None: qty  # noqa: ARG005
        try:
            result = self.analyze_order(probe, eta_shift, extra_available)
        finally:
            self._producible = saved
        leaf_short = [r for r in result["materials"]
                      if r["net_shortage"] > EPS and not self.bom.children.get(r["material_id"])]
        return not leaf_short

    def _producible(self, order: ProductionOrder,
                    eta_shift: dict[int, int] | None = None,
                    extra_available: dict[int, float] | None = None) -> float:
        """Max whole units producible by due date (binary search on netting)."""
        if self._feasible(order, order.qty, eta_shift, extra_available):
            return order.qty
        lo, hi = 0, int(order.qty)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self._feasible(order, mid, eta_shift, extra_available):
                lo = mid
            else:
                hi = mid - 1
        return float(lo)

    def analyze_supplier_delay(self, material_id: int, delay_days: int,
                               supplier_id: int | None = None) -> dict:
        """Shift open POs of a material later; compare affected orders before/after."""
        if delay_days < 0:
            raise DataIntegrityError("延期天数不能为负")
        mat = self.bom.materials.get(material_id)
        if mat is None:
            raise DataIntegrityError(f"物料不存在: id={material_id}")
        pos = [po for po in self.session.scalars(select(PurchaseOrder).where(
            PurchaseOrder.material_id == material_id,
            PurchaseOrder.status == "open"))
            if supplier_id is None or po.supplier_id == supplier_id]
        eta_shift = {po.id: delay_days for po in pos}
        affected_codes = set(self.bom.where_used(material_id))
        orders = [o for o in self.session.scalars(select(ProductionOrder).where(
            ProductionOrder.status.in_(["planned", "released"])))
            if self.bom.materials[o.product_id].code in affected_codes]
        results = []
        for order in orders:
            before = self.analyze_order(order)
            after = self.analyze_order(order, eta_shift)
            results.append({
                "order_code": order.code, "factory_id": order.factory_id,
                "line_id": order.line_id, "planned_qty": order.qty,
                "producible_before": before["producible_qty"],
                "producible_after": after["producible_qty"],
                "shortages_before": before["shortage_materials"],
                "shortages_after": after["shortage_materials"],
                "newly_at_risk": after["at_risk"] and not before["at_risk"],
            })
        return {
            "material_code": mat.code, "delay_days": delay_days,
            "shifted_purchase_orders": [po.code for po in pos],
            "affected_orders": results,
        }

    def integrity_check(self) -> list[dict]:
        """Data-quality issues that must be explicit, never silently ignored."""
        issues: list[dict] = []
        cycle = self.bom.find_cycle()
        if cycle:
            issues.append({"type": "bom_cycle", "detail": " -> ".join(cycle)})
        for parent_id, items in self.bom.children.items():
            for item in items:
                child = self.bom.materials.get(item.child_id)
                if child is None:
                    issues.append({"type": "bom_broken_link",
                                   "detail": f"parent_id={parent_id} child_id={item.child_id}"})
                    continue
                if item.unit != child.unit:
                    issues.append({"type": "unit_mismatch",
                                   "detail": f"{child.code}: BOM {item.unit} != 物料 {child.unit}"})
                if item.qty_per <= 0:
                    issues.append({"type": "invalid_qty_per",
                                   "detail": f"{child.code}: qty_per={item.qty_per}"})
        for inv in self.session.scalars(select(Inventory)):
            mat = self.bom.materials.get(inv.material_id)
            if mat and inv.unit != mat.unit:
                issues.append({"type": "unit_mismatch",
                               "detail": f"库存 {mat.code}: {inv.unit} != {mat.unit}"})
            if inv.on_hand < 0 or inv.allocated < 0 or inv.safety_stock < 0:
                issues.append({"type": "negative_inventory",
                               "detail": f"material_id={inv.material_id} factory_id={inv.factory_id}"})
            if inv.allocated > inv.on_hand:
                issues.append({"type": "over_allocated",
                               "detail": f"material_id={inv.material_id} factory_id={inv.factory_id}"})
        for sub in self.session.scalars(select(Substitute)):
            if not sub.validated:
                issues.append({"type": "unvalidated_substitute",
                               "detail": f"{sub.material.code} -> {sub.substitute.code} 未验证，禁止自动使用"})
        return issues

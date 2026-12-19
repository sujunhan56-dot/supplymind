"""Phase 3 engine tests: quantities are hand-computed from the seed data."""
import datetime as dt

import pytest
from sqlalchemy import select

from app.engine import BomEngine, CycleError, DataIntegrityError, ImpactAnalyzer
from app.models import BomItem, Inventory, Material, ProductionOrder


def mat(session, code):
    return session.scalar(select(Material).where(Material.code == code))


def order(session, code):
    return session.scalar(select(ProductionOrder).where(ProductionOrder.code == code))


def test_expand_multilevel_gross(session):
    reqs = {r.code: r for r in BomEngine(session).expand(mat(session, "EV-X1").id, 1)}
    assert reqs["M100"].gross_qty == 1
    assert reqs["M110"].gross_qty == 8
    # 8 modules * 96 cells * 1.02 scrap
    assert reqs["M001"].gross_qty == pytest.approx(8 * 96 * 1.02)
    assert reqs["M210"].gross_qty == pytest.approx(2.4)  # kg
    assert reqs["M500"].gross_qty == pytest.approx(4 * 1.01)
    assert reqs["M001"].level == 3
    assert reqs["M001"].paths == ["EV-X1>M100>M110>M001"]


def test_expand_scales_linearly(session):
    one = {r.code: r.gross_qty for r in BomEngine(session).expand(mat(session, "EV-X1").id, 1)}
    ten = {r.code: r.gross_qty for r in BomEngine(session).expand(mat(session, "EV-X1").id, 10)}
    for code in one:
        assert ten[code] == pytest.approx(one[code] * 10)


def test_expand_negative_qty_rejected(session):
    with pytest.raises(DataIntegrityError):
        BomEngine(session).expand(mat(session, "EV-X1").id, -1)


def test_cycle_detected_and_blocks_calculation(session):
    # M001 -> EV-X1 closes a loop EV-X1>M100>M110>M001>EV-X1
    session.add(BomItem(parent_id=mat(session, "M001").id,
                        child_id=mat(session, "EV-X1").id, qty_per=1, unit="pcs"))
    session.commit()
    engine = BomEngine(session)
    cycle = engine.find_cycle()
    assert cycle is not None and cycle[0] == cycle[-1]
    with pytest.raises(CycleError):
        engine.expand(mat(session, "EV-X1").id, 1)
    with pytest.raises(CycleError):
        ImpactAnalyzer(session).analyze_order(order(session, "WO-2027-001"))


def test_unit_mismatch_rejected(session):
    item = session.scalar(select(BomItem).where(
        BomItem.child_id == mat(session, "M210").id))
    item.unit = "pcs"  # material unit is kg
    session.commit()
    with pytest.raises(DataIntegrityError, match="单位不一致"):
        BomEngine(session).expand(mat(session, "EV-X1").id, 1)
    issues = ImpactAnalyzer(session).integrity_check()
    assert any(i["type"] == "unit_mismatch" for i in issues)


def test_shanghai_order_netting_and_shortage(session):
    result = ImpactAnalyzer(session).analyze_order(order(session, "WO-2027-001"))
    rows = {r["code"]: r for r in result["materials"]}
    # Battery pack: demand 200, usable 40-10-5=25 -> net 175 packs to build.
    assert rows["M100"]["demand"] == 200
    assert rows["M100"]["usable_stock"] == 25
    assert rows["M100"]["net_shortage"] == 175
    # Modules: demand 175*8=1400, usable 120-20=100 -> net 1300.
    assert rows["M110"]["demand"] == 1400
    assert rows["M110"]["net_shortage"] == 1300
    # Cells: demand 1300*96*1.02; usable 30000-5000-4000=21000;
    # PO-1001 60000 arrives day 6 <= due day 14 (on time),
    # PO-1002 80000 arrives day 26 (late, must not count).
    cell_demand = 1300 * 96 * 1.02
    assert rows["M001"]["demand"] == pytest.approx(cell_demand)
    assert rows["M001"]["usable_stock"] == 21_000
    assert rows["M001"]["in_transit_on_time"] == 60_000
    assert rows["M001"]["in_transit_late"] == 80_000
    assert rows["M001"]["net_shortage"] == pytest.approx(cell_demand - 81_000)
    assert "M001" in result["shortage_materials"]
    assert result["at_risk"] is True
    assert 0 < result["producible_qty"] < 200


def test_producible_is_tight(session):
    analyzer = ImpactAnalyzer(session)
    o = order(session, "WO-2027-001")
    producible = analyzer.analyze_order(o)["producible_qty"]
    # One more unit must create a leaf shortage; producible itself must not.
    assert analyzer._feasible(o, producible, None)
    assert not analyzer._feasible(o, producible + 1, None)


def test_safety_stock_and_allocation_protected(session):
    # Drain Shanghai cells to exactly allocated+safety: usable must be 0.
    inv = session.scalar(select(Inventory).where(
        Inventory.material_id == mat(session, "M001").id,
        Inventory.factory_id == order(session, "WO-2027-001").factory_id))
    inv.on_hand = inv.allocated + inv.safety_stock
    session.commit()
    rows = {r["code"]: r for r in
            ImpactAnalyzer(session).analyze_order(order(session, "WO-2027-001"))["materials"]}
    assert rows["M001"]["usable_stock"] == 0


def test_supplier_delay_worsens_or_keeps(session):
    analyzer = ImpactAnalyzer(session)
    result = analyzer.analyze_supplier_delay(mat(session, "M001").id, delay_days=14)
    assert set(result["shifted_purchase_orders"]) == {"PO-1001", "PO-1002", "PO-1005"}
    sh = next(r for r in result["affected_orders"] if r["order_code"] == "WO-2027-001")
    # PO-1001 (60k cells) slips past the due date: producible must drop.
    assert sh["producible_after"] < sh["producible_before"]


def test_delay_negative_rejected(session):
    with pytest.raises(DataIntegrityError):
        ImpactAnalyzer(session).analyze_supplier_delay(mat(session, "M001").id, -3)


def test_where_used(session):
    used = BomEngine(session).where_used(mat(session, "M001").id)
    assert used == ["EV-X1", "M100", "M110"]


def test_integrity_flags_unvalidated_substitute(session):
    issues = ImpactAnalyzer(session).integrity_check()
    assert any(i["type"] == "unvalidated_substitute" and "M002 -> M001" in i["detail"]
               for i in issues)
    assert not any(i["type"] == "bom_cycle" for i in issues)


def test_seed_idempotent(session):
    from app.seed import seed
    assert seed(session)["already_seeded"] is True
    count = len(list(session.scalars(select(Material))))
    assert count == 13

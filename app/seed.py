"""Reproducible synthetic NEV (new-energy vehicle) supply-chain dataset.

Deterministic: fixed codes/quantities, dates relative to a fixed base date
parameter so tests and demos are reproducible. All data is synthetic and
labelled as such; no real company data.

Scenario: two factories (Shanghai, Hefei), one EV model with a 3-level BOM
(vehicle -> battery pack / e-motor / body -> cells, modules, magnets, steel...),
one cell shortage, one delayed supplier PO, validated + unvalidated
substitutes, and unbalanced inventory between factories.
"""
from __future__ import annotations

import datetime as dt

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import (
    BomItem, Factory, Inventory, Material, ProductionLine, ProductionOrder,
    PurchaseOrder, Substitute, Supplier,
)

BASE_DATE = dt.date(2027, 1, 4)  # a Monday; demo "today"


def _get_or_create(session: Session, model, code: str, **kw):
    obj = session.scalar(select(model).where(model.code == code))
    if obj is None:
        obj = model(code=code, **kw)
        session.add(obj)
        session.flush()
    return obj


def seed(session: Session, base_date: dt.date = BASE_DATE) -> dict:
    """Idempotent seed. Returns code -> object maps for convenience."""
    if session.scalar(select(Factory).limit(1)) is not None:
        return {"already_seeded": True}

    sh = _get_or_create(session, Factory, "F-SH", name="上海工厂", city="上海")
    hf = _get_or_create(session, Factory, "F-HF", name="合肥工厂", city="合肥")
    line_sh = _get_or_create(session, ProductionLine, "L-SH-1", name="上海总装一线",
                             factory_id=sh.id, daily_capacity=120)
    line_hf = _get_or_create(session, ProductionLine, "L-HF-1", name="合肥总装一线",
                             factory_id=hf.id, daily_capacity=90)

    mats = {}
    def mat(code, name, kind, unit="pcs", lead=0):
        mats[code] = _get_or_create(session, Material, code, name=name, kind=kind,
                                    unit=unit, lead_time_days=lead)
        return mats[code]

    mat("EV-X1", "纯电 SUV X1", "finished")
    mat("M100", "动力电池包", "semi", lead=7)
    mat("M110", "电池模组", "semi", lead=5)
    mat("M001", "三元锂电芯 21700", "raw", lead=21)
    mat("M002", "磷酸铁锂电芯（替代）", "raw", lead=14)
    mat("M120", "BMS 电池管理系统", "raw", lead=28)
    mat("M200", "驱动电机总成", "semi", lead=10)
    mat("M210", "钕铁硼永磁体", "raw", unit="kg", lead=30)
    mat("M220", "电机控制器", "raw", lead=25)
    mat("M300", "车身冲压件套件", "semi", lead=6)
    mat("M310", "高强钢板", "raw", unit="kg", lead=12)
    mat("M400", "智能座舱域控制器", "raw", lead=35)
    mat("M500", "轮胎", "raw", lead=9)

    def bom(parent, child, qty, scrap=0.0):
        session.add(BomItem(parent_id=mats[parent].id, child_id=mats[child].id,
                            qty_per=qty, scrap_rate=scrap, unit=mats[child].unit))

    # Level 1: vehicle
    bom("EV-X1", "M100", 1)
    bom("EV-X1", "M200", 1)
    bom("EV-X1", "M300", 1)
    bom("EV-X1", "M400", 1)
    bom("EV-X1", "M500", 4, scrap=0.01)
    # Level 2
    bom("M100", "M110", 8)
    bom("M100", "M120", 1)
    bom("M200", "M210", 2.4)          # kg per motor
    bom("M200", "M220", 1)
    bom("M300", "M310", 380)          # kg per body kit
    # Level 3
    bom("M110", "M001", 96, scrap=0.02)   # cells per module

    def inv(factory, code, on_hand, allocated=0, safety=0):
        session.add(Inventory(factory_id=factory.id, material_id=mats[code].id,
                              on_hand=on_hand, allocated=allocated,
                              safety_stock=safety, unit=mats[code].unit))

    # Shanghai: cell shortage brewing; Hefei: surplus cells (imbalance).
    inv(sh, "M100", 40, allocated=10, safety=5)
    inv(sh, "M110", 120, safety=20)
    inv(sh, "M001", 30_000, allocated=5_000, safety=4_000)
    inv(sh, "M002", 20_000, safety=1_000)
    inv(sh, "M120", 260, safety=20)
    inv(sh, "M200", 90, safety=10)
    inv(sh, "M210", 900, safety=100)
    inv(sh, "M220", 240, safety=20)
    inv(sh, "M300", 150, safety=10)
    inv(sh, "M310", 120_000, safety=10_000)
    inv(sh, "M400", 210, safety=15)
    inv(sh, "M500", 1_600, safety=200)

    inv(hf, "M100", 25, safety=5)
    inv(hf, "M110", 200, safety=20)
    inv(hf, "M001", 90_000, safety=4_000)
    inv(hf, "M002", 5_000)
    inv(hf, "M120", 180, safety=20)
    inv(hf, "M200", 70, safety=10)
    inv(hf, "M210", 500, safety=100)
    inv(hf, "M220", 160, safety=20)
    inv(hf, "M300", 110, safety=10)
    inv(hf, "M310", 80_000, safety=10_000)
    inv(hf, "M400", 90, safety=15)
    inv(hf, "M500", 900, safety=200)

    sup_cell = _get_or_create(session, Supplier, "S-CELL", name="华东电芯科技", reliability=0.82)
    sup_mag = _get_or_create(session, Supplier, "S-MAG", name="北方稀土磁材", reliability=0.9)
    sup_chip = _get_or_create(session, Supplier, "S-CHIP", name="芯驰半导体", reliability=0.88)

    def po(code, supplier, factory, mat_code, qty, eta_days, price):
        session.add(PurchaseOrder(
            code=code, supplier_id=supplier.id, factory_id=factory.id,
            material_id=mats[mat_code].id, qty=qty,
            eta=base_date + dt.timedelta(days=eta_days), status="open",
            unit_price=price))

    po("PO-1001", sup_cell, sh, "M001", 60_000, 6, 4.2)    # on time for SH order
    po("PO-1002", sup_cell, sh, "M001", 80_000, 26, 4.2)   # late vs SH due date
    po("PO-1003", sup_mag, sh, "M210", 600, 8, 210)
    po("PO-1004", sup_chip, hf, "M400", 150, 18, 1850)
    po("PO-1005", sup_cell, hf, "M001", 40_000, 10, 4.2)

    session.add(ProductionOrder(
        code="WO-2027-001", factory_id=sh.id, line_id=line_sh.id,
        product_id=mats["EV-X1"].id, qty=200,
        due_date=base_date + dt.timedelta(days=14), priority=1, status="released"))
    session.add(ProductionOrder(
        code="WO-2027-002", factory_id=hf.id, line_id=line_hf.id,
        product_id=mats["EV-X1"].id, qty=150,
        due_date=base_date + dt.timedelta(days=18), priority=2, status="planned"))

    # LFP cell is a validated substitute for NCM cell in this pack design;
    # the reverse direction is NOT validated and must never be auto-used.
    session.add(Substitute(material_id=mats["M001"].id, substitute_id=mats["M002"].id,
                           ratio=1.08, validated=True, note="已通过包级验证，容量略降"))
    session.add(Substitute(material_id=mats["M002"].id, substitute_id=mats["M001"].id,
                           ratio=0.93, validated=False, note="未完成热失控验证，禁止自动切换"))
    session.commit()
    return {"already_seeded": False, "materials": mats}

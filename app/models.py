"""SupplyMind domain models (SQLAlchemy).

Quantities are stored as floats in the material's canonical unit.
All quantity arithmetic lives in app.engine (deterministic Python);
no LLM ever computes inventory or shortage numbers.
"""
from __future__ import annotations

import datetime as dt

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Factory(Base):
    __tablename__ = "factories"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(32), unique=True)
    name: Mapped[str] = mapped_column(String(128))
    city: Mapped[str] = mapped_column(String(64), default="")


class ProductionLine(Base):
    __tablename__ = "production_lines"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(32), unique=True)
    name: Mapped[str] = mapped_column(String(128))
    factory_id: Mapped[int] = mapped_column(ForeignKey("factories.id"))
    daily_capacity: Mapped[float] = mapped_column(Float, default=0.0)
    factory: Mapped[Factory] = relationship()


class Material(Base):
    """kind: finished | semi | raw. unit is the canonical unit for all quantities."""
    __tablename__ = "materials"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(32), unique=True)  # e.g. M001
    name: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(16), default="raw")
    unit: Mapped[str] = mapped_column(String(16), default="pcs")
    lead_time_days: Mapped[int] = mapped_column(Integer, default=0)


class BomItem(Base):
    """parent needs qty_per units of child (in child's canonical unit)."""
    __tablename__ = "bom_items"
    __table_args__ = (UniqueConstraint("parent_id", "child_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    parent_id: Mapped[int] = mapped_column(ForeignKey("materials.id"))
    child_id: Mapped[int] = mapped_column(ForeignKey("materials.id"))
    qty_per: Mapped[float] = mapped_column(Float)
    scrap_rate: Mapped[float] = mapped_column(Float, default=0.0)  # 0..1 extra allowance
    unit: Mapped[str] = mapped_column(String(16), default="pcs")  # must equal child.unit
    parent: Mapped[Material] = relationship(foreign_keys=[parent_id])
    child: Mapped[Material] = relationship(foreign_keys=[child_id])


class Inventory(Base):
    __tablename__ = "inventory"
    __table_args__ = (UniqueConstraint("factory_id", "material_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    factory_id: Mapped[int] = mapped_column(ForeignKey("factories.id"))
    material_id: Mapped[int] = mapped_column(ForeignKey("materials.id"))
    on_hand: Mapped[float] = mapped_column(Float, default=0.0)
    allocated: Mapped[float] = mapped_column(Float, default=0.0)  # reserved by other orders
    safety_stock: Mapped[float] = mapped_column(Float, default=0.0)
    unit: Mapped[str] = mapped_column(String(16), default="pcs")
    material: Mapped[Material] = relationship()
    factory: Mapped[Factory] = relationship()


class Supplier(Base):
    __tablename__ = "suppliers"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(32), unique=True)
    name: Mapped[str] = mapped_column(String(128))
    reliability: Mapped[float] = mapped_column(Float, default=1.0)  # historical on-time rate


class PurchaseOrder(Base):
    """In-transit / open purchase order. status: open | received | cancelled."""
    __tablename__ = "purchase_orders"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(32), unique=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"))
    factory_id: Mapped[int] = mapped_column(ForeignKey("factories.id"))
    material_id: Mapped[int] = mapped_column(ForeignKey("materials.id"))
    qty: Mapped[float] = mapped_column(Float)
    eta: Mapped[dt.date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(16), default="open")
    unit_price: Mapped[float] = mapped_column(Float, default=0.0)
    supplier: Mapped[Supplier] = relationship()
    material: Mapped[Material] = relationship()
    factory: Mapped[Factory] = relationship()


class ProductionOrder(Base):
    """status: planned | released | done | cancelled."""
    __tablename__ = "production_orders"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(32), unique=True)
    factory_id: Mapped[int] = mapped_column(ForeignKey("factories.id"))
    line_id: Mapped[int | None] = mapped_column(ForeignKey("production_lines.id"), nullable=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("materials.id"))
    qty: Mapped[float] = mapped_column(Float)
    due_date: Mapped[dt.date] = mapped_column(Date)
    priority: Mapped[int] = mapped_column(Integer, default=5)  # 1 highest
    status: Mapped[str] = mapped_column(String(16), default="planned")
    product: Mapped[Material] = relationship()
    factory: Mapped[Factory] = relationship()
    line: Mapped[ProductionLine | None] = relationship()


class Substitute(Base):
    """Validated substitute relation. Only validated=True may be used by planning.

    ratio: units of substitute needed to replace 1 unit of material.
    """
    __tablename__ = "substitutes"
    __table_args__ = (UniqueConstraint("material_id", "substitute_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    material_id: Mapped[int] = mapped_column(ForeignKey("materials.id"))
    substitute_id: Mapped[int] = mapped_column(ForeignKey("materials.id"))
    ratio: Mapped[float] = mapped_column(Float, default=1.0)
    validated: Mapped[bool] = mapped_column(Boolean, default=False)
    note: Mapped[str] = mapped_column(String(256), default="")
    material: Mapped[Material] = relationship(foreign_keys=[material_id])
    substitute: Mapped[Material] = relationship(foreign_keys=[substitute_id])


class AuditLog(Base):
    """Append-only audit trail (used from Phase 5; table exists from day one)."""
    __tablename__ = "audit_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=lambda: dt.datetime.now(dt.timezone.utc))
    actor: Mapped[str] = mapped_column(String(64), default="system")
    action: Mapped[str] = mapped_column(String(64))
    entity: Mapped[str] = mapped_column(String(64), default="")
    detail: Mapped[str] = mapped_column(String(1024), default="")


class Plan(Base):
    """Disposition plan for one production order (Phase 4/5).

    status: DRAFT -> VALIDATED -> PENDING_APPROVAL -> APPROVED ->
    EXECUTED -> ROLLED_BACK. version is the optimistic-concurrency token;
    every transition increments it.
    """
    __tablename__ = "plans"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(48), unique=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("production_orders.id"))
    strategy: Mapped[str] = mapped_column(String(32))  # substitute|transfer|expedite|split|combined
    title: Mapped[str] = mapped_column(String(256), default="")
    status: Mapped[str] = mapped_column(String(24), default="DRAFT")
    planned_qty: Mapped[float] = mapped_column(Float, default=0.0)
    producible_before: Mapped[float] = mapped_column(Float, default=0.0)
    producible_after: Mapped[float] = mapped_column(Float, default=0.0)
    total_cost: Mapped[float] = mapped_column(Float, default=0.0)
    risk_score: Mapped[float] = mapped_column(Float, default=0.0)  # 0..1
    lead_time_impact_days: Mapped[int] = mapped_column(Integer, default=0)
    score: Mapped[float] = mapped_column(Float, default=0.0)
    detail: Mapped[str] = mapped_column(String(4096), default="{}")  # JSON: simulation summary
    created_by: Mapped[str] = mapped_column(String(64), default="planner")
    approved_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime, default=lambda: dt.datetime.now(dt.timezone.utc))
    order: Mapped[ProductionOrder] = relationship()


class PlanAction(Base):
    """One executable step of a plan. qty is in the acted material's unit;
    cover_qty is the equivalent qty of the shortage material it offsets."""
    __tablename__ = "plan_actions"
    id: Mapped[int] = mapped_column(primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id"))
    seq: Mapped[int] = mapped_column(Integer, default=1)
    action_type: Mapped[str] = mapped_column(String(24))  # substitute|transfer|expedite|split
    material_id: Mapped[int] = mapped_column(ForeignKey("materials.id"))  # shortage material
    substitute_id: Mapped[int | None] = mapped_column(ForeignKey("materials.id"), nullable=True)
    from_factory_id: Mapped[int | None] = mapped_column(ForeignKey("factories.id"), nullable=True)
    to_factory_id: Mapped[int | None] = mapped_column(ForeignKey("factories.id"), nullable=True)
    purchase_order_id: Mapped[int | None] = mapped_column(ForeignKey("purchase_orders.id"), nullable=True)
    qty: Mapped[float] = mapped_column(Float, default=0.0)
    cover_qty: Mapped[float] = mapped_column(Float, default=0.0)
    unit_cost: Mapped[float] = mapped_column(Float, default=0.0)
    total_cost: Mapped[float] = mapped_column(Float, default=0.0)
    detail: Mapped[str] = mapped_column(String(1024), default="{}")
    plan: Mapped[Plan] = relationship()


class ExecutionRecord(Base):
    """Idempotency + compensation record for execute / rollback.

    idempotency_key is unique: replaying the same key returns the stored
    result instead of applying the change twice. snapshot holds the
    pre-execution values needed for a checked rollback.
    """
    __tablename__ = "execution_records"
    id: Mapped[int] = mapped_column(primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id"))
    kind: Mapped[str] = mapped_column(String(16))  # execute | rollback
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)
    actor: Mapped[str] = mapped_column(String(64), default="system")
    snapshot: Mapped[str] = mapped_column(String(8192), default="{}")
    result: Mapped[str] = mapped_column(String(8192), default="{}")
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime, default=lambda: dt.datetime.now(dt.timezone.utc))
    plan: Mapped[Plan] = relationship()

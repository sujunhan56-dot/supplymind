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
    exception_case_id: Mapped[int | None] = mapped_column(
        ForeignKey("exception_cases.id"), nullable=True)
    agent_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_runs.id"), nullable=True)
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


class PlanGenerationRecord(Base):
    """Idempotency record for one plan-generation intent (stage D-2).

    One row per caller-supplied key: replaying the same key with the
    same scope/order/creator returns the originally generated plan ids
    instead of stacking duplicate drafts. Reusing the key for a
    different scope/order/creator is rejected. The unique key is the
    backend guard; frontend busy state alone is never relied on.
    """
    __tablename__ = "plan_generation_records"
    id: Mapped[int] = mapped_column(primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)
    scope: Mapped[str] = mapped_column(String(128))  # order:<code>|exception:<code>
    order_id: Mapped[int] = mapped_column(ForeignKey("production_orders.id"))
    created_by: Mapped[str] = mapped_column(String(64), default="planner")
    # Bound request parameter (D-2 fix): -1 = explicitly none for new
    # records; NULL = legacy record written before this column, where
    # the scope string is the binding that was recorded.
    exception_case_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True)
    plan_ids: Mapped[str] = mapped_column(String(2048), default="[]")  # JSON list
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime, default=lambda: dt.datetime.now(dt.timezone.utc))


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
    # Request fingerprint binding (D-2 fix): sha256 over kind, plan_id,
    # expected version, actor and business-affecting parameters.
    # NULL on legacy records; those replay only for the recorded actor.
    request_fingerprint: Mapped[str | None] = mapped_column(
        String(64), nullable=True)
    plan_version: Mapped[int | None] = mapped_column(
        Integer, nullable=True)
    snapshot: Mapped[str] = mapped_column(String(8192), default="{}")
    result: Mapped[str] = mapped_column(String(8192), default="{}")
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime, default=lambda: dt.datetime.now(dt.timezone.utc))
    plan: Mapped[Plan] = relationship()


class ExceptionCase(Base):
    """Supply-chain exception with a managed lifecycle.

    source: system (derived by recalculation from shortage / late PO /
    unvalidated substitute) | manual (reported by a planner).
    status: 待处理 -> 分析中 -> 处置中 -> 已解决 -> 已关闭.
    System cases are never deleted: when recalculation no longer derives
    them they move to 已解决; if the condition returns they reopen.
    """
    __tablename__ = "exception_cases"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(64), unique=True)
    source: Mapped[str] = mapped_column(String(16), default="manual")
    type: Mapped[str] = mapped_column(String(64))
    material_id: Mapped[int | None] = mapped_column(
        ForeignKey("materials.id"), nullable=True)
    factory_id: Mapped[int | None] = mapped_column(
        ForeignKey("factories.id"), nullable=True)
    order_id: Mapped[int | None] = mapped_column(
        ForeignKey("production_orders.id"), nullable=True)
    risk_level: Mapped[str] = mapped_column(String(8), default="中")
    status: Mapped[str] = mapped_column(String(16), default="待处理")
    description: Mapped[str] = mapped_column(String(2048), default="")
    reporter: Mapped[str] = mapped_column(String(64), default="system")
    expected_impact_date: Mapped[dt.date | None] = mapped_column(
        Date, nullable=True)
    discovered_date: Mapped[dt.date | None] = mapped_column(Date, nullable=True)
    close_reason: Mapped[str] = mapped_column(String(1024), default="")
    closed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    auto_resolved: Mapped[bool] = mapped_column(Boolean, default=False)
    idempotency_key: Mapped[str | None] = mapped_column(
        String(128), unique=True, nullable=True)
    snapshot: Mapped[str] = mapped_column(String(4096), default="{}")
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime, default=lambda: dt.datetime.now(dt.timezone.utc))
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime, default=lambda: dt.datetime.now(dt.timezone.utc),
        onupdate=lambda: dt.datetime.now(dt.timezone.utc))
    material: Mapped[Material | None] = relationship()
    factory: Mapped[Factory | None] = relationship()
    order: Mapped[ProductionOrder | None] = relationship()


class ExceptionEvent(Base):
    """Append-only lifecycle history for an exception case."""
    __tablename__ = "exception_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("exception_cases.id"))
    actor: Mapped[str] = mapped_column(String(64), default="system")
    action: Mapped[str] = mapped_column(String(64))
    from_status: Mapped[str] = mapped_column(String(16), default="")
    to_status: Mapped[str] = mapped_column(String(16), default="")
    note: Mapped[str] = mapped_column(String(2048), default="")
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime, default=lambda: dt.datetime.now(dt.timezone.utc))
    case: Mapped[ExceptionCase] = relationship()


class AgentRun(Base):
    """One bounded-autonomy decision-agent run (stage 1).

    State is isolated from ExceptionCase: a run finishing, failing or
    finding no feasible plan never changes the exception lifecycle.
    snapshot_hash fingerprints the business data the run saw;
    replay-check only verifies hashes, it does not re-execute.
    """
    __tablename__ = "agent_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(48), unique=True)
    exception_case_id: Mapped[int] = mapped_column(ForeignKey("exception_cases.id"))
    order_id: Mapped[int | None] = mapped_column(
        ForeignKey("production_orders.id"), nullable=True)
    playbook: Mapped[str] = mapped_column(String(64), default="")
    playbook_version: Mapped[str] = mapped_column(String(16), default="1")
    status: Mapped[str] = mapped_column(String(32), default="RUNNING")
    actor: Mapped[str] = mapped_column(String(64), default="planner")
    input_context: Mapped[str] = mapped_column(String(8192), default="{}")
    context_hash: Mapped[str] = mapped_column(String(64), default="")
    snapshot_hash: Mapped[str] = mapped_column(String(64), default="")
    strategy_params: Mapped[str] = mapped_column(String(2048), default="{}")
    conclusion: Mapped[str] = mapped_column(String(8192), default="{}")
    recommended_plan_id: Mapped[int | None] = mapped_column(
        ForeignKey("plans.id"), nullable=True)
    error_code: Mapped[str] = mapped_column(String(64), default="")
    error_detail: Mapped[str] = mapped_column(String(2048), default="")
    tool_call_count: Mapped[int] = mapped_column(Integer, default=0)
    duration_ms: Mapped[float] = mapped_column(Float, default=0.0)
    idempotency_key: Mapped[str | None] = mapped_column(
        String(128), unique=True, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime, default=lambda: dt.datetime.now(dt.timezone.utc))
    finished_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime, nullable=True)
    network_sent_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime, nullable=True)
    recovery_reason: Mapped[str | None] = mapped_column(
        String(64), nullable=True)
    recovered_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime, nullable=True)


class AgentToolCall(Base):
    """Append-only real execution trace step of an AgentRun."""
    __tablename__ = "agent_tool_calls"
    __table_args__ = (UniqueConstraint("run_id", "seq"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("agent_runs.id"))
    seq: Mapped[int] = mapped_column(Integer)
    tool_name: Mapped[str] = mapped_column(String(64))
    tool_version: Mapped[str] = mapped_column(String(16), default="1")
    permission: Mapped[str] = mapped_column(String(16), default="read")
    input_json: Mapped[str] = mapped_column(String(4096), default="{}")
    input_hash: Mapped[str] = mapped_column(String(64), default="")
    output_summary_json: Mapped[str] = mapped_column(String(8192), default="{}")
    output_hash: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(16), default="success")
    decision_reason: Mapped[str] = mapped_column(String(1024), default="")
    error_code: Mapped[str] = mapped_column(String(64), default="")
    duration_ms: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime, default=lambda: dt.datetime.now(dt.timezone.utc))


class ClarificationSession(Base):
    """Bounded multi-round slot clarification (stage 3B).

    The rule layer owns required-slot computation and termination
    (max 2 answer rounds); an LLM may only phrase the question.
    Raw user text is never stored here -- history keeps hashes,
    structured slots, missing items and question provenance only.
    A clarification session never creates or mutates an
    ExceptionCase, plan, approval, or inventory row.
    """
    __tablename__ = "clarification_sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(48), unique=True)
    status: Mapped[str] = mapped_column(String(32), default="needs_clarification")
    answers_received: Mapped[int] = mapped_column(Integer, default=0)
    max_rounds: Mapped[int] = mapped_column(Integer, default=2)
    slots_json: Mapped[str] = mapped_column(String(8192), default="{}")
    missing_json: Mapped[str] = mapped_column(String(2048), default="[]")
    invalid_json: Mapped[str] = mapped_column(String(4096), default="[]")
    known_context_json: Mapped[str] = mapped_column(String(4096), default="{}")
    history_json: Mapped[str] = mapped_column(String(16384), default="[]")
    question: Mapped[str] = mapped_column(String(1024), default="")
    question_source: Mapped[str] = mapped_column(String(32), default="template")
    provider: Mapped[str] = mapped_column(String(64), default="null")
    model: Mapped[str] = mapped_column(String(128), default="")
    prompt_version: Mapped[str] = mapped_column(String(64), default="")
    # Stage 3D-A session safety. version: optimistic-lock counter,
    # incremented by conditional UPDATE only. actor: ownership
    # consistency label (NOT authentication; no login system exists).
    version: Mapped[int] = mapped_column(Integer, default=0)
    actor: Mapped[str] = mapped_column(String(64), default="")
    expires_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime, nullable=True, default=None)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime, default=lambda: dt.datetime.now(dt.timezone.utc))
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime, default=lambda: dt.datetime.now(dt.timezone.utc),
        onupdate=lambda: dt.datetime.now(dt.timezone.utc))


class ClarificationIdempotency(Base):
    """Idempotency record for clarification answers (stage 3D-A).

    Key is unique per session and bound to the request content hash:
    same key + same content replays the first result without
    consuming a round (including after the session reaches a
    terminal state); same key + different content is a 409.
    The record is inserted in the same transaction as the session
    conditional update, so both commit or neither does.
    """
    __tablename__ = "clarification_idempotency"
    __table_args__ = (UniqueConstraint(
        "session_code", "idempotency_key",
        name="uq_clarification_idempotency"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    session_code: Mapped[str] = mapped_column(String(48), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    content_hash: Mapped[str] = mapped_column(String(128))
    result_json: Mapped[str] = mapped_column(String(32768), default="{}")
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime, default=lambda: dt.datetime.now(dt.timezone.utc))


class LLMCallRecord(Base):
    """Persistent per-transport-attempt LLM audit record (3D-B audit).

    One row per transport attempt under a logical call, linked by
    runtime_run_id / logical_call_id / operation. A row is inserted
    in ``reserved`` state BEFORE the network call (fail-closed: if
    the audit write fails, no model call is issued), then updated
    with settlement. Reserved rows also serve as the persistent
    daily-cost ledger: daily caps sum reserved/settled amounts from
    this table, so they survive restarts and are shared across
    processes using the same database. No API key, prompt, raw user
    text or model response is ever stored here. Unknown cost stays
    NULL, never zero.
    """
    __tablename__ = "llm_call_records"
    __table_args__ = (UniqueConstraint(
        "logical_call_id", "attempt_no",
        name="uq_llm_call_attempt"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    runtime_run_id: Mapped[str] = mapped_column(String(64), index=True)
    logical_call_id: Mapped[str] = mapped_column(String(64), index=True)
    attempt_no: Mapped[int] = mapped_column(Integer, default=1)
    operation: Mapped[str] = mapped_column(String(64), default="")
    repair: Mapped[bool] = mapped_column(Boolean, default=False)
    provider: Mapped[str] = mapped_column(String(64), default="")
    model: Mapped[str] = mapped_column(String(128), default="")
    # reserved|success|error|rejected|released|unknown
    status: Mapped[str] = mapped_column(String(24), default="reserved",
                                       index=True)
    network_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    reserved_tokens: Mapped[int] = mapped_column(Integer, default=0)
    estimated_input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    settled_tokens: Mapped[int | None] = mapped_column(
        Integer, nullable=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cached_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    usage_source: Mapped[str] = mapped_column(
        String(24), default="unavailable")
    usage_available: Mapped[bool] = mapped_column(Boolean, default=False)
    usage_inconsistent: Mapped[bool] = mapped_column(Boolean, default=False)
    # Decimal amounts as strings; NULL = unknown, never zero-filled.
    reserved_cost: Mapped[str | None] = mapped_column(
        String(64), nullable=True)
    estimated_cost: Mapped[str | None] = mapped_column(
        String(64), nullable=True)
    currency: Mapped[str | None] = mapped_column(String(8), nullable=True)
    pricing_version: Mapped[str | None] = mapped_column(
        String(64), nullable=True)
    price_snapshot_json: Mapped[str] = mapped_column(
        String(2048), default="null")
    cost_complete: Mapped[bool] = mapped_column(Boolean, default=False)
    cost_estimated: Mapped[bool] = mapped_column(Boolean, default=False)
    cached_pricing: Mapped[str | None] = mapped_column(
        String(32), nullable=True)
    cost_exempt: Mapped[bool] = mapped_column(Boolean, default=False)
    outcome_unknown: Mapped[bool] = mapped_column(Boolean, default=False)
    error_code: Mapped[str | None] = mapped_column(
        String(64), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(
        String(64), nullable=True)
    duration_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    day_utc: Mapped[str] = mapped_column(String(10), default="", index=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime, default=lambda: dt.datetime.now(dt.timezone.utc))
    finished_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime, nullable=True)
    network_sent_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime, nullable=True)
    recovery_reason: Mapped[str | None] = mapped_column(
        String(64), nullable=True)
    recovered_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime, nullable=True)

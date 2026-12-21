"""Approval / execution / rollback workflow (Phase 5 / Day 4).

State machine: DRAFT -> VALIDATED -> PENDING_APPROVAL -> APPROVED ->
EXECUTED -> ROLLED_BACK. Reject returns a plan to DRAFT.

Guarantees:
- Unapproved plans never mutate inventory, purchase orders, or orders.
- Execute/rollback are idempotent by caller-supplied key: replaying a key
  returns the stored result and applies nothing twice.
- Optimistic concurrency: transitions require the expected plan version;
  the version bump is a conditional UPDATE, so a concurrent modification
  makes the loser fail instead of silently overwriting.
- Execution re-validates feasibility against current data inside one
  database transaction; any failure rolls the whole execution back.
- Rollback is a checked compensation: it refuses if current state no
  longer matches the post-execution state recorded in the snapshot.
- Every transition writes an append-only audit log row.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import time

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from .engine import EPS
from .models import (
    AuditLog, ExecutionRecord, Inventory, Plan, PlanAction, ProductionOrder,
    PurchaseOrder, Substitute,
)
from .plans import PlanGenerator

TRANSITIONS = {
    "validate": ("DRAFT", "VALIDATED"),
    "submit": ("VALIDATED", "PENDING_APPROVAL"),
    "approve": ("PENDING_APPROVAL", "APPROVED"),
    "reject": ("PENDING_APPROVAL", "DRAFT"),
    "execute": ("APPROVED", "EXECUTED"),
    "rollback": ("EXECUTED", "ROLLED_BACK"),
}


class WorkflowError(ValueError):
    """Invalid transition or infeasible execution (HTTP 409/422)."""


class ConflictError(WorkflowError):
    """Optimistic-concurrency version mismatch (HTTP 409)."""


class _VersionMismatch(ConflictError):
    """Deterministic expected-version mismatch (not a same-key race)."""


def _audit(session: Session, actor: str, action: str, plan: Plan, detail: str):
    session.add(AuditLog(actor=actor, action=action, entity=f"plan:{plan.code}",
                         detail=detail[:1024]))


def _get_plan(session: Session, plan_id: int) -> Plan:
    plan = session.get(Plan, plan_id)
    if plan is None:
        raise WorkflowError(f"方案不存在: id={plan_id}")
    return plan


def _transition(session: Session, plan: Plan, verb: str, actor: str,
                expected_version: int | None = None) -> Plan:
    src, dst = TRANSITIONS[verb]
    if plan.status != src:
        raise WorkflowError(
            f"状态不允许 {verb}: 当前 {plan.status}，需要 {src}")
    if expected_version is not None and expected_version != plan.version:
        raise _VersionMismatch(
            f"版本冲突: 期望 {expected_version}，当前 {plan.version}，请刷新后重试")
    result = session.execute(
        update(Plan).where(Plan.id == plan.id, Plan.version == plan.version,
                           Plan.status == src)
        .values(status=dst, version=plan.version + 1))
    if result.rowcount != 1:
        session.rollback()
        raise ConflictError("并发修改冲突: 方案已被其他操作更新")
    session.refresh(plan)
    _audit(session, actor, verb, plan, f"{src} -> {dst} (v{plan.version})")
    return plan


def _actions(session: Session, plan: Plan) -> list[PlanAction]:
    return list(session.scalars(select(PlanAction).where(
        PlanAction.plan_id == plan.id).order_by(PlanAction.seq)))


def _inventory(session: Session, factory_id: int, material_id: int,
               create: bool = False) -> Inventory | None:
    inv = session.scalar(select(Inventory).where(
        Inventory.factory_id == factory_id,
        Inventory.material_id == material_id))
    if inv is None and create:
        from .models import Material
        mat = session.get(Material, material_id)
        inv = Inventory(factory_id=factory_id, material_id=material_id,
                        on_hand=0.0, allocated=0.0, safety_stock=0.0,
                        unit=mat.unit if mat else "pcs")
        session.add(inv)
        session.flush()
    return inv


def _usable(inv: Inventory | None) -> float:
    if inv is None:
        return 0.0
    return max(0.0, inv.on_hand - inv.allocated - inv.safety_stock)


def check_feasibility(session: Session, plan: Plan) -> list[str]:
    """Re-check every action against current data. Returns problems ([]=ok)."""
    problems: list[str] = []
    order = session.get(ProductionOrder, plan.order_id)
    generator = PlanGenerator(session)
    # Cumulative demand per shared resource: two actions that each fit
    # individually must not jointly over-reserve the same stock/PO.
    cumulative: dict[tuple, float] = {}
    for a in _actions(session, plan):
        if a.qty <= EPS:
            problems.append(f"动作{a.seq} 数量必须为正")
        if a.action_type == "substitute":
            sub = session.scalar(select(Substitute).where(
                Substitute.material_id == a.material_id,
                Substitute.substitute_id == a.substitute_id))
            if sub is None or not sub.validated:
                problems.append(f"动作{a.seq} 替代关系未验证，禁止执行")
                continue
            inv = _inventory(session, order.factory_id, a.substitute_id)
            key = ("substitute", a.substitute_id)
            cumulative[key] = cumulative.get(key, 0.0) + a.qty
            if _usable(inv) + EPS < cumulative[key]:
                problems.append(
                    f"动作{a.seq} 替代料可用量不足: 累计需要 {cumulative[key]}，可用 {_usable(inv)}")
        elif a.action_type == "transfer":
            donors = {d["factory"].id: d["surplus"] for d in
                      generator.donor_surplus(a.material_id, order.factory_id)}
            surplus = donors.get(a.from_factory_id, 0.0)
            key = ("transfer", a.from_factory_id, a.material_id)
            cumulative[key] = cumulative.get(key, 0.0) + a.qty
            if surplus + EPS < cumulative[key]:
                problems.append(
                    f"动作{a.seq} 调出工厂富余不足: 累计需要 {cumulative[key]}，富余 {surplus}")
        elif a.action_type == "expedite":
            po = session.get(PurchaseOrder, a.purchase_order_id)
            if po is None or po.status != "open":
                problems.append(f"动作{a.seq} 采购订单不存在或已关闭")
            elif po.qty + EPS < cumulative.get(("expedite", a.purchase_order_id), 0.0) + a.qty:
                problems.append(f"动作{a.seq} 采购订单数量不足")
            else:
                key = ("expedite", a.purchase_order_id)
                cumulative[key] = cumulative.get(key, 0.0) + a.qty
        elif a.action_type == "split":
            if a.qty >= order.qty:
                problems.append(f"动作{a.seq} 拆分数量必须小于订单总量")
        else:
            problems.append(f"动作{a.seq} 未知动作类型 {a.action_type}")
    return problems


def validate_plan(session: Session, plan_id: int, actor: str,
                  expected_version: int | None = None) -> Plan:
    plan = _get_plan(session, plan_id)
    problems = check_feasibility(session, plan)
    if problems:
        raise WorkflowError("方案校验失败: " + "; ".join(problems))
    _transition(session, plan, "validate", actor, expected_version)
    session.commit()
    return plan


def submit_plan(session: Session, plan_id: int, actor: str,
                expected_version: int | None = None) -> Plan:
    plan = _get_plan(session, plan_id)
    _transition(session, plan, "submit", actor, expected_version)
    session.commit()
    return plan


def approve_plan(session: Session, plan_id: int, actor: str,
                 expected_version: int | None = None) -> Plan:
    plan = _get_plan(session, plan_id)
    if actor == plan.created_by:
        raise WorkflowError("审批人与方案创建人不能相同（职责分离）")
    _transition(session, plan, "approve", actor, expected_version)
    plan.approved_by = actor
    session.commit()
    return plan


def reject_plan(session: Session, plan_id: int, actor: str, reason: str = "",
                expected_version: int | None = None) -> Plan:
    plan = _get_plan(session, plan_id)
    reason = (reason or "").strip()
    if not reason:
        raise WorkflowError("驳回原因不能为空，请填写驳回原因")
    _transition(session, plan, "reject", actor, expected_version)
    _audit(session, actor, "reject_reason", plan, reason)
    session.commit()
    return plan


def _request_fingerprint(kind: str, plan_id: int, actor: str,
                         expected_version: int | None) -> str:
    """Bind an idempotency key to the exact request that created it.

    Covers operation kind, plan, expected plan version, actor, and
    every business-affecting request parameter (execute/rollback take
    no others). Same key + different fingerprint is a 409, never a
    replay, so one actor cannot obtain another actor's result.
    """
    payload = {"kind": kind, "plan_id": plan_id, "actor": actor,
               "version": expected_version,
               "params": {"expected_version": expected_version}}
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _validate_record(record: ExecutionRecord, plan_id: int, kind: str,
                     actor: str,
                     expected_version: int | None) -> ExecutionRecord:
    if record.plan_id != plan_id or record.kind != kind:
        raise ConflictError("幂等键已被其他操作使用")
    if record.request_fingerprint is not None:
        if record.request_fingerprint != _request_fingerprint(
                kind, plan_id, actor, expected_version):
            raise ConflictError(
                "幂等键已被其他操作使用: 请求参数与原请求不一致")
    elif record.actor != actor:
        # Legacy record (pre-fingerprint): the recorded actor is the
        # binding that exists; never replay to a different actor.
        raise ConflictError(
            "幂等键已被其他操作使用: 请求参数与原请求不一致")
    return record


def _existing_record(session: Session, key: str, plan_id: int,
                     kind: str, actor: str,
                     expected_version: int | None) -> ExecutionRecord | None:
    record = session.scalar(select(ExecutionRecord).where(
        ExecutionRecord.idempotency_key == key))
    if record is None:
        return None
    return _validate_record(record, plan_id, kind, actor, expected_version)


def _replay_result(session: Session, record: ExecutionRecord,
                   plan_id: int, kind: str) -> dict:
    session.expire_all()
    current = session.get(Plan, plan_id)
    fallback = "EXECUTED" if kind == "execute" else "ROLLED_BACK"
    return {"plan_id": plan_id,
            "status": current.status if current else fallback,
            "idempotent_replay": True, **json.loads(record.result)}


# Bounded visibility wait after a concurrency conflict: the winner's
# record commits in the same transaction as its business change, but
# isolation/visibility timing means it may not be readable in the
# instant the loser sees the unique-key or version conflict. Poll
# briefly instead of assuming immediate visibility; never re-execute.
_REPLAY_POLL_ATTEMPTS = 20
_REPLAY_POLL_INTERVAL_S = 0.05


def _await_record(session: Session, key: str, plan_id: int, kind: str,
                  actor: str, expected_version: int | None,
                  attempts: int) -> ExecutionRecord | None:
    for attempt in range(attempts):
        session.rollback()
        session.expire_all()
        record = session.scalar(select(ExecutionRecord).where(
            ExecutionRecord.idempotency_key == key))
        if record is not None:
            return _validate_record(record, plan_id, kind, actor,
                                    expected_version)
        if attempt + 1 < attempts:
            time.sleep(_REPLAY_POLL_INTERVAL_S)
    return None


def _run_idempotent(session: Session, plan_id: int, actor: str,
                    idempotency_key: str,
                    expected_version: int | None, kind: str, once) -> dict:
    """Run execute/rollback once; on a same-key concurrency conflict,
    roll back and replay the winner's persisted result.

    The database unique key + conditional version update guarantee
    the business change happens once. The loser must still receive
    the same result as the winner (not a bare 409), so conflicts
    re-check for the winner's record with a bounded visibility wait.
    If no record appears but the plan already reached the target
    state, the original operation is reported as still processing
    (409, retry with the same key) rather than re-executed.
    """
    try:
        return once(session, plan_id, actor, idempotency_key,
                    expected_version)
    except (WorkflowError, IntegrityError, OperationalError) as exc:
        session.rollback()
        concurrency = isinstance(
            exc, (IntegrityError, OperationalError)) or (
            isinstance(exc, ConflictError)
            and not isinstance(exc, _VersionMismatch))
        record = _await_record(
            session, idempotency_key, plan_id, kind, actor,
            expected_version,
            attempts=_REPLAY_POLL_ATTEMPTS if concurrency else 1)
        if record is not None:
            return _replay_result(session, record, plan_id, kind)
        if concurrency:
            session.expire_all()
            plan = session.get(Plan, plan_id)
            if plan is not None and plan.status == TRANSITIONS[kind][1]:
                raise ConflictError(
                    "相同幂等键的操作处理中，请稍后以相同幂等键重试") from exc
        raise


def _execute_once(session: Session, plan_id: int, actor: str,
                 idempotency_key: str,
                 expected_version: int | None = None) -> dict:
    """Apply an APPROVED plan in one transaction. Idempotent by key."""
    if not idempotency_key:
        raise WorkflowError("执行必须提供幂等键")
    existing = _existing_record(session, idempotency_key, plan_id,
                                "execute", actor, expected_version)
    if existing is not None:
        return _replay_result(session, existing, plan_id, "execute")
    plan = _get_plan(session, plan_id)
    if plan.status != "APPROVED":
        raise WorkflowError(f"未审批方案不得执行: 当前状态 {plan.status}")
    problems = check_feasibility(session, plan)
    if problems:
        raise WorkflowError("执行前校验失败: " + "; ".join(problems))
    order = session.get(ProductionOrder, plan.order_id)
    snapshot: dict = {"actions": []}
    try:
        for a in _actions(session, plan):
            entry = {"seq": a.seq, "action_type": a.action_type}
            if a.action_type == "substitute":
                inv = _inventory(session, order.factory_id, a.substitute_id)
                entry.update(factory_id=order.factory_id,
                             material_id=a.substitute_id,
                             allocated_before=inv.allocated, qty=a.qty)
                inv.allocated += a.qty  # reserve substitute stock for the order
            elif a.action_type == "transfer":
                src = _inventory(session, a.from_factory_id, a.material_id)
                dst = _inventory(session, a.to_factory_id, a.material_id, create=True)
                entry.update(from_factory_id=a.from_factory_id,
                             to_factory_id=a.to_factory_id,
                             material_id=a.material_id, qty=a.qty,
                             src_on_hand_before=src.on_hand,
                             dst_on_hand_before=dst.on_hand)
                src.on_hand -= a.qty
                dst.on_hand += a.qty
            elif a.action_type == "expedite":
                po = session.get(PurchaseOrder, a.purchase_order_id)
                entry.update(purchase_order_id=po.id, eta_before=po.eta.isoformat(),
                             eta_after=order.due_date.isoformat())
                po.eta = order.due_date
            elif a.action_type == "split":
                detail = json.loads(a.detail or "{}")
                later_due = dt.date.fromisoformat(detail["later_due_date"])
                code = f"{order.code}-B"
                if session.scalar(select(ProductionOrder).where(
                        ProductionOrder.code == code)) is not None:
                    raise WorkflowError(f"拆分订单已存在: {code}")
                entry.update(order_id=order.id, qty_before=order.qty,
                             split_code=code, split_qty=a.qty)
                order.qty -= a.qty
                session.add(ProductionOrder(
                    code=code, factory_id=order.factory_id, line_id=order.line_id,
                    product_id=order.product_id, qty=a.qty, due_date=later_due,
                    priority=order.priority, status="planned"))
            snapshot["actions"].append(entry)
        _transition(session, plan, "execute", actor, expected_version)
        result = {"executed_actions": len(snapshot["actions"]),
                  "producible_after": plan.producible_after}
        session.add(ExecutionRecord(
            plan_id=plan.id, kind="execute", idempotency_key=idempotency_key,
            actor=actor,
            request_fingerprint=_request_fingerprint(
                "execute", plan.id, actor, expected_version),
            plan_version=expected_version,
            snapshot=json.dumps(snapshot, ensure_ascii=False),
            result=json.dumps(result, ensure_ascii=False)))
        session.commit()
    except Exception:
        session.rollback()
        raise
    return {"plan_id": plan.id, "status": plan.status,
            "idempotent_replay": False, **result}


def _rollback_once(session: Session, plan_id: int, actor: str,
                  idempotency_key: str,
                  expected_version: int | None = None) -> dict:
    """Checked compensation of an EXECUTED plan. Idempotent by key."""
    if not idempotency_key:
        raise WorkflowError("回滚必须提供幂等键")
    existing = _existing_record(session, idempotency_key, plan_id,
                                "rollback", actor, expected_version)
    if existing is not None:
        return _replay_result(session, existing, plan_id, "rollback")
    plan = _get_plan(session, plan_id)
    if plan.status != "EXECUTED":
        raise WorkflowError(f"只有已执行方案可回滚: 当前状态 {plan.status}")
    record = session.scalar(select(ExecutionRecord).where(
        ExecutionRecord.plan_id == plan.id,
        ExecutionRecord.kind == "execute").order_by(ExecutionRecord.id.desc()))
    if record is None:
        raise WorkflowError("缺少执行记录，无法安全回滚")
    snapshot = json.loads(record.snapshot)
    try:
        # Consistency check first: current state must match post-execution.
        for entry in reversed(snapshot["actions"]):
            kind = entry["action_type"]
            if kind == "substitute":
                inv = _inventory(session, entry["factory_id"], entry["material_id"])
                floor = entry.get("allocated_before", 0.0) + entry["qty"]
                if inv is None or inv.allocated + EPS < floor:
                    raise WorkflowError("回滚一致性检查失败: 替代料预留已被占用")
            elif kind == "transfer":
                dst = _inventory(session, entry["to_factory_id"], entry["material_id"])
                floor = entry.get("dst_on_hand_before", 0.0) + entry["qty"]
                if dst is None or dst.on_hand + EPS < floor:
                    raise WorkflowError("回滚一致性检查失败: 调入库存已被消耗")
            elif kind == "expedite":
                po = session.get(PurchaseOrder, entry["purchase_order_id"])
                if po is None or po.eta.isoformat() != entry["eta_after"]:
                    raise WorkflowError("回滚一致性检查失败: 采购订单交期已变更")
            elif kind == "split":
                split = session.scalar(select(ProductionOrder).where(
                    ProductionOrder.code == entry["split_code"]))
                parent = session.get(ProductionOrder, entry["order_id"])
                if (split is None or split.status not in ("planned", "released")
                        or abs(split.qty - entry["split_qty"]) > EPS
                        or parent is None
                        or abs(parent.qty - (entry["qty_before"] - entry["split_qty"])) > EPS):
                    raise WorkflowError("回滚一致性检查失败: 拆分订单状态已变更")
        for entry in reversed(snapshot["actions"]):
            kind = entry["action_type"]
            if kind == "substitute":
                inv = _inventory(session, entry["factory_id"], entry["material_id"])
                inv.allocated -= entry["qty"]
            elif kind == "transfer":
                src = _inventory(session, entry["from_factory_id"],
                                 entry["material_id"], create=True)
                dst = _inventory(session, entry["to_factory_id"], entry["material_id"])
                dst.on_hand -= entry["qty"]
                src.on_hand += entry["qty"]
            elif kind == "expedite":
                po = session.get(PurchaseOrder, entry["purchase_order_id"])
                po.eta = dt.date.fromisoformat(entry["eta_before"])
            elif kind == "split":
                order = session.get(ProductionOrder, entry["order_id"])
                split = session.scalar(select(ProductionOrder).where(
                    ProductionOrder.code == entry["split_code"]))
                order.qty = entry["qty_before"]
                session.delete(split)
        _transition(session, plan, "rollback", actor, expected_version)
        result = {"rolled_back_actions": len(snapshot["actions"])}
        session.add(ExecutionRecord(
            plan_id=plan.id, kind="rollback", idempotency_key=idempotency_key,
            actor=actor,
            request_fingerprint=_request_fingerprint(
                "rollback", plan.id, actor, expected_version),
            plan_version=expected_version,
            snapshot=json.dumps(snapshot, ensure_ascii=False),
            result=json.dumps(result, ensure_ascii=False)))
        session.commit()
    except Exception:
        session.rollback()
        raise
    return {"plan_id": plan.id, "status": plan.status,
            "idempotent_replay": False, **result}


def execute_plan(session: Session, plan_id: int, actor: str,
                 idempotency_key: str,
                 expected_version: int | None = None) -> dict:
    """Apply an APPROVED plan in one transaction. Idempotent by key:
    concurrent duplicates replay the winner's persisted result."""
    if not idempotency_key:
        raise WorkflowError("执行必须提供幂等键")
    return _run_idempotent(session, plan_id, actor, idempotency_key,
                           expected_version, "execute", _execute_once)


def rollback_plan(session: Session, plan_id: int, actor: str,
                  idempotency_key: str,
                  expected_version: int | None = None) -> dict:
    """Checked compensation of an EXECUTED plan. Idempotent by key:
    concurrent duplicates replay the winner's persisted result."""
    if not idempotency_key:
        raise WorkflowError("回滚必须提供幂等键")
    return _run_idempotent(session, plan_id, actor, idempotency_key,
                           expected_version, "rollback", _rollback_once)

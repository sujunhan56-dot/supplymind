"""Exception reporting and lifecycle management.

Two sources, one lifecycle:
- system: derived by recalculation (leaf shortage, late purchase order,
  unvalidated substitute). Cases are persisted and synchronised on every
  recalculation; they are never deleted. When the condition disappears
  the case moves to 已解决, when it returns the case reopens.
- manual: reported by a planner with type/material/factory/risk/expected
  impact date/description. Manual cases may be closed by an authorised
  actor with a mandatory reason, and may link a production order so they
  enter the same impact -> plan -> approval -> execution loop.

Lifecycle: 待处理 -> 分析中 -> 处置中 -> 已解决 -> 已关闭
(every transition is recorded in exception_events and audit_logs).
"""
from __future__ import annotations

import datetime as dt
import json

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import (
    AuditLog, ExceptionCase, ExceptionEvent, Factory, Material, Plan,
    ProductionOrder,
)

STATUSES = ("待处理", "分析中", "处置中", "已解决", "已关闭")
OPEN_STATUSES = ("待处理", "分析中", "处置中")
RISK_LEVELS = ("高", "中", "低")
# No real login system exists yet; actor is a plain string (same limit as
# plan approval). Only these actors may close a case.
CLOSE_ACTORS = {"manager", "admin"}
SOURCE_LABEL = {"system": "系统自动检测", "manual": "人工上报"}

# Allowed manual transitions via the transition endpoint. Closing goes
# through close_case (reason + permission); system resolution goes
# through recalculation, never through this table.
TRANSITIONS: dict[str, set[str]] = {
    "待处理": {"分析中", "处置中"},
    "分析中": {"待处理", "处置中"},
    "处置中": {"分析中", "已解决"},
    "已解决": {"处置中"},
    "已关闭": set(),
}


class ExceptionError(ValueError):
    pass


class PermissionDenied(ExceptionError):
    pass


def _event(session: Session, case: ExceptionCase, actor: str, action: str,
           from_status: str, to_status: str, note: str = "") -> None:
    session.add(ExceptionEvent(
        case_id=case.id, actor=actor, action=action,
        from_status=from_status, to_status=to_status, note=note))
    session.add(AuditLog(
        actor=actor, action=f"exception.{action}", entity=case.code,
        detail=note or f"{from_status} -> {to_status}"))


def _set_status(session: Session, case: ExceptionCase, actor: str,
                action: str, to_status: str, note: str = "") -> None:
    if case.status == to_status:
        return
    from_status = case.status
    case.status = to_status
    session.flush()
    _event(session, case, actor, action, from_status, to_status, note)


def case_to_dict(session: Session, case: ExceptionCase,
                 derived: dict | None = None) -> dict:
    snapshot = {}
    try:
        snapshot = json.loads(case.snapshot or "{}")
    except json.JSONDecodeError:
        snapshot = {}
    row = {
        "id": case.code,
        "source": case.source,
        "source_label": SOURCE_LABEL.get(case.source, case.source),
        "type": case.type,
        "material_code": case.material.code if case.material else snapshot.get("material_code"),
        "material_name": case.material.name if case.material else snapshot.get("material_name"),
        "unit": case.material.unit if case.material else snapshot.get("unit"),
        "factory_code": case.factory.code if case.factory else snapshot.get("factory_code"),
        "factory_name": case.factory.name if case.factory else snapshot.get("factory_name", "全部工厂"),
        "order_code": case.order.code if case.order else snapshot.get("order_code"),
        "risk_level": case.risk_level,
        "status": case.status,
        "description": case.description,
        "reporter": case.reporter,
        "expected_impact_date": (case.expected_impact_date.isoformat()
                                 if case.expected_impact_date else None),
        "discovered_date": (case.discovered_date.isoformat()
                            if case.discovered_date else None),
        "due_date": snapshot.get("due_date"),
        "net_shortage": snapshot.get("net_shortage"),
        "purchase_order_code": snapshot.get("purchase_order_code"),
        "supplier_name": snapshot.get("supplier_name"),
        "eta": snapshot.get("eta"),
        "substitute_code": snapshot.get("substitute_code"),
        "substitute_name": snapshot.get("substitute_name"),
        "close_reason": case.close_reason,
        "closed_by": case.closed_by,
        "created_at": case.created_at.isoformat() if case.created_at else None,
        "updated_at": case.updated_at.isoformat() if case.updated_at else None,
    }
    if derived:
        for key in ("net_shortage", "due_date", "eta", "risk_level"):
            if derived.get(key) is not None:
                row[key] = derived[key]
    return row


def history(session: Session, case: ExceptionCase) -> list[dict]:
    rows = session.scalars(select(ExceptionEvent).where(
        ExceptionEvent.case_id == case.id).order_by(ExceptionEvent.id))
    return [{"id": r.id, "actor": r.actor, "action": r.action,
             "from_status": r.from_status, "to_status": r.to_status,
             "note": r.note, "created_at": r.created_at.isoformat()}
            for r in rows]


def get_case(session: Session, code: str) -> ExceptionCase:
    case = session.scalar(select(ExceptionCase).where(
        ExceptionCase.code == code))
    if case is None:
        raise ExceptionError(f"异常不存在: {code}")
    return case


def _lookup(session: Session, model, code: str, label: str):
    obj = session.scalar(select(model).where(model.code == code))
    if obj is None:
        raise ExceptionError(f"{label}不存在: {code}")
    return obj


def create_manual(session: Session, *, type: str, material_code: str,
                  factory_code: str, risk_level: str = "中",
                  expected_impact_date: dt.date | None = None,
                  description: str = "", reporter: str = "planner",
                  order_code: str | None = None,
                  idempotency_key: str | None = None,
                  discovered_date: dt.date | None = None,
                  ) -> tuple[ExceptionCase, bool]:
    """Create a manual case. Returns (case, created).

    A repeated submit with the same idempotency_key returns the existing
    case instead of creating a duplicate.
    """
    if idempotency_key:
        existing = session.scalar(select(ExceptionCase).where(
            ExceptionCase.idempotency_key == idempotency_key))
        if existing is not None:
            return existing, False
    if not type.strip():
        raise ExceptionError("异常类型不能为空")
    if risk_level not in RISK_LEVELS:
        raise ExceptionError(f"风险等级不合法: {risk_level}")
    if not description.strip():
        raise ExceptionError("情况说明不能为空")
    material = _lookup(session, Material, material_code, "物料")
    factory = _lookup(session, Factory, factory_code, "工厂")
    order = None
    if order_code:
        order = _lookup(session, ProductionOrder, order_code, "生产订单")
        if order.factory_id != factory.id:
            raise ExceptionError(
                f"生产订单 {order_code} 不属于 {factory.name}，不能关联")
    seq = (session.scalar(select(func.count(ExceptionCase.id)).where(
        ExceptionCase.source == "manual")) or 0) + 1
    code = f"EXC-MAN-{seq:04d}"
    while session.scalar(select(ExceptionCase).where(
            ExceptionCase.code == code)) is not None:
        seq += 1
        code = f"EXC-MAN-{seq:04d}"
    case = ExceptionCase(
        code=code, source="manual", type=type.strip(),
        material_id=material.id, factory_id=factory.id,
        order_id=order.id if order else None,
        risk_level=risk_level, status="待处理",
        description=description.strip(), reporter=reporter,
        expected_impact_date=expected_impact_date,
        discovered_date=discovered_date or dt.date.today(),
        idempotency_key=idempotency_key or None,
        snapshot=json.dumps({"due_date": order.due_date.isoformat()
                             if order else None}, ensure_ascii=False))
    session.add(case)
    session.flush()
    _event(session, case, reporter, "reported", "", "待处理",
           f"人工上报: {type.strip()} {material.code} {factory.name}")
    session.commit()
    session.refresh(case)
    return case, True


def transition(session: Session, code: str, actor: str, to_status: str,
               note: str = "") -> ExceptionCase:
    case = get_case(session, code)
    if to_status not in STATUSES:
        raise ExceptionError(f"状态不合法: {to_status}")
    if to_status == "已关闭":
        raise ExceptionError("关闭异常请使用关闭接口并填写关闭原因")
    if case.source == "system" and to_status == "已解决":
        raise ExceptionError(
            "系统自动检测异常不能手动标记已解决；处置后重新计算，"
            "条件消除会自动更新为已解决")
    if to_status not in TRANSITIONS[case.status]:
        raise ExceptionError(
            f"状态不允许从 {case.status} 直接变为 {to_status}")
    _set_status(session, case, actor, "transition", to_status, note)
    if to_status != "已解决":
        case.auto_resolved = False
    session.commit()
    session.refresh(case)
    return case


def close_case(session: Session, code: str, actor: str,
               reason: str) -> ExceptionCase:
    case = get_case(session, code)
    if not reason.strip():
        raise ExceptionError("关闭原因不能为空")
    if actor not in CLOSE_ACTORS:
        raise PermissionDenied(
            f"操作人 {actor} 无关闭权限，请由供应链经理关闭")
    if case.status == "已关闭":
        raise ExceptionError("异常已经关闭，不能重复关闭")
    if case.source == "system" and case.status != "已解决":
        raise ExceptionError(
            "系统自动检测异常不能直接关闭；请先处置，重新计算确认"
            "条件消除并变为已解决后再归档关闭")
    case.close_reason = reason.strip()
    case.closed_by = actor
    _set_status(session, case, actor, "closed", "已关闭", reason.strip())
    session.commit()
    session.refresh(case)
    return case


def mark_analyzing(session: Session, code: str, actor: str) -> ExceptionCase:
    case = get_case(session, code)
    if case.status == "待处理":
        _set_status(session, case, actor, "analyze", "分析中", "开始影响分析")
        session.commit()
        session.refresh(case)
    elif case.status in ("已解决", "已关闭"):
        raise ExceptionError(f"异常已{case.status[1:]}，不能再分析")
    return case


def mark_disposing(session: Session, code: str, actor: str,
                   note: str = "生成处置方案") -> ExceptionCase:
    case = get_case(session, code)
    if case.status in ("待处理", "分析中"):
        _set_status(session, case, actor, "dispose", "处置中", note)
        case.auto_resolved = False
        session.commit()
        session.refresh(case)
    elif case.status in ("已解决", "已关闭"):
        raise ExceptionError(f"异常已{case.status[1:]}，不能再生成处置方案")
    return case


def sync_system_cases(session: Session, derived_rows: list[dict],
                      order_shortages: dict[str, list[str]] | None = None,
                      ) -> list[dict]:
    """Synchronise persisted cases with freshly derived system exceptions.

    derived_rows: rows from the read model, each with id/type/material/
    factory/order/risk/net_shortage fields. Returns unified case rows
    (system + manual) sorted by risk then code.
    """
    derived_by_code = {r["id"]: r for r in derived_rows}
    materials = {m.code: m for m in session.scalars(select(Material))}
    factories = {f.code: f for f in session.scalars(select(Factory))}
    orders = {o.code: o for o in session.scalars(select(ProductionOrder))}
    plan_status_by_order: dict[str, set[str]] = {}
    executed_full_orders: set[str] = set()
    for plan in session.scalars(select(Plan)):
        plan_status_by_order.setdefault(plan.order.code, set()).add(plan.status)
        # An executed plan whose simulation restored full producible qty
        # is the verification step: substitute cover is not visible to
        # raw MRP leaf shortage, so resolution keys off the executed
        # plan result, not only off the shortage disappearing.
        if (plan.status == "EXECUTED" and plan.planned_qty
                and plan.producible_after >= plan.planned_qty):
            executed_full_orders.add(plan.order.code)

    cases = {c.code: c for c in session.scalars(select(ExceptionCase))}

    for code, row in derived_by_code.items():
        material = materials.get(row.get("material_code"))
        factory = factories.get(row.get("factory_code"))
        order = orders.get(row.get("order_code"))
        snapshot = json.dumps({
            "material_code": row.get("material_code"),
            "material_name": row.get("material_name"),
            "unit": row.get("unit"),
            "factory_code": row.get("factory_code"),
            "factory_name": row.get("factory_name"),
            "order_code": row.get("order_code"),
            "net_shortage": row.get("net_shortage"),
            "due_date": row.get("due_date"),
            "purchase_order_code": row.get("purchase_order_code"),
            "supplier_name": row.get("supplier_name"),
            "eta": row.get("eta"),
            "substitute_code": row.get("substitute_code"),
            "substitute_name": row.get("substitute_name"),
        }, ensure_ascii=False)
        case = cases.get(code)
        if case is None:
            case = ExceptionCase(
                code=code, source="system", type=row["type"],
                material_id=material.id if material else None,
                factory_id=factory.id if factory else None,
                order_id=order.id if order else None,
                risk_level=row["risk_level"], status="待处理",
                description="系统根据物料缺口、采购交期与替代料状态自动检测",
                reporter="system",
                discovered_date=dt.date.fromisoformat(row["discovered_date"])
                if row.get("discovered_date") else None,
                snapshot=snapshot)
            session.add(case)
            session.flush()
            cases[code] = case
            _event(session, case, "system", "detected", "", "待处理",
                   f"系统自动检测: {row['type']}")
        else:
            case.type = row["type"]
            case.risk_level = row["risk_level"]
            case.snapshot = snapshot
            if material:
                case.material_id = material.id
            if factory:
                case.factory_id = factory.id
            if order:
                case.order_id = order.id
            if (case.status in ("已解决", "已关闭")
                    and row.get("order_code") not in executed_full_orders):
                case.close_reason = ""
                case.closed_by = None
                case.auto_resolved = False
                _set_status(session, case, "system", "reopened", "待处理",
                            "重新计算后异常条件再次出现，自动重新打开")
        if (case.status in OPEN_STATUSES
                and row.get("order_code") in executed_full_orders):
            case.auto_resolved = True
            _set_status(session, case, "system", "resolved", "已解决",
                        "处置方案已执行，验证可生产数量已恢复至计划数量")
            continue
        # Plans in flight move an open system case into 处置中.
        if case.status in ("待处理", "分析中") and row.get("order_code"):
            statuses = plan_status_by_order.get(row["order_code"], set())
            if statuses & {"DRAFT", "VALIDATED", "PENDING_APPROVAL",
                           "APPROVED", "EXECUTED"}:
                _set_status(session, case, "system", "dispose", "处置中",
                            "关联订单已有处置方案")

    # System cases whose condition disappeared resolve by recalculation.
    for case in list(cases.values()):
        if case.source != "system" or case.code in derived_by_code:
            continue
        if case.status in OPEN_STATUSES:
            case.auto_resolved = True
            _set_status(session, case, "system", "resolved", "已解决",
                        "重新计算后异常条件已消除")

    # Manual cases linked to an order resolve once an executed plan has
    # cleared that material's shortage; a rollback reopens them.
    if order_shortages is not None:
        for case in list(cases.values()):
            if case.source != "manual" or not case.order or not case.material:
                continue
            shortage = case.material.code in order_shortages.get(
                case.order.code, [])
            executed_full = case.order.code in executed_full_orders
            if case.status == "处置中" and executed_full:
                case.auto_resolved = True
                _set_status(session, case, "system", "resolved", "已解决",
                            "处置方案已执行，验证可生产数量已恢复至计划数量")
            elif (case.status == "已解决" and case.auto_resolved
                    and shortage and not executed_full):
                case.auto_resolved = False
                _set_status(session, case, "system", "reopened", "处置中",
                            "重新计算后该物料缺口再次出现")

    session.commit()
    rank = {"高": 0, "中": 1, "低": 2}
    rows = [case_to_dict(session, c, derived_by_code.get(c.code))
            for c in cases.values()]
    rows.sort(key=lambda r: (r["status"] in ("已解决", "已关闭"),
                             rank.get(r["risk_level"], 3), r["id"]))
    return rows

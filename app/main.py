"""SupplyMind API (Phase 1-3 surface: overview, BOM, impact, integrity).

No LLM API key is required for any endpoint here; all numbers come from
app.engine. Approval/execution endpoints arrive in Phase 5.
"""
from __future__ import annotations

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .db import init_db, make_engine
from .engine import CycleError, DataIntegrityError, ImpactAnalyzer
from .models import Factory, Material, ProductionOrder, PurchaseOrder
from .seed import seed

engine = make_engine()
SessionLocal = init_db(engine)
# Startup audit recovery: one idempotent scan for stale LLM
# reservations left by a crashed process (never-sent -> released,
# sent-but-unknown -> unknown, reserved cost kept in daily ledger).
# Non-fatal: failure leaves rows reserved/conservative and the
# deterministic service still starts. No scheduler involved.
from .llm.audit import startup_audit_recovery  # noqa: E402

_startup_audit_recovery = startup_audit_recovery(SessionLocal)
with SessionLocal() as _s:
    seed(_s)

app = FastAPI(title="SupplyMind", version="0.1.0",
              description="AI-driven supply chain resilience platform (synthetic demo data)")


def get_session():
    with SessionLocal() as session:
        yield session


# Stage 3D-A clarification rate limits. In-process sliding window:
# single-process protection only, NOT distributed rate limiting.
from .ratelimit import SlidingWindowLimiter  # noqa: E402

_clarification_start_limiter = SlidingWindowLimiter(
    limit=10, window_seconds=60)
_clarification_answer_limiter = SlidingWindowLimiter(
    limit=20, window_seconds=60)
_clarification_get_limiter = SlidingWindowLimiter(
    limit=60, window_seconds=60)


def _rate_limit(limiter: SlidingWindowLimiter, request: Request,
                actor: str) -> None:
    client = request.client.host if request.client else "unknown"
    if not limiter.allow(f"{client}|{actor or ''}"):
        raise HTTPException(429, "请求过于频繁，请稍后再试")


def _material(session: Session, code: str) -> Material:
    mat = session.scalar(select(Material).where(Material.code == code))
    if mat is None:
        raise HTTPException(404, f"物料不存在: {code}")
    return mat


@app.get("/health")
def health(session: Session = Depends(get_session)):
    import os
    return {"status": "ok", "materials": session.scalar(select(func.count(Material.id))),
            "llm_required": False,
            "llm_configured": bool(os.getenv("SUPPLYMIND_LLM_API_KEY"))}


@app.get("/overview")
def overview(session: Session = Depends(get_session)):
    analyzer = ImpactAnalyzer(session)
    orders = list(session.scalars(select(ProductionOrder).where(
        ProductionOrder.status.in_(["planned", "released"]))))
    return {
        "factories": [{"code": f.code, "name": f.name, "city": f.city}
                      for f in session.scalars(select(Factory))],
        "open_purchase_orders": session.scalar(select(func.count(PurchaseOrder.id)).where(
            PurchaseOrder.status == "open")),
        "orders": [analyzer.analyze_order(o) for o in orders],
        "integrity_issues": analyzer.integrity_check(),
    }


@app.get("/bom/{code}/expand")
def expand(code: str, qty: float = 1.0, session: Session = Depends(get_session)):
    mat = _material(session, code)
    try:
        reqs = ImpactAnalyzer(session).bom.expand(mat.id, qty)
    except (CycleError, DataIntegrityError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"product": code, "qty": qty, "requirements": [
        {"code": r.code, "name": r.name, "kind": r.kind, "unit": r.unit,
         "gross_qty": r.gross_qty, "level": r.level, "paths": r.paths} for r in reqs]}


@app.get("/orders/{code}/impact")
def order_impact(code: str, session: Session = Depends(get_session)):
    order = session.scalar(select(ProductionOrder).where(ProductionOrder.code == code))
    if order is None:
        raise HTTPException(404, f"生产订单不存在: {code}")
    try:
        return ImpactAnalyzer(session).analyze_order(order)
    except (CycleError, DataIntegrityError) as exc:
        raise HTTPException(422, str(exc)) from exc


class DelayRequest(BaseModel):
    material_code: str
    delay_days: int = Field(ge=0, le=365)


@app.post("/events/supplier-delay/analyze")
def supplier_delay(req: DelayRequest, session: Session = Depends(get_session)):
    mat = _material(session, req.material_code)
    try:
        return ImpactAnalyzer(session).analyze_supplier_delay(mat.id, req.delay_days)
    except (CycleError, DataIntegrityError) as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/integrity")
def integrity(session: Session = Depends(get_session)):
    return {"issues": ImpactAnalyzer(session).integrity_check()}


# ---------- Phase 4/5: plans, approval, execution, rollback ----------
from . import workflow  # noqa: E402
from .models import AuditLog, Plan  # noqa: E402
from .plans import (PlanError, PlanGenerator,
                    generate_and_persist_idempotent, plan_to_dict)  # noqa: E402


class PlanGenerateRequest(BaseModel):
    created_by: str = Field(default="planner", min_length=1)
    persist: bool = True
    # Stage D-2: one key per generation intent; replay returns the
    # original batch instead of stacking duplicate drafts.
    idempotency_key: str | None = Field(default=None, max_length=128)


class TransitionRequest(BaseModel):
    actor: str = Field(min_length=1)
    expected_version: int | None = None
    reason: str = ""


class ExecuteRequest(BaseModel):
    actor: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    expected_version: int | None = None


def _order(session: Session, code: str) -> ProductionOrder:
    order = session.scalar(select(ProductionOrder).where(
        ProductionOrder.code == code))
    if order is None:
        raise HTTPException(404, f"生产订单不存在: {code}")
    return order


def _workflow_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except workflow.ConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (workflow.WorkflowError, PlanError) as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/orders/{code}/plans/generate")
def generate_plans(code: str, req: PlanGenerateRequest,
                   session: Session = Depends(get_session)):
    order = _order(session, code)
    try:
        if req.persist:
            plans, replayed = generate_and_persist_idempotent(
                session, order, created_by=req.created_by,
                idempotency_key=req.idempotency_key, scope=f"order:{code}")
            if not plans:
                return {"order_code": code, "plans": [],
                        "idempotent_replay": replayed,
                        "message": "无叶子物料缺口，无需处置方案"}
            return {"order_code": code, "idempotent_replay": replayed,
                    "message": ("该生成请求已处理，未重复生成方案"
                                if replayed else None),
                    "plans": [plan_to_dict(session, p) for p in plans]}
        candidates = PlanGenerator(session).generate(order)
        if not candidates:
            return {"order_code": code, "plans": [],
                    "message": "无叶子物料缺口，无需处置方案"}
        return {"order_code": code, "plans": candidates}
    except (CycleError, DataIntegrityError, PlanError) as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/plans")
def list_plans(status: str | None = None, session: Session = Depends(get_session)):
    query = select(Plan).order_by(Plan.id.desc())
    if status:
        query = query.where(Plan.status == status)
    return {"plans": [plan_to_dict(session, p) for p in session.scalars(query)]}


@app.get("/plans/{plan_id}")
def get_plan(plan_id: int, session: Session = Depends(get_session)):
    plan = session.get(Plan, plan_id)
    if plan is None:
        raise HTTPException(404, f"方案不存在: id={plan_id}")
    return plan_to_dict(session, plan)


@app.post("/plans/{plan_id}/validate")
def validate_plan(plan_id: int, req: TransitionRequest,
                  session: Session = Depends(get_session)):
    plan = _workflow_call(workflow.validate_plan, session, plan_id, req.actor,
                          req.expected_version)
    return plan_to_dict(session, plan)


@app.post("/plans/{plan_id}/submit")
def submit_plan(plan_id: int, req: TransitionRequest,
                session: Session = Depends(get_session)):
    plan = _workflow_call(workflow.submit_plan, session, plan_id, req.actor,
                          req.expected_version)
    return plan_to_dict(session, plan)


@app.post("/plans/{plan_id}/approve")
def approve_plan(plan_id: int, req: TransitionRequest,
                 session: Session = Depends(get_session)):
    plan = _workflow_call(workflow.approve_plan, session, plan_id, req.actor,
                          req.expected_version)
    return plan_to_dict(session, plan)


@app.post("/plans/{plan_id}/reject")
def reject_plan(plan_id: int, req: TransitionRequest,
                session: Session = Depends(get_session)):
    plan = _workflow_call(workflow.reject_plan, session, plan_id, req.actor,
                          req.reason, req.expected_version)
    return plan_to_dict(session, plan)


@app.post("/plans/{plan_id}/execute")
def execute_plan(plan_id: int, req: ExecuteRequest,
                 session: Session = Depends(get_session)):
    result = _workflow_call(workflow.execute_plan, session, plan_id,
                            req.actor, req.idempotency_key,
                            req.expected_version)
    _sync_exceptions(session)
    return result


@app.post("/plans/{plan_id}/rollback")
def rollback_plan(plan_id: int, req: ExecuteRequest,
                  session: Session = Depends(get_session)):
    result = _workflow_call(workflow.rollback_plan, session, plan_id,
                            req.actor, req.idempotency_key,
                            req.expected_version)
    _sync_exceptions(session)
    return result


@app.get("/audit-logs")
def audit_logs(limit: int = 100, session: Session = Depends(get_session)):
    rows = session.scalars(select(AuditLog).order_by(
        AuditLog.id.desc()).limit(max(0, min(limit, 500))))
    return {"logs": [{"id": r.id, "actor": r.actor, "action": r.action,
                      "entity": r.entity, "detail": r.detail,
                      "created_at": r.created_at.isoformat()} for r in rows]}


# ---------- Phase 6/7: rule agent (no key) + dashboard ----------
from pathlib import Path  # noqa: E402

from fastapi.responses import FileResponse  # noqa: E402

from .agent import EXAMPLES, RuleAgent  # noqa: E402
from .models import ExecutionRecord  # noqa: E402

_DASHBOARD = Path(__file__).parent / "static" / "index.html"


@app.get("/", include_in_schema=False)
@app.get("/dashboard", include_in_schema=False)
def dashboard():
    """Static HTML/JS dashboard (not React; see README). Data via JSON APIs."""
    return FileResponse(_DASHBOARD, media_type="text/html")


class AgentRequest(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    persist_plans: bool = False
    created_by: str = Field(default="agent", min_length=1)


@app.get("/agent/capabilities")
def agent_capabilities():
    import os
    configured = bool(os.getenv("SUPPLYMIND_LLM_API_KEY"))
    return {"llm_required": False, "mode": "rule_based",
            "llm_extraction_configured": configured,
            "llm_extraction_mode": ("provider" if configured
                                    else "null_fallback"),
            "llm_explanation_configured": configured,
            "llm_explanation_mode": ("provider" if configured
                                     else "template_fallback"),
            "intents": ["supplier_delay", "order_impact", "generate_plans",
                        "bom_expand", "overview", "integrity_check"],
            "examples": EXAMPLES,
            "note": "数字全部由 engine/plans 确定性计算；无法解析时明确返回不支持；"
                    "无 Key 时 LLM 抽取明确回退，不伪造模型结果"}


class LLMExtractRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    known_context: dict | None = None


@app.post("/llm/extract-exception")
def llm_extract_exception(req: LLMExtractRequest,
                          session: Session = Depends(get_session)):
    """Read-only structured extraction; never creates business records."""
    from .llm import extract_exception
    return extract_exception(session, req.text,
                             known_context=req.known_context)


class LLMClarificationStartRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    known_context: dict | None = None
    # Actor label for session ownership consistency only; this is
    # not authentication (there is no login system).
    actor: str = Field(default="", max_length=64)


class LLMClarificationAnswerRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    actor: str = Field(default="", max_length=64)
    idempotency_key: str | None = Field(default=None, max_length=128)


@app.post("/llm/clarification/start")
def llm_clarification_start(req: LLMClarificationStartRequest,
                            request: Request,
                            session: Session = Depends(get_session)):
    """Start bounded (max 2 answer rounds) slot clarification.

    Read-only w.r.t. business records: never creates an exception,
    plan, approval, or inventory change.
    """
    from .llm import start_clarification
    _rate_limit(_clarification_start_limiter, request, req.actor)
    try:
        return start_clarification(session, req.text,
                                   known_context=req.known_context,
                                   actor=req.actor)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/llm/clarification/{code}/answer")
def llm_clarification_answer(code: str,
                             req: LLMClarificationAnswerRequest,
                             request: Request,
                             session: Session = Depends(get_session)):
    from .llm import (ClarificationConflict, ClarificationExpired,
                      answer_clarification)
    _rate_limit(_clarification_answer_limiter, request, req.actor)
    try:
        return answer_clarification(
            session, code, req.text, actor=req.actor,
            idempotency_key=req.idempotency_key
            or request.headers.get("idempotency-key"))
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ClarificationConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ClarificationExpired as exc:
        raise HTTPException(410, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/llm/clarification/{code}")
def llm_clarification_get(code: str, request: Request,
                          actor: str = "",
                          session: Session = Depends(get_session)):
    from .llm import ClarificationExpired, get_clarification
    _rate_limit(_clarification_get_limiter, request, actor)
    try:
        return get_clarification(session, code, actor=actor)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ClarificationExpired as exc:
        raise HTTPException(410, str(exc)) from exc


@app.post("/agent/ask")
def agent_ask(req: AgentRequest, session: Session = Depends(get_session)):
    try:
        return RuleAgent(session).ask(req.text, persist_plans=req.persist_plans,
                                      created_by=req.created_by)
    except (CycleError, DataIntegrityError, PlanError) as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/executions")
def executions(limit: int = 100, session: Session = Depends(get_session)):
    rows = session.scalars(select(ExecutionRecord).order_by(
        ExecutionRecord.id.desc()).limit(max(0, min(limit, 500))))
    return {"records": [{"id": r.id, "plan_id": r.plan_id, "kind": r.kind,
                          "actor": r.actor,
                          "idempotency_key": r.idempotency_key,
                          "created_at": r.created_at.isoformat()}
                         for r in rows]}


# ---------- ERP workbench read models ----------
# Read-only aggregates for the operations UI. Every number below is
# derived from production orders, inventory, purchase orders, plans and
# the impact engine; nothing is seeded for display purposes.
from .models import (  # noqa: E402
    BomItem, Inventory, ProductionLine, Substitute, Supplier,
)
from .seed import BASE_DATE  # noqa: E402


def _factory_dict(factory: Factory) -> dict:
    return {"code": factory.code, "name": factory.name, "city": factory.city}


def _order_rows(session: Session) -> list[dict]:
    analyzer = ImpactAnalyzer(session)
    rows = []
    orders = session.scalars(
        select(ProductionOrder).order_by(ProductionOrder.priority,
                                         ProductionOrder.due_date))
    for order in orders:
        row = {
            "order_code": order.code,
            "factory_code": order.factory.code,
            "factory_name": order.factory.name,
            "line_code": order.line.code if order.line else None,
            "line_name": order.line.name if order.line else None,
            "product_code": order.product.code,
            "product_name": order.product.name,
            "planned_qty": order.qty,
            "due_date": order.due_date.isoformat(),
            "priority": order.priority,
            "status": order.status,
        }
        if order.status in ("planned", "released"):
            impact = analyzer.analyze_order(order)
            row.update({
                "producible_qty": impact["producible_qty"],
                "gap_qty": max(0.0, order.qty - impact["producible_qty"]),
                "at_risk": impact["at_risk"],
                "leaf_shortages": impact["leaf_shortages"],
                "shortage_materials": impact["shortage_materials"],
            })
        else:
            row.update({"producible_qty": None, "gap_qty": None,
                        "at_risk": False, "leaf_shortages": [],
                        "shortage_materials": []})
        rows.append(row)
    return rows


def _purchase_rows(session: Session, order_rows: list[dict]) -> list[dict]:
    # A purchase order is delivery-critical when it arrives after the due
    # date of an open production order at the same factory that is short
    # of the purchased material.
    rows = []
    for po in session.scalars(select(PurchaseOrder).order_by(PurchaseOrder.eta)):
        affected = [o for o in order_rows
                    if o["factory_code"] == po.factory.code
                    and po.material.code in o["leaf_shortages"]
                    and po.eta.isoformat() > o["due_date"]]
        rows.append({
            "code": po.code,
            "supplier_code": po.supplier.code,
            "supplier_name": po.supplier.name,
            "supplier_reliability": po.supplier.reliability,
            "factory_code": po.factory.code,
            "factory_name": po.factory.name,
            "material_code": po.material.code,
            "material_name": po.material.name,
            "unit": po.material.unit,
            "qty": po.qty,
            "received_qty": po.qty if po.status == "received" else 0.0,
            "eta": po.eta.isoformat(),
            "status": po.status,
            "unit_price": po.unit_price,
            "delivery_risk": bool(affected) and po.status == "open",
            "affected_orders": [o["order_code"] for o in affected],
        })
    return rows


def _derived_exception_rows(session: Session, order_rows: list[dict],
                            purchase_rows: list[dict]) -> list[dict]:
    exceptions = []
    analyzer = ImpactAnalyzer(session)
    orders = {o.code: o for o in session.scalars(select(ProductionOrder))}
    for row in order_rows:
        if not row["at_risk"]:
            continue
        impact = analyzer.analyze_order(orders[row["order_code"]])
        for mat in impact["materials"]:
            if not mat["is_leaf"] or mat["net_shortage"] <= 0:
                continue
            fill = (row["producible_qty"] / row["planned_qty"]
                    if row["planned_qty"] else 1.0)
            exceptions.append({
                "id": f"EXC-{row['order_code']}-{mat['code']}",
                "type": "物料短缺",
                "material_code": mat["code"],
                "material_name": mat["name"],
                "unit": mat["unit"],
                "net_shortage": mat["net_shortage"],
                "order_code": row["order_code"],
                "factory_code": row["factory_code"],
                "factory_name": row["factory_name"],
                "risk_level": "高" if fill < 0.8 else "中",
                "discovered_date": BASE_DATE.isoformat(),
                "due_date": row["due_date"],
                "status": "待处理",
            })
    for po in purchase_rows:
        if not po["delivery_risk"]:
            continue
        for order_code in po["affected_orders"]:
            exceptions.append({
                "id": f"EXC-{po['code']}-{order_code}",
                "type": "采购到货延迟",
                "material_code": po["material_code"],
                "material_name": po["material_name"],
                "unit": po["unit"],
                "net_shortage": None,
                "purchase_order_code": po["code"],
                "supplier_name": po["supplier_name"],
                "eta": po["eta"],
                "order_code": order_code,
                "factory_code": po["factory_code"],
                "factory_name": po["factory_name"],
                "risk_level": "高",
                "discovered_date": BASE_DATE.isoformat(),
                "due_date": next(o["due_date"] for o in order_rows
                                 if o["order_code"] == order_code),
                "status": "待处理",
            })
    for sub in session.scalars(select(Substitute).where(
            Substitute.validated.is_(False))):
        exceptions.append({
            "id": f"EXC-SUB-{sub.material.code}-{sub.substitute.code}",
            "type": "替代料未验证",
            "material_code": sub.material.code,
            "material_name": sub.material.name,
            "substitute_code": sub.substitute.code,
            "substitute_name": sub.substitute.name,
            "unit": sub.material.unit,
            "net_shortage": None,
            "order_code": None,
            "factory_code": None,
            "factory_name": "全部工厂",
            "risk_level": "中",
            "discovered_date": BASE_DATE.isoformat(),
            "due_date": None,
            "status": "待处理",
        })
    rank = {"高": 0, "中": 1, "低": 2}
    exceptions.sort(key=lambda e: (rank[e["risk_level"]], e["id"]))
    return exceptions



def _exception_rows(session: Session, order_rows: list[dict],
                    purchase_rows: list[dict]) -> list[dict]:
    """Derived system exceptions synchronised into persisted cases,
    merged with manual reports (one lifecycle, history retained)."""
    from .exception_cases import sync_system_cases
    derived = _derived_exception_rows(session, order_rows, purchase_rows)
    shortages = {o["order_code"]: o["leaf_shortages"] for o in order_rows}
    return sync_system_cases(session, derived, shortages)


@app.get("/workbench")
def workbench(session: Session = Depends(get_session)):
    order_rows = _order_rows(session)
    purchase_rows = _purchase_rows(session, order_rows)
    exceptions = _exception_rows(session, order_rows, purchase_rows)
    plans = [plan_to_dict(session, p) for p in session.scalars(
        select(Plan).order_by(Plan.id.desc()))]
    pending = [p for p in plans if p["status"] == "PENDING_APPROVAL"]
    todos = [{
        "kind": "异常处理", "title": f"{e['type']} {e['material_code']}",
        "ref": e["id"], "order_code": e["order_code"],
        "risk_level": e["risk_level"], "status": e["status"],
    } for e in exceptions if e["status"] in ("待处理", "分析中")]
    todos += [{
        "kind": "方案审批", "title": p["title"], "ref": p["code"],
        "order_code": p["order_code"], "risk_level": "高",
        "status": "待审批",
    } for p in pending]
    return {
        "business_date": BASE_DATE.isoformat(),
        "factories": [_factory_dict(f) for f in session.scalars(
            select(Factory).order_by(Factory.code))],
        "kpis": {
            "open_exceptions": len([e for e in exceptions
                                    if e["status"] in ("待处理", "分析中", "处置中")]),
            "shortage_risk_orders": len([o for o in order_rows if o["at_risk"]]),
            "impacted_orders": len({e["order_code"] for e in exceptions
                                    if e["order_code"] and e["status"] in
                                    ("待处理", "分析中", "处置中")}),
            "pending_approvals": len(pending),
            "late_purchase_orders": len([p for p in purchase_rows
                                         if p["delivery_risk"]]),
        },
        "exceptions": exceptions,
        "delivery_risks": [o for o in order_rows if o["at_risk"]],
        "purchase_tracking": [p for p in purchase_rows
                              if p["status"] == "open"],
        "todos": todos,
        "integrity_issues": ImpactAnalyzer(session).integrity_check(),
    }


@app.get("/production-orders")
def production_orders(session: Session = Depends(get_session)):
    return {"orders": _order_rows(session)}


@app.get("/purchase-orders")
def purchase_orders(session: Session = Depends(get_session)):
    return {"purchase_orders": _purchase_rows(session, _order_rows(session))}


@app.get("/exceptions")
def exceptions(source: str | None = None, status: str | None = None,
               session: Session = Depends(get_session)):
    order_rows = _order_rows(session)
    rows = _exception_rows(session, order_rows,
                           _purchase_rows(session, order_rows))
    if source:
        rows = [r for r in rows if r["source"] == source]
    if status:
        rows = [r for r in rows if r["status"] == status]
    return {"exceptions": rows}


# ---------- exception reporting & lifecycle ----------
import datetime as _dt  # noqa: E402

from . import exception_cases as _exc  # noqa: E402


class ExceptionCreateRequest(BaseModel):
    type: str = Field(min_length=1, max_length=64)
    material_code: str = Field(min_length=1)
    factory_code: str = Field(min_length=1)
    risk_level: str = "中"
    expected_impact_date: _dt.date | None = None
    description: str = Field(min_length=1, max_length=2048)
    reporter: str = Field(default="planner", min_length=1)
    order_code: str | None = None
    idempotency_key: str | None = None


class ExceptionTransitionRequest(BaseModel):
    actor: str = Field(min_length=1)
    to_status: str = Field(min_length=1)
    note: str = ""


class ExceptionCloseRequest(BaseModel):
    actor: str = Field(min_length=1)
    reason: str = Field(min_length=1, max_length=1024)


class ExceptionActorRequest(BaseModel):
    actor: str = Field(min_length=1)
    # Used by plan generation (stage D-2); ignored by other actions.
    idempotency_key: str | None = Field(default=None, max_length=128)


def _exc_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except _exc.PermissionDenied as exc:
        raise HTTPException(403, str(exc)) from exc
    except _exc.ExceptionError as exc:
        status = 404 if "不存在" in str(exc) else 422
        raise HTTPException(status, str(exc)) from exc


def _sync_exceptions(session: Session) -> list[dict]:
    order_rows = _order_rows(session)
    return _exception_rows(session, order_rows,
                           _purchase_rows(session, order_rows))


def _exception_detail(session: Session, code: str) -> dict:
    _sync_exceptions(session)
    case = _exc_call(_exc.get_case, session, code)
    detail = _exc.case_to_dict(session, case)
    detail["history"] = _exc.history(session, case)
    detail["impact"] = None
    if case.order is not None:
        try:
            detail["impact"] = ImpactAnalyzer(session).analyze_order(case.order)
        except (CycleError, DataIntegrityError) as exc:
            raise HTTPException(422, str(exc)) from exc
    from .decision.trace import run_to_dict as _run_dict
    from .models import AgentRun as _AgentRun
    _latest = session.scalar(select(_AgentRun).where(
        _AgentRun.exception_case_id == case.id).order_by(_AgentRun.id.desc()))
    detail["latest_decision_run"] = _run_dict(session, _latest) if _latest else None
    detail["plans"] = [plan_to_dict(session, p) for p in session.scalars(
        select(Plan).where(Plan.order_id == case.order_id)
        .order_by(Plan.id.desc()))] if case.order_id else []
    return detail


@app.post("/exceptions", status_code=201)
def create_exception(req: ExceptionCreateRequest,
                     session: Session = Depends(get_session)):
    case, created = _exc_call(
        _exc.create_manual, session, type=req.type,
        material_code=req.material_code, factory_code=req.factory_code,
        risk_level=req.risk_level,
        expected_impact_date=req.expected_impact_date,
        description=req.description, reporter=req.reporter,
        order_code=req.order_code, idempotency_key=req.idempotency_key,
        discovered_date=BASE_DATE)
    detail = _exc.case_to_dict(session, case)
    detail["created"] = created
    detail["history"] = _exc.history(session, case)
    return detail


@app.get("/exceptions/{code}")
def get_exception(code: str, session: Session = Depends(get_session)):
    return _exception_detail(session, code)


@app.post("/exceptions/{code}/analyze")
def analyze_exception(code: str, req: ExceptionActorRequest,
                      session: Session = Depends(get_session)):
    _sync_exceptions(session)
    _exc_call(_exc.mark_analyzing, session, code, req.actor)
    return _exception_detail(session, code)


@app.post("/exceptions/{code}/transition")
def transition_exception(code: str, req: ExceptionTransitionRequest,
                         session: Session = Depends(get_session)):
    _sync_exceptions(session)
    _exc_call(_exc.transition, session, code, req.actor, req.to_status,
              req.note)
    return _exception_detail(session, code)


@app.post("/exceptions/{code}/close")
def close_exception(code: str, req: ExceptionCloseRequest,
                    session: Session = Depends(get_session)):
    _sync_exceptions(session)
    _exc_call(_exc.close_case, session, code, req.actor, req.reason)
    return _exception_detail(session, code)


@app.post("/exceptions/{code}/plans/generate")
def generate_exception_plans(code: str, req: ExceptionActorRequest,
                             session: Session = Depends(get_session)):
    _sync_exceptions(session)
    case = _exc_call(_exc.get_case, session, code)
    if case.order is None:
        raise HTTPException(
            422, "该异常未关联生产订单，不能生成处置方案；"
                 "请在上报时关联订单，或先处理关联订单的系统异常")
    _exc_call(_exc.mark_disposing, session, code, req.actor)
    try:
        plans, replayed = generate_and_persist_idempotent(
            session, case.order, created_by=req.actor,
            idempotency_key=req.idempotency_key, scope=f"exception:{code}")
    except (CycleError, DataIntegrityError, PlanError) as exc:
        raise HTTPException(422, str(exc)) from exc
    detail = _exception_detail(session, code)
    detail["generated_plans"] = [plan_to_dict(session, p) for p in plans]
    detail["idempotent_replay"] = replayed
    if replayed:
        detail["message"] = "该生成请求已处理，未重复生成方案"
    elif not plans:
        detail["message"] = "关联订单当前无叶子物料缺口，无需处置方案"
    return detail


@app.get("/materials")
def materials(session: Session = Depends(get_session)):
    analyzer = ImpactAnalyzer(session)
    rows = []
    for mat in session.scalars(select(Material).order_by(Material.code)):
        inventory = []
        for inv in session.scalars(select(Inventory).where(
                Inventory.material_id == mat.id)):
            inventory.append({
                "factory_code": inv.factory.code,
                "factory_name": inv.factory.name,
                "on_hand": inv.on_hand,
                "allocated": inv.allocated,
                "safety_stock": inv.safety_stock,
                "usable_stock": max(
                    0.0, inv.on_hand - inv.allocated - inv.safety_stock),
                "unit": inv.unit,
            })
        substitutes = [{
            "material_code": s.material.code,
            "substitute_code": s.substitute.code,
            "substitute_name": s.substitute.name,
            "ratio": s.ratio,
            "validated": s.validated,
        } for s in session.scalars(select(Substitute).where(
            Substitute.material_id == mat.id))]
        rows.append({
            "code": mat.code, "name": mat.name, "kind": mat.kind,
            "unit": mat.unit, "lead_time_days": mat.lead_time_days,
            "inventory": inventory,
            "total_usable_stock": sum(i["usable_stock"] for i in inventory),
            "substitutes": substitutes,
            "where_used": analyzer.bom.where_used(mat.id),
        })
    return {"materials": rows}


@app.get("/bom/{code}/tree")
def bom_tree(code: str, qty: float = 1.0, factory_code: str = "F-SH",
             session: Session = Depends(get_session)):
    root = _material(session, code)
    if qty < 0:
        raise HTTPException(422, "数量不能为负")
    factory = session.scalar(select(Factory).where(Factory.code == factory_code))
    if factory is None:
        raise HTTPException(404, f"工厂不存在: {factory_code}")
    analyzer = ImpactAnalyzer(session)
    try:
        analyzer.bom.assert_acyclic()
    except CycleError as exc:
        raise HTTPException(422, str(exc)) from exc
    inventory = {i.material_id: i for i in session.scalars(
        select(Inventory).where(Inventory.factory_id == factory.id))}

    def node(mat: Material, gross: float, level: int, path: str,
             qty_per: float | None, scrap_rate: float | None) -> dict:
        inv = inventory.get(mat.id)
        usable = (max(0.0, inv.on_hand - inv.allocated - inv.safety_stock)
                  if inv else 0.0)
        children = []
        for item in analyzer.bom.children.get(mat.id, []):
            child = analyzer.bom.materials.get(item.child_id)
            if child is None:
                raise HTTPException(
                    422, f"BOM 断链: parent={mat.code} child_id={item.child_id}")
            if item.unit != child.unit:
                raise HTTPException(
                    422, f"单位不一致: {child.code} BOM单位={item.unit} "
                         f"物料单位={child.unit}")
            child_gross = gross * item.qty_per * (1 + item.scrap_rate)
            children.append(node(child, child_gross, level + 1,
                                 f"{path} > {child.code}",
                                 item.qty_per, item.scrap_rate))
        return {
            "code": mat.code, "name": mat.name, "kind": mat.kind,
            "unit": mat.unit, "level": level, "qty_per": qty_per,
            "scrap_rate": scrap_rate, "gross_qty": gross,
            "usable_stock": usable,
            "net_qty": max(0.0, gross - usable) if level else 0.0,
            "path": path, "children": children,
        }

    return {"product": code, "qty": qty, "factory_code": factory_code,
            "factory_name": factory.name,
            "tree": node(root, qty, 0, root.code, None, None)}


# ---------- decision agent stage 1: dynamic orchestration + trace ----------
from .decision import replay_check as _replay_check  # noqa: E402
from .decision import run_decision as _run_decision  # noqa: E402
from .decision.trace import run_to_dict as _run_to_dict  # noqa: E402
from .models import AgentRun  # noqa: E402


class DecisionRunRequest(BaseModel):
    actor: str = Field(default="planner", min_length=1)
    persist_drafts: bool = False
    structured_params: dict | None = None
    idempotency_key: str | None = None
    optimization_mode: str = Field(default="legacy",
                                   pattern="^(legacy|pareto)$")
    preference: str = Field(default="balanced",
                            pattern="^(balanced|cost|lead|risk)$")
    budget_cap: float | None = Field(default=None, gt=0)
    lead_cap: float | None = Field(default=None, ge=0)
    risk_cap: float | None = Field(default=None, ge=0, le=1)
    use_llm_suggestions: bool = False
    use_llm_explanation: bool = False


@app.post("/exceptions/{code}/decision-runs", status_code=201)
def create_decision_run(code: str, req: DecisionRunRequest,
                        session: Session = Depends(get_session)):
    _sync_exceptions(session)
    try:
        llm_provider = None
        if req.use_llm_suggestions or req.use_llm_explanation:
            from .llm import provider_from_env
            llm_provider = provider_from_env(session_factory=SessionLocal)
        return _run_decision(
            session, code, actor=req.actor,
            persist_drafts=req.persist_drafts,
            structured_params=req.structured_params,
            idempotency_key=req.idempotency_key,
            optimization_mode=req.optimization_mode,
            preference=req.preference, budget_cap=req.budget_cap,
            lead_cap=req.lead_cap, risk_cap=req.risk_cap,
            llm_provider=llm_provider,
            use_llm_suggestions=req.use_llm_suggestions,
            use_llm_explanation=req.use_llm_explanation)
    except _exc.ExceptionError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.get("/exceptions/{code}/decision-runs")
def list_decision_runs(code: str, session: Session = Depends(get_session)):
    _sync_exceptions(session)
    case = _exc_call(_exc.get_case, session, code)
    runs = session.scalars(select(AgentRun).where(
        AgentRun.exception_case_id == case.id).order_by(AgentRun.id.desc()))
    return {"runs": [_run_to_dict(session, r) for r in runs]}


@app.get("/decision-runs/{run_code}")
def get_decision_run(run_code: str, session: Session = Depends(get_session)):
    run = session.scalar(select(AgentRun).where(AgentRun.code == run_code))
    if run is None:
        raise HTTPException(404, f"决策运行不存在: {run_code}")
    return _run_to_dict(session, run)


class ParetoExplanationRequest(BaseModel):
    untrusted_context: str = Field(default="", max_length=4000)


@app.post("/decision-runs/{run_code}/pareto-explanation")
def decision_run_pareto_explanation(
        run_code: str, req: ParetoExplanationRequest,
        session: Session = Depends(get_session)):
    """Explain server-persisted Pareto candidates from a decision run.

    Candidate metrics are never accepted from the client. Generation
    is read-only; without a key it returns the deterministic template.
    """
    import json

    run = session.scalar(select(AgentRun).where(AgentRun.code == run_code))
    if run is None:
        raise HTTPException(404, f"决策运行不存在: {run_code}")
    conclusion = json.loads(run.conclusion or "{}")
    optimizer_mode = conclusion.get("optimizer_mode")
    candidates = conclusion.get("candidates") or []
    if optimizer_mode != "pareto" or not candidates:
        raise HTTPException(
            422, "该运行未生成 Pareto 候选，不能生成 Pareto 解释"
                 f"（optimizer_mode={optimizer_mode or 'unknown'}）")
    from .llm import explain_pareto_candidates, provider_from_env
    try:
        explanation = explain_pareto_candidates(
            candidates, provider=provider_from_env(session_factory=SessionLocal),
            untrusted_context=req.untrusted_context)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"run_code": run_code, "optimizer_mode": optimizer_mode,
            "explanation": explanation}


@app.post("/decision-runs/{run_code}/replay-check")
def decision_replay_check(run_code: str,
                          session: Session = Depends(get_session)):
    run = session.scalar(select(AgentRun).where(AgentRun.code == run_code))
    if run is None:
        raise HTTPException(404, f"决策运行不存在: {run_code}")
    return _replay_check(session, run)

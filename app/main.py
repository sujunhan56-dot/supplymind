"""SupplyMind API (Phase 1-3 surface: overview, BOM, impact, integrity).

No LLM API key is required for any endpoint here; all numbers come from
app.engine. Approval/execution endpoints arrive in Phase 5.
"""
from __future__ import annotations

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .db import init_db, make_engine
from .engine import CycleError, DataIntegrityError, ImpactAnalyzer
from .models import Factory, Material, ProductionOrder, PurchaseOrder
from .seed import seed

engine = make_engine()
SessionLocal = init_db(engine)
with SessionLocal() as _s:
    seed(_s)

app = FastAPI(title="SupplyMind", version="0.1.0",
              description="AI-driven supply chain resilience platform (synthetic demo data)")


def get_session():
    with SessionLocal() as session:
        yield session


def _material(session: Session, code: str) -> Material:
    mat = session.scalar(select(Material).where(Material.code == code))
    if mat is None:
        raise HTTPException(404, f"物料不存在: {code}")
    return mat


@app.get("/health")
def health(session: Session = Depends(get_session)):
    return {"status": "ok", "materials": session.scalar(select(func.count(Material.id))),
            "llm_required": False}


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
from .plans import PlanError, PlanGenerator, plan_to_dict  # noqa: E402


class PlanGenerateRequest(BaseModel):
    created_by: str = Field(default="planner", min_length=1)
    persist: bool = True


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
        generator = PlanGenerator(session)
        candidates = generator.generate(order)
        if not candidates:
            return {"order_code": code, "plans": [],
                    "message": "无叶子物料缺口，无需处置方案"}
        if req.persist:
            plans = generator.persist(order, candidates, created_by=req.created_by)
            return {"order_code": code,
                    "plans": [plan_to_dict(session, p) for p in plans]}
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
    return _workflow_call(workflow.execute_plan, session, plan_id, req.actor,
                          req.idempotency_key, req.expected_version)


@app.post("/plans/{plan_id}/rollback")
def rollback_plan(plan_id: int, req: ExecuteRequest,
                  session: Session = Depends(get_session)):
    return _workflow_call(workflow.rollback_plan, session, plan_id, req.actor,
                          req.idempotency_key, req.expected_version)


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
    return {"llm_required": False, "mode": "rule_based",
            "intents": ["supplier_delay", "order_impact", "generate_plans",
                        "bom_expand", "overview", "integrity_check"],
            "examples": EXAMPLES,
            "note": "数字全部由 engine/plans 确定性计算；无法解析时明确返回不支持"}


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

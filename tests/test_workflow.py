"""Phase 5 workflow: approval gate, idempotency, concurrency, rollback."""
import pytest
from sqlalchemy import select

from app import workflow
from app.models import (
    AuditLog, Factory, Inventory, Material, ProductionOrder, PurchaseOrder,
)
from app.plans import PlanGenerator
from app.workflow import ConflictError, WorkflowError


@pytest.fixture()
def combined_plan(session):
    order = session.scalar(select(ProductionOrder).where(
        ProductionOrder.code == "WO-2027-001"))
    gen = PlanGenerator(session)
    plans = gen.persist(order, gen.generate(order), created_by="planner")
    return next(p for p in plans if p.strategy == "combined")


def _approve(session, plan):
    workflow.validate_plan(session, plan.id, "planner")
    workflow.submit_plan(session, plan.id, "planner")
    workflow.approve_plan(session, plan.id, "manager")
    session.refresh(plan)
    return plan


def _inv(session, factory_code, material_code):
    factory = session.scalar(select(Factory).where(Factory.code == factory_code))
    material = session.scalar(select(Material).where(Material.code == material_code))
    return session.scalar(select(Inventory).where(
        Inventory.factory_id == factory.id, Inventory.material_id == material.id))


def test_happy_path_state_machine(session, combined_plan):
    plan = _approve(session, combined_plan)
    assert plan.status == "APPROVED" and plan.approved_by == "manager"
    result = workflow.execute_plan(session, plan.id, "manager", "exec-1")
    assert result["status"] == "EXECUTED" and result["idempotent_replay"] is False
    session.refresh(plan)
    assert plan.status == "EXECUTED"
    result = workflow.rollback_plan(session, plan.id, "manager", "rb-1")
    assert result["status"] == "ROLLED_BACK"
    session.refresh(plan)
    assert plan.status == "ROLLED_BACK"


def test_unapproved_plan_cannot_execute(session, combined_plan):
    with pytest.raises(WorkflowError, match="未审批"):
        workflow.execute_plan(session, combined_plan.id, "manager", "exec-x")
    workflow.validate_plan(session, combined_plan.id, "planner")
    with pytest.raises(WorkflowError, match="未审批"):
        workflow.execute_plan(session, combined_plan.id, "manager", "exec-y")


def test_invalid_transitions_rejected(session, combined_plan):
    with pytest.raises(WorkflowError):
        workflow.submit_plan(session, combined_plan.id, "planner")  # not validated
    with pytest.raises(WorkflowError):
        workflow.approve_plan(session, combined_plan.id, "manager")
    with pytest.raises(WorkflowError):
        workflow.rollback_plan(session, combined_plan.id, "manager", "rb-x")


def test_approver_must_differ_from_creator(session, combined_plan):
    workflow.validate_plan(session, combined_plan.id, "planner")
    workflow.submit_plan(session, combined_plan.id, "planner")
    with pytest.raises(WorkflowError, match="职责分离"):
        workflow.approve_plan(session, combined_plan.id, "planner")


def test_reject_returns_to_draft(session, combined_plan):
    workflow.validate_plan(session, combined_plan.id, "planner")
    workflow.submit_plan(session, combined_plan.id, "planner")
    workflow.reject_plan(session, combined_plan.id, "manager", "成本太高")
    session.refresh(combined_plan)
    assert combined_plan.status == "DRAFT"


def test_execute_moves_inventory_and_reserves_substitute(session, combined_plan):
    sh_cell_before = _inv(session, "F-SH", "M001").on_hand
    hf_cell_before = _inv(session, "F-HF", "M001").on_hand
    plan = _approve(session, combined_plan)
    workflow.execute_plan(session, plan.id, "manager", "exec-2")
    # Transfer action: 28703.4 cells Hefei -> Shanghai; M400 +5 to Shanghai.
    assert _inv(session, "F-SH", "M001").on_hand == pytest.approx(
        sh_cell_before + 28703.4, abs=0.1)
    assert _inv(session, "F-HF", "M001").on_hand == pytest.approx(
        hf_cell_before - 28703.4, abs=0.1)
    assert _inv(session, "F-SH", "M400").on_hand == pytest.approx(215)
    # Substitute stock is reserved (allocated), not consumed.
    assert _inv(session, "F-SH", "M002").allocated == pytest.approx(19000)
    assert _inv(session, "F-SH", "M002").on_hand == pytest.approx(20000)


def test_execute_idempotent_replay(session, combined_plan):
    plan = _approve(session, combined_plan)
    first = workflow.execute_plan(session, plan.id, "manager", "same-key")
    sh_after_first = _inv(session, "F-SH", "M001").on_hand
    second = workflow.execute_plan(session, plan.id, "manager", "same-key")
    assert second["idempotent_replay"] is True
    assert second["executed_actions"] == first["executed_actions"]
    assert _inv(session, "F-SH", "M001").on_hand == sh_after_first  # not doubled


def test_idempotency_key_reuse_across_plans_rejected(session, combined_plan):
    plan = _approve(session, combined_plan)
    workflow.execute_plan(session, plan.id, "manager", "shared-key")
    with pytest.raises(WorkflowError, match="幂等键"):
        workflow.rollback_plan(session, plan.id, "manager", "shared-key")


def test_rollback_restores_everything(session, combined_plan):
    snapshot = {(i.factory_id, i.material_id): (i.on_hand, i.allocated)
                for i in session.scalars(select(Inventory))}
    plan = _approve(session, combined_plan)
    workflow.execute_plan(session, plan.id, "manager", "exec-3")
    workflow.rollback_plan(session, plan.id, "manager", "rb-3")
    after = {(i.factory_id, i.material_id): (i.on_hand, i.allocated)
             for i in session.scalars(select(Inventory))}
    assert after == snapshot


def test_rollback_idempotent_replay(session, combined_plan):
    plan = _approve(session, combined_plan)
    workflow.execute_plan(session, plan.id, "manager", "exec-4")
    workflow.rollback_plan(session, plan.id, "manager", "rb-4")
    replay = workflow.rollback_plan(session, plan.id, "manager", "rb-4")
    assert replay["idempotent_replay"] is True


def test_rollback_refused_when_stock_consumed(session, combined_plan):
    plan = _approve(session, combined_plan)
    workflow.execute_plan(session, plan.id, "manager", "exec-5")
    inv = _inv(session, "F-SH", "M001")
    inv.on_hand = 100  # transferred cells were consumed by production
    session.commit()
    with pytest.raises(WorkflowError, match="一致性"):
        workflow.rollback_plan(session, plan.id, "manager", "rb-5")
    session.refresh(plan)
    assert plan.status == "EXECUTED"  # unchanged


def test_version_conflict_detected(session, combined_plan):
    with pytest.raises(ConflictError):
        workflow.validate_plan(session, combined_plan.id, "planner",
                               expected_version=99)
    workflow.validate_plan(session, combined_plan.id, "planner", expected_version=1)
    with pytest.raises(ConflictError):
        workflow.submit_plan(session, combined_plan.id, "planner", expected_version=1)


def test_execute_revalidates_feasibility(session, combined_plan):
    plan = _approve(session, combined_plan)
    # Donor surplus disappears after approval (Hefei cells allocated away).
    hf = _inv(session, "F-HF", "M001")
    hf.allocated = 80000
    session.commit()
    with pytest.raises(WorkflowError, match="校验失败"):
        workflow.execute_plan(session, plan.id, "manager", "exec-6")
    session.refresh(plan)
    assert plan.status == "APPROVED"  # no partial execution


def test_expedite_execute_and_rollback(session):
    order = session.scalar(select(ProductionOrder).where(
        ProductionOrder.code == "WO-2027-001"))
    gen = PlanGenerator(session)
    plans = gen.persist(order, gen.generate(order), created_by="planner")
    plan = _approve(session, next(p for p in plans if p.strategy == "expedite"))
    po = session.scalar(select(PurchaseOrder).where(PurchaseOrder.code == "PO-1002"))
    eta_before = po.eta
    workflow.execute_plan(session, plan.id, "manager", "exec-7")
    session.refresh(po)
    assert po.eta == order.due_date
    workflow.rollback_plan(session, plan.id, "manager", "rb-7")
    session.refresh(po)
    assert po.eta == eta_before


def test_split_execute_and_rollback(session):
    order = session.scalar(select(ProductionOrder).where(
        ProductionOrder.code == "WO-2027-001"))
    gen = PlanGenerator(session)
    plans = gen.persist(order, gen.generate(order), created_by="planner")
    plan = _approve(session, next(p for p in plans if p.strategy == "split"))
    workflow.execute_plan(session, plan.id, "manager", "exec-8")
    session.refresh(order)
    assert order.qty == 140
    split = session.scalar(select(ProductionOrder).where(
        ProductionOrder.code == "WO-2027-001-B"))
    assert split is not None and split.qty == 60
    workflow.rollback_plan(session, plan.id, "manager", "rb-8")
    session.refresh(order)
    assert order.qty == 200
    assert session.scalar(select(ProductionOrder).where(
        ProductionOrder.code == "WO-2027-001-B")) is None


def test_audit_trail_written(session, combined_plan):
    plan = _approve(session, combined_plan)
    workflow.execute_plan(session, plan.id, "manager", "exec-9")
    workflow.rollback_plan(session, plan.id, "manager", "rb-9")
    actions = [r.action for r in session.scalars(select(AuditLog).where(
        AuditLog.entity == f"plan:{plan.code}").order_by(AuditLog.id))]
    assert actions == ["validate", "submit", "approve", "execute", "rollback"]

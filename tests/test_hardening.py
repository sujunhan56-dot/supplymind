"""SM-010 hardening: edge cases, cumulative feasibility, rollback baselines,
idempotent-replay status, stale-session concurrency, abnormal data.

Each test pins a behaviour that would silently corrupt inventory or report
a wrong number if the guard regressed.
"""
import datetime as dt

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app import workflow
from app.engine import BomEngine, DataIntegrityError, ImpactAnalyzer
from app.models import (
    Base, BomItem, Factory, Inventory, Material, Plan, PlanAction,
    ProductionOrder, PurchaseOrder, Substitute,
)
from app.plans import PlanError, PlanGenerator, plan_to_dict, unit_price
from app.seed import seed
from app.workflow import ConflictError, WorkflowError


def mat(session, code):
    return session.scalar(select(Material).where(Material.code == code))


def order(session, code="WO-2027-001"):
    return session.scalar(select(ProductionOrder).where(
        ProductionOrder.code == code))


def inv(session, factory_code, material_code):
    factory = session.scalar(select(Factory).where(Factory.code == factory_code))
    return session.scalar(select(Inventory).where(
        Inventory.factory_id == factory.id,
        Inventory.material_id == mat(session, material_code).id))


def make_plan(session, actions, code="PLN-MANUAL-1", created_by="planner"):
    plan = Plan(code=code, order_id=order(session).id, strategy="combined",
                title="manual", status="DRAFT", created_by=created_by)
    session.add(plan)
    session.flush()
    for seq, kwargs in enumerate(actions, 1):
        session.add(PlanAction(plan_id=plan.id, seq=seq, **kwargs))
    session.commit()
    return plan


def approve(session, plan):
    workflow.validate_plan(session, plan.id, "planner")
    workflow.submit_plan(session, plan.id, "planner")
    workflow.approve_plan(session, plan.id, "manager")
    session.refresh(plan)
    return plan


@pytest.fixture()
def combined(session):
    gen = PlanGenerator(session)
    plans = gen.persist(order(session), gen.generate(order(session)),
                        created_by="planner")
    return next(p for p in plans if p.strategy == "combined")


# ---------- engine edge cases ----------
def test_expand_zero_qty_is_empty(session):
    assert BomEngine(session).expand(mat(session, "EV-X1").id, 0) == [] or all(
        r.gross_qty == 0 for r in BomEngine(session).expand(
            mat(session, "EV-X1").id, 0))


def test_expand_unknown_material_rejected(session):
    with pytest.raises(DataIntegrityError, match="物料不存在"):
        BomEngine(session).expand(999999, 1)


def test_where_used_unknown_material(session):
    assert BomEngine(session).where_used(999999) == []


def test_extra_available_negative_rejected(session):
    with pytest.raises(DataIntegrityError, match="不能为负"):
        ImpactAnalyzer(session).analyze_order(
            order(session), extra_available={mat(session, "M001").id: -1})


def test_extra_available_simulation_closes_gap(session):
    analyzer = ImpactAnalyzer(session)
    extra = {mat(session, "M001").id: 46296, mat(session, "M400").id: 5}
    result = analyzer.analyze_order(order(session), extra_available=extra)
    assert result["producible_qty"] == 200
    assert result["leaf_shortages"] == []
    # Simulation must not persist anything.
    assert inv(session, "F-SH", "M001").on_hand == 30000


def test_supplier_delay_zero_days_is_noop(session):
    result = ImpactAnalyzer(session).analyze_supplier_delay(
        mat(session, "M001").id, 0)
    for row in result["affected_orders"]:
        assert row["producible_before"] == row["producible_after"]


def test_supplier_delay_unknown_material(session):
    with pytest.raises(DataIntegrityError, match="物料不存在"):
        ImpactAnalyzer(session).analyze_supplier_delay(999999, 3)


def test_integrity_negative_inventory(session):
    row = inv(session, "F-SH", "M500")
    row.on_hand = -10
    session.commit()
    types = {i["type"] for i in ImpactAnalyzer(session).integrity_check()}
    assert "negative_inventory" in types


def test_integrity_over_allocated(session):
    row = inv(session, "F-SH", "M500")
    row.allocated = row.on_hand + 1
    session.commit()
    types = {i["type"] for i in ImpactAnalyzer(session).integrity_check()}
    assert "over_allocated" in types


def test_integrity_broken_bom_link(session):
    session.add(BomItem(parent_id=mat(session, "EV-X1").id, child_id=999999,
                        qty_per=1, unit="pcs"))
    session.commit()
    types = {i["type"] for i in ImpactAnalyzer(session).integrity_check()}
    assert "bom_broken_link" in types


def test_integrity_invalid_qty_per(session):
    item = session.scalar(select(BomItem).where(
        BomItem.child_id == mat(session, "M500").id))
    item.qty_per = 0
    session.commit()
    types = {i["type"] for i in ImpactAnalyzer(session).integrity_check()}
    assert "invalid_qty_per" in types


# ---------- plan generator edge cases ----------
def test_unit_price_from_open_po(session):
    assert unit_price(session, mat(session, "M001")) == pytest.approx(4.2)


def test_unit_price_fallback_documented(session):
    assert unit_price(session, mat(session, "M002")) == pytest.approx(3.6)


def test_unit_price_unknown_raises(session):
    with pytest.raises(PlanError, match="无采购价格"):
        unit_price(session, mat(session, "M120"))


def test_generate_deterministic(session):
    gen = PlanGenerator(session)
    first = [(p["strategy"], p["total_cost"], p["score"])
             for p in gen.generate(order(session))]
    second = [(p["strategy"], p["total_cost"], p["score"])
              for p in gen.generate(order(session))]
    assert first == second


def test_no_expedite_plan_without_late_po(session):
    for po in session.scalars(select(PurchaseOrder).where(
            PurchaseOrder.code == "PO-1002")):
        po.status = "cancelled"
    session.commit()
    strategies = {p["strategy"] for p in
                  PlanGenerator(session).generate(order(session))}
    assert "expedite" not in strategies


def test_invalid_substitute_ratio_skipped(session):
    sub = session.scalar(select(Substitute).where(Substitute.validated.is_(True)))
    sub.ratio = 0
    session.commit()
    strategies = {p["strategy"] for p in
                  PlanGenerator(session).generate(order(session))}
    assert "substitute" not in strategies and "combined" not in strategies


def test_donor_surplus_zero_when_donor_starved(session):
    hf = inv(session, "F-HF", "M001")
    hf.allocated = hf.on_hand  # nothing usable left
    session.commit()
    donors = PlanGenerator(session).donor_surplus(
        mat(session, "M001").id, order(session).factory_id)
    assert donors == []


def test_persist_codes_unique_across_generations(session):
    gen = PlanGenerator(session)
    codes = []
    for _ in range(2):
        codes += [p.code for p in gen.persist(
            order(session), gen.generate(order(session)))]
    assert len(codes) == len(set(codes)) == 10


def test_plan_to_dict_shape(session, combined):
    data = plan_to_dict(session, combined)
    assert data["status"] == "DRAFT" and data["version"] == 1
    assert {a["action_type"] for a in data["actions"]} == {
        "substitute", "transfer"}
    assert data["detail"]["fully_covers"] is True


def test_combined_cost_hand_checked(session):
    plans = {p["strategy"]: p for p in
             PlanGenerator(session).generate(order(session))}
    # substitute: 19000 * 3.6 * 2% = 1368
    # transfer M001: 800 + 28703.41 * 4.2 * 8% ; transfer M400: 800 + 5*1850*8%
    expected = 1368 + (800 + 28703.41 * 4.2 * 0.08) + (800 + 5 * 1850 * 0.08)
    assert plans["combined"]["total_cost"] == pytest.approx(expected, abs=1.0)


# ---------- workflow guards ----------
@pytest.mark.parametrize("verb", ["validate", "submit", "approve", "reject"])
def test_unknown_plan_rejected(session, verb):
    fn = getattr(workflow, f"{verb}_plan")
    with pytest.raises(WorkflowError, match="方案不存在"):
        fn(session, 999999, "manager")


@pytest.mark.parametrize("verb", ["execute", "rollback"])
def test_empty_idempotency_key_rejected(session, combined, verb):
    with pytest.raises(WorkflowError, match="幂等键"):
        getattr(workflow, f"{verb}_plan")(session, combined.id, "manager", "")


def test_double_execute_different_key_rejected(session, combined):
    plan = approve(session, combined)
    workflow.execute_plan(session, plan.id, "manager", "exec-a")
    with pytest.raises(WorkflowError, match="未审批"):
        workflow.execute_plan(session, plan.id, "manager", "exec-b")


def test_execute_replay_after_rollback_reports_current_status(session, combined):
    plan = approve(session, combined)
    workflow.execute_plan(session, plan.id, "manager", "exec-c")
    workflow.rollback_plan(session, plan.id, "manager", "rb-c")
    replay = workflow.execute_plan(session, plan.id, "manager", "exec-c")
    assert replay["idempotent_replay"] is True
    assert replay["status"] == "ROLLED_BACK"  # not the historical EXECUTED


def test_validate_infeasible_plan_stays_draft(session, combined):
    row = inv(session, "F-SH", "M002")
    row.allocated = row.on_hand  # substitute stock no longer usable
    session.commit()
    with pytest.raises(WorkflowError, match="校验失败"):
        workflow.validate_plan(session, combined.id, "planner")
    session.refresh(combined)
    assert combined.status == "DRAFT"


def test_reject_then_resubmit_and_approve(session, combined):
    workflow.validate_plan(session, combined.id, "planner")
    workflow.submit_plan(session, combined.id, "planner")
    workflow.reject_plan(session, combined.id, "manager", "再改改")
    workflow.validate_plan(session, combined.id, "planner")
    workflow.submit_plan(session, combined.id, "planner")
    workflow.approve_plan(session, combined.id, "manager")
    session.refresh(combined)
    assert combined.status == "APPROVED"


def test_approve_after_approve_rejected(session, combined):
    approve(session, combined)
    with pytest.raises(WorkflowError, match="状态不允许"):
        workflow.approve_plan(session, combined.id, "other-manager")


def test_execute_version_conflict_is_atomic(session, combined):
    plan = approve(session, combined)
    before = inv(session, "F-SH", "M001").on_hand
    with pytest.raises(ConflictError):
        workflow.execute_plan(session, plan.id, "manager", "exec-v",
                              expected_version=99)
    session.refresh(plan)
    assert plan.status == "APPROVED"
    assert inv(session, "F-SH", "M001").on_hand == before  # nothing applied


def test_cumulative_substitute_actions_checked(session):
    # Each action fits the 19000 usable alone; together they over-reserve.
    plan = make_plan(session, [
        {"action_type": "substitute", "material_id": mat(session, "M001").id,
         "substitute_id": mat(session, "M002").id, "qty": 15000,
         "cover_qty": 15000 / 1.08},
        {"action_type": "substitute", "material_id": mat(session, "M001").id,
         "substitute_id": mat(session, "M002").id, "qty": 15000,
         "cover_qty": 15000 / 1.08},
    ])
    problems = workflow.check_feasibility(session, plan)
    assert any("累计" in p for p in problems)


def test_cumulative_transfer_actions_checked(session):
    hf = session.scalar(select(Factory).where(Factory.code == "F-HF"))
    sh = session.scalar(select(Factory).where(Factory.code == "F-SH"))
    plan = make_plan(session, [
        {"action_type": "transfer", "material_id": mat(session, "M001").id,
         "from_factory_id": hf.id, "to_factory_id": sh.id, "qty": 30000,
         "cover_qty": 30000},
        {"action_type": "transfer", "material_id": mat(session, "M001").id,
         "from_factory_id": hf.id, "to_factory_id": sh.id, "qty": 30000,
         "cover_qty": 30000},
    ], code="PLN-MANUAL-2")
    problems = workflow.check_feasibility(session, plan)
    assert any("累计" in p for p in problems)


def test_expedite_closed_po_infeasible(session):
    po = session.scalar(select(PurchaseOrder).where(
        PurchaseOrder.code == "PO-1002"))
    plan = make_plan(session, [
        {"action_type": "expedite", "material_id": mat(session, "M001").id,
         "purchase_order_id": po.id, "qty": 1000, "cover_qty": 1000},
    ], code="PLN-MANUAL-3")
    po.status = "received"
    session.commit()
    problems = workflow.check_feasibility(session, plan)
    assert any("已关闭" in p for p in problems)


def test_split_qty_must_be_below_order(session):
    plan = make_plan(session, [
        {"action_type": "split", "material_id": mat(session, "EV-X1").id,
         "qty": 200, "cover_qty": 0},
    ], code="PLN-MANUAL-4")
    problems = workflow.check_feasibility(session, plan)
    assert any("拆分数量" in p for p in problems)


def test_unknown_action_type_infeasible(session):
    plan = make_plan(session, [
        {"action_type": "teleport", "material_id": mat(session, "M001").id,
         "qty": 10, "cover_qty": 10},
    ], code="PLN-MANUAL-5")
    problems = workflow.check_feasibility(session, plan)
    assert any("未知动作" in p for p in problems)


def test_nonpositive_action_qty_infeasible(session):
    plan = make_plan(session, [
        {"action_type": "transfer", "material_id": mat(session, "M001").id,
         "qty": 0, "cover_qty": 0},
    ], code="PLN-MANUAL-6")
    problems = workflow.check_feasibility(session, plan)
    assert any("数量必须为正" in p for p in problems)


# ---------- rollback baseline strictness ----------
def test_rollback_refused_when_reservation_partially_released(session, combined):
    plan = approve(session, combined)
    workflow.execute_plan(session, plan.id, "manager", "exec-r1")
    row = inv(session, "F-SH", "M002")
    row.allocated -= 5000  # part of the reservation was consumed/released
    session.commit()
    with pytest.raises(WorkflowError, match="一致性"):
        workflow.rollback_plan(session, plan.id, "manager", "rb-r1")


def test_rollback_refused_when_transfer_partially_consumed(session, combined):
    plan = approve(session, combined)
    workflow.execute_plan(session, plan.id, "manager", "exec-r2")
    row = inv(session, "F-SH", "M001")
    row.on_hand -= 1000  # some transferred cells already used
    session.commit()
    with pytest.raises(WorkflowError, match="一致性"):
        workflow.rollback_plan(session, plan.id, "manager", "rb-r2")


def test_rollback_split_refused_when_parent_qty_changed(session):
    gen = PlanGenerator(session)
    plans = gen.persist(order(session), gen.generate(order(session)))
    plan = approve(session, next(p for p in plans if p.strategy == "split"))
    workflow.execute_plan(session, plan.id, "manager", "exec-r3")
    parent = order(session)
    parent.qty = 100  # someone edited the parent order after execution
    session.commit()
    with pytest.raises(WorkflowError, match="一致性"):
        workflow.rollback_plan(session, plan.id, "manager", "rb-r3")


def test_rollback_expedite_refused_when_eta_changed_again(session):
    gen = PlanGenerator(session)
    plans = gen.persist(order(session), gen.generate(order(session)))
    plan = approve(session, next(p for p in plans if p.strategy == "expedite"))
    workflow.execute_plan(session, plan.id, "manager", "exec-r4")
    po = session.scalar(select(PurchaseOrder).where(
        PurchaseOrder.code == "PO-1002"))
    po.eta = po.eta + dt.timedelta(days=2)
    session.commit()
    with pytest.raises(WorkflowError, match="一致性"):
        workflow.rollback_plan(session, plan.id, "manager", "rb-r4")


# ---------- stale-session concurrency (two sessions, one file DB) ----------
def test_stale_session_version_conflict(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/sm.db")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as s:
        seed(s)
        gen = PlanGenerator(s)
        plan = gen.persist(order(s), gen.generate(order(s)))[0]
        plan_id, version = plan.id, plan.version
    with factory() as s1, factory() as s2:
        workflow.validate_plan(s1, plan_id, "planner", expected_version=version)
        # s2 still holds the pre-transition version: its submit must lose
        # the optimistic-concurrency check instead of overwriting s1.
        with pytest.raises(ConflictError):
            workflow.submit_plan(s2, plan_id, "planner",
                                 expected_version=version)

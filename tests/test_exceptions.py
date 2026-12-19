"""Manual exception reporting + lifecycle tests.

Service-level tests use the isolated seeded session fixture; API tests
use the shared in-memory app but only add cases they then close, so the
workbench KPI assertions in test_dashboard.py stay valid.
"""
import datetime as dt
import os

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("SUPPLYMIND_DATABASE_URL", "sqlite:///:memory:")

from fastapi.testclient import TestClient  # noqa: E402

from app import exception_cases as exc  # noqa: E402
from app.main import _derived_exception_rows, _order_rows, _purchase_rows, app  # noqa: E402
from app.models import Base, ExceptionCase, Inventory, Material  # noqa: E402
from app.seed import seed  # noqa: E402

client = TestClient(app)


def _manual(session, **kw):
    defaults = dict(type="供应商延期", material_code="M001",
                    factory_code="F-SH", risk_level="高",
                    expected_impact_date=dt.date(2027, 1, 15),
                    description="供应商电话通知电芯批次延期",
                    reporter="planner", order_code="WO-2027-001")
    defaults.update(kw)
    return exc.create_manual(session, **defaults)


def _sync(session):
    rows = _order_rows(session)
    derived = _derived_exception_rows(session, rows,
                                      _purchase_rows(session, rows))
    shortages = {o["order_code"]: o["leaf_shortages"] for o in rows}
    return exc.sync_system_cases(session, derived, shortages)


def test_manual_create_fields_and_history(session):
    case, created = _manual(session)
    assert created is True
    assert case.code == "EXC-MAN-0001"
    assert case.source == "manual" and case.status == "待处理"
    row = exc.case_to_dict(session, case)
    assert row["source_label"] == "人工上报"
    assert row["material_code"] == "M001"
    assert row["factory_name"] == "上海工厂"
    assert row["order_code"] == "WO-2027-001"
    assert row["expected_impact_date"] == "2027-01-15"
    history = exc.history(session, case)
    assert [h["action"] for h in history] == ["reported"]
    assert history[0]["to_status"] == "待处理"


def test_manual_create_validation(session):
    with pytest.raises(exc.ExceptionError):
        _manual(session, material_code="M999")
    with pytest.raises(exc.ExceptionError):
        _manual(session, factory_code="F-XX")
    with pytest.raises(exc.ExceptionError):
        _manual(session, risk_level="紧急")
    with pytest.raises(exc.ExceptionError):
        _manual(session, description="  ")
    with pytest.raises(exc.ExceptionError):  # order belongs to Shanghai
        _manual(session, factory_code="F-HF")


def test_duplicate_submit_idempotency(session):
    first, created1 = _manual(session, idempotency_key="ui-1")
    second, created2 = _manual(session, idempotency_key="ui-1")
    assert created1 is True and created2 is False
    assert first.id == second.id
    assert session.scalar(select(ExceptionCase).where(
        ExceptionCase.source == "manual")) is not None
    rows = list(session.scalars(select(ExceptionCase).where(
        ExceptionCase.source == "manual")))
    assert len(rows) == 1


def test_lifecycle_transitions_and_history(session):
    case, _ = _manual(session)
    exc.mark_analyzing(session, case.code, "planner")
    assert case.status == "分析中"
    exc.transition(session, case.code, "planner", "处置中", "已制定处置思路")
    exc.transition(session, case.code, "planner", "已解决", "供应商确认恢复")
    assert case.status == "已解决"
    with pytest.raises(exc.ExceptionError):  # no skipping back to 分析中
        exc.transition(session, case.code, "planner", "分析中")
    actions = [h["action"] for h in exc.history(session, case)]
    assert actions == ["reported", "analyze", "transition", "transition"]


def test_illegal_transition_rejected(session):
    case, _ = _manual(session)
    with pytest.raises(exc.ExceptionError):
        exc.transition(session, case.code, "planner", "已解决")
    with pytest.raises(exc.ExceptionError):
        exc.transition(session, case.code, "planner", "已关闭")
    assert case.status == "待处理"


def test_close_requires_reason_and_permission(session):
    case, _ = _manual(session)
    with pytest.raises(exc.ExceptionError):
        exc.close_case(session, case.code, "manager", "  ")
    with pytest.raises(exc.PermissionDenied):
        exc.close_case(session, case.code, "planner", "重复上报")
    closed = exc.close_case(session, case.code, "manager", "供应商已恢复供货")
    assert closed.status == "已关闭"
    assert closed.close_reason == "供应商已恢复供货"
    assert closed.closed_by == "manager"
    with pytest.raises(exc.ExceptionError):
        exc.close_case(session, case.code, "manager", "再次关闭")
    # history retained after close
    assert exc.history(session, case)[-1]["action"] == "closed"


def test_system_cases_sync_source_and_status(session):
    rows = _sync(session)
    system = [r for r in rows if r["source"] == "system"]
    assert len(system) == 4
    assert all(r["source_label"] == "系统自动检测" for r in system)
    assert all(r["status"] == "待处理" for r in system)
    # second sync does not duplicate cases or history
    rows2 = _sync(session)
    assert len(rows2) == 4
    case = exc.get_case(session, "EXC-WO-2027-001-M001")
    assert [h["action"] for h in exc.history(session, case)] == ["detected"]


def test_system_case_cannot_be_manually_resolved_or_closed(session):
    _sync(session)
    with pytest.raises(exc.ExceptionError):
        exc.transition(session, "EXC-WO-2027-001-M001", "planner", "处置中")
        exc.transition(session, "EXC-WO-2027-001-M001", "planner", "已解决")
    with pytest.raises(exc.ExceptionError):
        exc.close_case(session, "EXC-WO-2027-001-M001", "manager", "不想处理")


def test_system_case_resolves_by_recalculation_and_reopens(session):
    _sync(session)
    # Fix the shortage: top up Shanghai cell + domain controller stock.
    for code, qty in (("M001", 200000), ("M400", 1000)):
        mat = session.scalar(select(Material).where(Material.code == code))
        inv = session.scalar(select(Inventory).where(
            Inventory.material_id == mat.id,
            Inventory.factory_id == 1))
        inv.on_hand += qty
    session.commit()
    rows = {r["id"]: r for r in _sync(session)}
    assert rows["EXC-WO-2027-001-M001"]["status"] == "已解决"
    assert rows["EXC-WO-2027-001-M400"]["status"] == "已解决"
    assert rows["EXC-PO-1002-WO-2027-001"]["status"] == "已解决"
    # condition returns -> reopen, history shows the full arc
    mat = session.scalar(select(Material).where(Material.code == "M001"))
    inv = session.scalar(select(Inventory).where(
        Inventory.material_id == mat.id, Inventory.factory_id == 1))
    inv.on_hand -= 200000
    session.commit()
    rows = {r["id"]: r for r in _sync(session)}
    assert rows["EXC-WO-2027-001-M001"]["status"] == "待处理"
    case = exc.get_case(session, "EXC-WO-2027-001-M001")
    actions = [h["action"] for h in exc.history(session, case)]
    assert actions == ["detected", "resolved", "reopened"]


def test_manual_case_persistence_across_restart(tmp_path):
    url = f"sqlite:///{tmp_path}/cases.db"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as s:
        seed(s)
        case, _ = _manual(s, idempotency_key="persist-1")
        exc.mark_analyzing(s, case.code, "planner")
        code = case.code
    engine.dispose()
    engine2 = create_engine(url)
    factory2 = sessionmaker(bind=engine2, expire_on_commit=False)
    with factory2() as s:
        case = exc.get_case(s, code)
        assert case.status == "分析中"
        assert case.description == "供应商电话通知电芯批次延期"
        assert [h["action"] for h in exc.history(s, case)] == [
            "reported", "analyze"]
        again, created = _manual(s, idempotency_key="persist-1")
        assert created is False and again.code == code
    engine2.dispose()


def test_api_report_analyze_close_flow():
    body = {"type": "来料质量异常", "material_code": "M400",
            "factory_code": "F-SH", "risk_level": "中",
            "expected_impact_date": "2027-01-16",
            "description": "域控制器来料抽检发现批次问题",
            "reporter": "planner", "order_code": "WO-2027-001",
            "idempotency_key": "api-flow-1"}
    r = client.post("/exceptions", json=body)
    assert r.status_code == 201
    created = r.json()
    assert created["created"] is True and created["source"] == "manual"
    code = created["id"]
    # duplicate submit returns the same case
    r2 = client.post("/exceptions", json=body)
    assert r2.json()["id"] == code and r2.json()["created"] is False
    # detail carries impact analysis + history
    detail = client.get(f"/exceptions/{code}").json()
    assert detail["impact"]["producible_qty"] == 140
    assert detail["history"][0]["action"] == "reported"
    # analyze moves lifecycle
    r = client.post(f"/exceptions/{code}/analyze", json={"actor": "planner"})
    assert r.json()["status"] == "分析中"
    # planner cannot close; manager can, with reason
    r = client.post(f"/exceptions/{code}/close",
                    json={"actor": "planner", "reason": "已确认"})
    assert r.status_code == 403
    r = client.post(f"/exceptions/{code}/close",
                    json={"actor": "manager", "reason": "复检合格，关闭"})
    assert r.json()["status"] == "已关闭"
    assert r.json()["close_reason"] == "复检合格，关闭"
    assert r.json()["history"][-1]["action"] == "closed"
    # source filter separates manual from system
    manual = client.get("/exceptions", params={"source": "manual"}).json()
    assert all(e["source"] == "manual" for e in manual["exceptions"])
    system = client.get("/exceptions", params={"source": "system"}).json()
    assert all(e["source"] == "system" for e in system["exceptions"])


def test_api_manual_case_generates_plans_into_disposing():
    body = {"type": "供应商延期", "material_code": "M001",
            "factory_code": "F-SH", "risk_level": "高",
            "description": "电芯供应商通知延期",
            "reporter": "planner", "order_code": "WO-2027-001",
            "idempotency_key": "api-plans-1"}
    code = client.post("/exceptions", json=body).json()["id"]
    r = client.post(f"/exceptions/{code}/plans/generate",
                    json={"actor": "planner"})
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "处置中"
    assert len(data["generated_plans"]) == 5
    assert max(p["producible_after"] for p in data["generated_plans"]) == 200
    # clean up so shared-app KPI counts stay stable for other tests
    client.post(f"/exceptions/{code}/close",
                json={"actor": "manager", "reason": "测试清理关闭"})


def test_api_unlinked_manual_case_cannot_generate_plans():
    body = {"type": "设备故障", "material_code": "M500",
            "factory_code": "F-HF", "risk_level": "低",
            "description": "合肥产线设备故障待修",
            "reporter": "planner", "idempotency_key": "api-unlinked-1"}
    code = client.post("/exceptions", json=body).json()["id"]
    r = client.post(f"/exceptions/{code}/plans/generate",
                    json={"actor": "planner"})
    assert r.status_code == 422
    client.post(f"/exceptions/{code}/close",
                json={"actor": "manager", "reason": "测试清理关闭"})


def test_executed_plan_resolves_cases_and_rollback_reopens(session):
    from app import workflow
    from app.models import ProductionOrder
    from app.plans import PlanGenerator

    _sync(session)
    manual, _ = _manual(session)
    exc.mark_disposing(session, manual.code, "planner")
    order = session.scalar(select(ProductionOrder).where(
        ProductionOrder.code == "WO-2027-001"))
    generator = PlanGenerator(session)
    plans = generator.persist(order, generator.generate(order),
                              created_by="planner")
    combined = max(plans, key=lambda p: p.producible_after)
    assert combined.producible_after == 200
    workflow.validate_plan(session, combined.id, "planner")
    workflow.submit_plan(session, combined.id, "planner")
    workflow.approve_plan(session, combined.id, "manager")
    workflow.execute_plan(session, combined.id, "manager", "exc-exec-1")
    rows = {r["id"]: r for r in _sync(session)}
    assert rows[manual.code]["status"] == "已解决"
    assert rows["EXC-WO-2027-001-M001"]["status"] == "已解决"
    assert rows["EXC-PO-1002-WO-2027-001"]["status"] == "已解决"
    workflow.rollback_plan(session, combined.id, "manager", "exc-rb-1")
    rows = {r["id"]: r for r in _sync(session)}
    assert rows[manual.code]["status"] == "处置中"
    assert rows["EXC-WO-2027-001-M001"]["status"] == "处置中"
    actions = [h["action"] for h in exc.history(session, manual)]
    assert actions[-2:] == ["resolved", "reopened"]

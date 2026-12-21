"""Stage D-1: high-risk confirmation, reject reason, impact summary.

Backend: empty/whitespace reject reason is refused (422 at API layer via
WorkflowError), reason lands in audit + plan history, impact_summary is
computed from live rows. Frontend: confirmation modal semantics are
asserted statically (cancel/Esc send nothing, focus to safe control,
creator shown, close restricted display). D-2 busy/idempotency is out
of scope here.
"""
import os
import pathlib

import pytest
from sqlalchemy import select

os.environ["SUPPLYMIND_DATABASE_URL"] = "sqlite:///:memory:"

from fastapi.testclient import TestClient  # noqa: E402

from app import workflow  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AuditLog, Plan, ProductionOrder  # noqa: E402
from app.plans import PlanGenerator, plan_to_dict  # noqa: E402

client = TestClient(app)
HTML = (pathlib.Path(__file__).parent.parent
        / "app" / "static" / "index.html").read_text(encoding="utf-8")


def _pending_plan(session):
    order = session.scalar(select(ProductionOrder).where(
        ProductionOrder.code == "WO-2027-001"))
    gen = PlanGenerator(session)
    plans = gen.persist(order, gen.generate(order), created_by="planner")
    plan = plans[0]
    workflow.validate_plan(session, plan.id, "planner", plan.version)
    workflow.submit_plan(session, plan.id, "planner", plan.version)
    return plan


@pytest.mark.parametrize("reason", ["", "   ", "\t\n"])
def test_reject_empty_or_whitespace_reason_refused(session, reason):
    plan = _pending_plan(session)
    version = plan.version
    with pytest.raises(workflow.WorkflowError, match="驳回原因不能为空"):
        workflow.reject_plan(session, plan.id, "manager", reason, version)
    session.refresh(plan)
    assert plan.status == "PENDING_APPROVAL"
    assert plan.version == version


def test_reject_reason_in_audit_and_plan_history(session):
    plan = _pending_plan(session)
    workflow.reject_plan(session, plan.id, "manager", "  成本过高，先改调拨  ",
                         plan.version)
    assert plan.status == "DRAFT"  # back to draft, not terminal REJECTED
    rows = session.scalars(select(AuditLog).where(
        AuditLog.entity == f"plan:{plan.code}",
        AuditLog.action == "reject_reason")).all()
    assert [r.detail for r in rows] == ["成本过高，先改调拨"]
    body = plan_to_dict(session, plan)
    assert any(h["action"] == "reject_reason"
               and h["detail"] == "成本过高，先改调拨"
               for h in body["history"])


def test_reject_empty_reason_api_422():
    plans = client.post("/orders/WO-2027-001/plans/generate",
                        json={"created_by": "planner"}).json()["plans"]
    plan = plans[0]
    version = plan["version"]
    for verb in ("validate", "submit"):
        resp = client.post(f"/plans/{plan['id']}/{verb}", json={
            "actor": "planner", "expected_version": version})
        assert resp.status_code == 200, resp.text
        version = resp.json()["version"]
    for reason in ("", "   "):
        resp = client.post(f"/plans/{plan['id']}/reject", json={
            "actor": "manager", "expected_version": version,
            "reason": reason})
        assert resp.status_code == 422, resp.text
    assert client.get(f"/plans/{plan['id']}").json()["status"] == \
        "PENDING_APPROVAL"


def test_impact_summary_reflects_live_state(session):
    plan = _pending_plan(session)
    before = plan_to_dict(session, plan)["impact_summary"]
    assert before and all(i["current"] and i["execute_effect"]
                          and i["rollback_effect"] for i in before)
    workflow.approve_plan(session, plan.id, "manager", plan.version)
    workflow.execute_plan(session, plan.id, "manager", "d1-impact-key",
                          plan.version)
    after = plan_to_dict(session, plan)["impact_summary"]
    # Live values moved after execution (inventory/ETA/order changed),
    # so rollback dialog data is current, not generation-time figures.
    assert [i["current"] for i in after] != [i["current"] for i in before]
    workflow.rollback_plan(session, plan.id, "manager", "d1-impact-rb",
                           plan.version)
    restored = plan_to_dict(session, plan)["impact_summary"]
    assert [i["current"] for i in restored] == \
        [i["current"] for i in before]


def test_frontend_confirmation_modal_semantics():
    assert 'role="dialog"' in HTML and 'aria-modal="true"' in HTML
    assert 'e.key==="Escape"' in HTML  # Esc cancels, sends nothing
    assert '$("modal-cancel").focus()' in HTML or \
        'opts.reason?$("modal-reason"):$("modal-cancel")' in HTML
    assert "reasonRequired:true" in HTML  # reject reason required in UI
    assert "驳回后方案回到草稿状态，可以修改后重新提交" in HTML
    assert "方案创建人" in HTML  # approval dialog shows creator
    assert "职责分离" in HTML
    assert "业务影响(当前实时数据)" in HTML
    assert "impact_summary" in HTML and "execute_effect" in HTML
    assert "rollback_effect" in HTML
    assert "供应链经理操作，当前用户无关闭权限" in HTML
    assert 'reason:""' not in HTML  # no more fixed empty reject reason
    # Fresh plan fetch before confirming high-risk actions.
    assert "await api(`/plans/${id}`)" in HTML
    assert "expected_version:plan.version" in HTML

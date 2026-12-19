"""SM-010 API hardening: validation, non-mutating plan flows, limit clamps.

Shares the in-memory app DB with other API tests, so assertions are
relative and no plan is executed here (execution mutates shared stock).
"""
import os

os.environ["SUPPLYMIND_DATABASE_URL"] = "sqlite:///:memory:"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

client = TestClient(app)


def _generate(persist=True):
    resp = client.post("/orders/WO-2027-001/plans/generate",
                       json={"created_by": "planner", "persist": persist})
    assert resp.status_code == 200, resp.text
    return resp.json()["plans"]


def test_generate_without_persist_returns_candidates():
    plans = _generate(persist=False)
    assert len(plans) == 5
    assert plans[0]["strategy"] == "combined"
    assert "actions" in plans[0] and "score" in plans[0]


def test_generate_no_shortage_order():
    resp = client.post("/orders/WO-2027-002/plans/generate",
                       json={"created_by": "planner"})
    assert resp.status_code == 200
    assert resp.json()["plans"] == []


def test_generate_unknown_order_404():
    resp = client.post("/orders/WO-NOPE/plans/generate",
                       json={"created_by": "planner"})
    assert resp.status_code == 404


def test_generate_empty_creator_rejected():
    resp = client.post("/orders/WO-2027-001/plans/generate",
                       json={"created_by": ""})
    assert resp.status_code == 422


def test_empty_actor_rejected():
    plan = _generate()[0]
    resp = client.post(f"/plans/{plan['id']}/validate", json={"actor": ""})
    assert resp.status_code == 422


def test_empty_idempotency_key_rejected_by_api():
    plan = _generate()[0]
    resp = client.post(f"/plans/{plan['id']}/execute",
                       json={"actor": "manager", "idempotency_key": ""})
    assert resp.status_code == 422


def test_list_plans_unknown_status_is_empty():
    resp = client.get("/plans", params={"status": "NO_SUCH_STATUS"})
    assert resp.status_code == 200
    assert resp.json()["plans"] == []


def test_get_plan_by_id_shape():
    plan = _generate()[0]
    resp = client.get(f"/plans/{plan['id']}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == plan["code"]
    assert body["actions"] and body["detail"]["fully_covers"] is True


def test_get_unknown_plan_404():
    assert client.get("/plans/999999").status_code == 404


def test_reject_flow_via_api():
    plan = _generate()[0]
    pid, version = plan["id"], plan["version"]
    for verb, actor in [("validate", "planner"), ("submit", "planner")]:
        resp = client.post(f"/plans/{pid}/{verb}",
                           json={"actor": actor, "expected_version": version})
        assert resp.status_code == 200, resp.text
        version = resp.json()["version"]
    resp = client.post(f"/plans/{pid}/reject", json={
        "actor": "manager", "expected_version": version, "reason": "成本高"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "DRAFT"


def test_approver_same_as_creator_422_via_api():
    plan = _generate()[0]
    pid, version = plan["id"], plan["version"]
    for verb in ("validate", "submit"):
        resp = client.post(f"/plans/{pid}/{verb}",
                           json={"actor": "planner", "expected_version": version})
        version = resp.json()["version"]
    resp = client.post(f"/plans/{pid}/approve",
                       json={"actor": "planner", "expected_version": version})
    assert resp.status_code == 422


def test_audit_logs_limit_clamped():
    _generate()  # ensure some audit rows may exist from other flows
    resp = client.get("/audit-logs", params={"limit": -5})
    assert resp.status_code == 200
    assert resp.json()["logs"] == []  # negative limit must not mean "all"
    resp = client.get("/audit-logs", params={"limit": 2})
    assert len(resp.json()["logs"]) <= 2


def test_expand_negative_qty_422():
    resp = client.get("/bom/EV-X1/expand", params={"qty": -1})
    assert resp.status_code == 422


def test_supplier_delay_negative_days_422():
    resp = client.post("/events/supplier-delay/analyze",
                       json={"material_code": "M001", "delay_days": -1})
    assert resp.status_code == 422


def test_overview_shape():
    resp = client.get("/overview")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["factories"]) == 2
    assert body["open_purchase_orders"] >= 1
    assert any(i["type"] == "unvalidated_substitute"
               for i in body["integrity_issues"])

"""API surface for plans / approval / execution (in-memory app DB)."""
import os

os.environ["SUPPLYMIND_DATABASE_URL"] = "sqlite:///:memory:"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

client = TestClient(app)


def _generate():
    resp = client.post("/orders/WO-2027-001/plans/generate",
                       json={"created_by": "planner"})
    assert resp.status_code == 200
    return resp.json()["plans"]


def test_generate_and_list_plans():
    plans = _generate()
    assert len(plans) == 5
    assert plans[0]["strategy"] == "combined"
    assert plans[0]["status"] == "DRAFT"
    assert plans[0]["producible_after"] == 200
    listed = client.get("/plans", params={"status": "DRAFT"}).json()["plans"]
    assert len(listed) >= 5


def test_full_approval_flow_via_api():
    plan = _generate()[0]
    pid, version = plan["id"], plan["version"]
    for verb, actor in [("validate", "planner"), ("submit", "planner"),
                        ("approve", "manager")]:
        resp = client.post(f"/plans/{pid}/{verb}",
                           json={"actor": actor, "expected_version": version})
        assert resp.status_code == 200, resp.text
        version = resp.json()["version"]
    resp = client.post(f"/plans/{pid}/execute", json={
        "actor": "manager", "idempotency_key": f"api-exec-{pid}",
        "expected_version": version})
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "EXECUTED"
    # Replay with same key and same parameters (fingerprint-bound):
    # idempotent, no double-apply.
    resp = client.post(f"/plans/{pid}/execute", json={
        "actor": "manager", "idempotency_key": f"api-exec-{pid}",
        "expected_version": version})
    assert resp.json()["idempotent_replay"] is True
    resp = client.post(f"/plans/{pid}/rollback", json={
        "actor": "manager", "idempotency_key": f"api-rb-{pid}"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "ROLLED_BACK"
    logs = client.get("/audit-logs").json()["logs"]
    assert any(log["action"] == "execute" for log in logs)


def test_unapproved_execute_returns_422():
    plan = _generate()[1]
    resp = client.post(f"/plans/{plan['id']}/execute", json={
        "actor": "manager", "idempotency_key": f"api-early-{plan['id']}"})
    assert resp.status_code == 422


def test_version_conflict_returns_409():
    plan = _generate()[2]
    resp = client.post(f"/plans/{plan['id']}/validate", json={
        "actor": "planner", "expected_version": 999})
    assert resp.status_code == 409


def test_unknown_order_and_plan_404():
    assert client.post("/orders/NOPE/plans/generate", json={}).status_code == 404
    assert client.get("/plans/999999").status_code == 404

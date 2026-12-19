import os

os.environ["SUPPLYMIND_DATABASE_URL"] = "sqlite:///:memory:"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

client = TestClient(app)


def test_decision_api_end_to_end_and_legacy_compat():
    created = client.post("/exceptions", json={
        "type": "物料短缺", "material_code": "M001", "factory_code": "F-SH",
        "description": "缺料", "order_code": "WO-2027-001"}).json()
    resp = client.post(f"/exceptions/{created['id']}/decision-runs", json={
        "actor": "planner", "persist_drafts": True})
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "COMPLETED" and body["trace"]
    assert body["conclusion"]["recommended_strategy"] == "combined"
    detail = client.get(f"/exceptions/{created['id']}").json()
    assert detail["latest_decision_run"]["run_code"] == body["run_code"]
    runs = client.get(f"/exceptions/{created['id']}/decision-runs").json()
    assert runs["runs"][0]["run_code"] == body["run_code"]
    check = client.post(
        f"/decision-runs/{body['run_code']}/replay-check").json()
    assert "consistent" in check and "不重跑" in check["note"]
    legacy = client.post("/orders/WO-2027-001/plans/generate",
                         json={"created_by": "planner", "persist": False})
    assert legacy.status_code == 200 and legacy.json()["plans"]

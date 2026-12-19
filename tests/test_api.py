import os

os.environ["SUPPLYMIND_DATABASE_URL"] = "sqlite:///:memory:"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

client = TestClient(app)


def test_health_no_llm_required():
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["llm_required"] is False
    assert r.json()["materials"] == 13


def test_expand_endpoint():
    r = client.get("/bom/EV-X1/expand", params={"qty": 2})
    assert r.status_code == 200
    reqs = {x["code"]: x for x in r.json()["requirements"]}
    assert reqs["M110"]["gross_qty"] == 16


def test_order_impact_endpoint():
    r = client.get("/orders/WO-2027-001/impact")
    assert r.status_code == 200
    body = r.json()
    assert body["at_risk"] is True
    assert "M001" in body["shortage_materials"]


def test_supplier_delay_endpoint():
    r = client.post("/events/supplier-delay/analyze",
                    json={"material_code": "M001", "delay_days": 14})
    assert r.status_code == 200
    assert r.json()["affected_orders"]


def test_unknown_material_404():
    assert client.get("/bom/NOPE/expand").status_code == 404


def test_integrity_endpoint():
    r = client.get("/integrity")
    assert r.status_code == 200
    assert any(i["type"] == "unvalidated_substitute" for i in r.json()["issues"])

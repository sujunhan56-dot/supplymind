"""ERP operations UI tests.

The business interface must not carry developer-facing explanations;
honesty labels about synthetic data / non-React / unverified Docker live
in README and docs, guarded by test_demo_and_release.py.
"""
import os

os.environ.setdefault("SUPPLYMIND_DATABASE_URL", "sqlite:///:memory:")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

client = TestClient(app)


def test_dashboard_served_at_root_and_dashboard():
    for path in ("/", "/dashboard"):
        r = client.get(path)
        assert r.status_code == 200
        assert "text/html" in r.headers["content-type"]


def test_dashboard_erp_modules_present():
    html = client.get("/dashboard").text
    for marker in ("工作台", "生产订单", "物料管理", "BOM 管理", "采购管理",
                   "异常管理", "处置方案", "审批中心", "系统审计",
                   "待处理异常", "生产交付风险", "采购交付跟踪", "待办事项",
                   "发现异常", "分析影响", "制定处置方案", "提交审批",
                   "执行处置", "验证结果", "归档审计"):
        assert marker in html


def test_dashboard_no_developer_facing_copy():
    html = client.get("/dashboard").text
    for banned in ("合成演示数据", "合成数据", "无 Key", "API Key", "React",
                   "Agent", "智能赋能", "AI 驱动", "（", "）"):
        assert banned not in html


def test_dashboard_uses_real_api_endpoints():
    html = client.get("/dashboard").text
    for endpoint in ("/workbench", "/production-orders", "/materials",
                     "/purchase-orders", "/bom/", "/tree", "/plans",
                     "/executions", "/audit-logs", "/integrity",
                     "/plans/generate", "/impact"):
        assert endpoint in html


def test_dashboard_no_external_cdn():
    html = client.get("/dashboard").text
    assert "http://" not in html and "https://" not in html


def test_workbench_kpis_and_exceptions_from_real_data():
    data = client.get("/workbench").json()
    assert data["business_date"] == "2027-01-04"
    # pending_approvals depends on plans created by earlier API tests in
    # the shared in-memory app; cross-check it against /plans instead.
    pending = len([p for p in client.get("/plans").json()["plans"]
                   if p["status"] == "PENDING_APPROVAL"])
    assert data["kpis"] == {
        "open_exceptions": 4,
        "shortage_risk_orders": 1,
        "impacted_orders": 1,
        "pending_approvals": pending,
        "late_purchase_orders": 1,
    }
    by_id = {e["id"]: e for e in data["exceptions"]}
    assert by_id["EXC-WO-2027-001-M001"]["net_shortage"] == 46296
    assert by_id["EXC-WO-2027-001-M400"]["net_shortage"] == 5
    assert by_id["EXC-PO-1002-WO-2027-001"]["type"] == "采购到货延迟"
    assert by_id["EXC-SUB-M002-M001"]["status"] == "待处理"
    assert by_id["EXC-WO-2027-001-M001"]["source"] == "system"
    assert data["delivery_risks"][0]["producible_qty"] == 140


def test_materials_and_purchase_read_models():
    materials = {m["code"]: m
                 for m in client.get("/materials").json()["materials"]}
    sh_cell = [i for i in materials["M001"]["inventory"]
               if i["factory_code"] == "F-SH"][0]
    assert sh_cell["usable_stock"] == 21000
    assert materials["M001"]["substitutes"][0]["validated"] is True
    purchases = {p["code"]: p for p in
                 client.get("/purchase-orders").json()["purchase_orders"]}
    assert purchases["PO-1002"]["delivery_risk"] is True
    assert purchases["PO-1002"]["received_qty"] == 0
    assert purchases["PO-1002"]["affected_orders"] == ["WO-2027-001"]
    assert purchases["PO-1001"]["delivery_risk"] is False


def test_bom_tree_quantities_and_net_demand():
    data = client.get("/bom/EV-X1/tree",
                      params={"qty": 200, "factory_code": "F-SH"}).json()

    def find(node, code):
        if node["code"] == code:
            return node
        for child in node["children"]:
            found = find(child, code)
            if found:
                return found

    cell = find(data["tree"], "M001")
    assert cell["level"] == 3
    assert cell["qty_per"] == 96
    assert cell["scrap_rate"] == 0.02
    assert cell["gross_qty"] == 156672
    assert cell["usable_stock"] == 21000
    assert cell["net_qty"] == 135672
    assert cell["path"] == "EV-X1 > M100 > M110 > M001"
    assert client.get("/bom/EV-X1/tree",
                      params={"factory_code": "F-XX"}).status_code == 404


def test_executions_endpoint_shape():
    r = client.get("/executions")
    assert r.status_code == 200
    assert isinstance(r.json()["records"], list)
    assert client.get("/executions", params={"limit": -5}).json() == {"records": []}

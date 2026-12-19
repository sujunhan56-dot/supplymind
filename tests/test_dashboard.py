"""SM-012 dashboard tests: static page served by FastAPI, data via real APIs.

The page is deliberately plain HTML/JS (not React); tests pin that honest
labelling plus the synthetic-data notice and required sections.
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


def test_dashboard_sections_present():
    html = client.get("/dashboard").text
    for marker in ("异常总览", "BOM 依赖", "方案对比", "审批管理",
                   "执行 / 回滚记录", "审计日志", "规则 Agent"):
        assert marker in html


def test_dashboard_synthetic_and_tech_honesty_labels():
    html = client.get("/dashboard").text
    assert "合成演示数据" in html
    assert "非 React" in html  # must never claim a React build it does not have
    assert "无 LLM 参与计算" in html


def test_dashboard_uses_real_api_endpoints():
    html = client.get("/dashboard").text
    for endpoint in ("/overview", "/bom/", "/plans", "/executions",
                     "/audit-logs", "/agent/ask", "/plans/generate"):
        assert endpoint in html


def test_dashboard_no_external_cdn():
    html = client.get("/dashboard").text
    assert "http://" not in html and "https://" not in html


def test_executions_endpoint_shape():
    r = client.get("/executions")
    assert r.status_code == 200
    assert isinstance(r.json()["records"], list)
    assert client.get("/executions", params={"limit": -5}).json() == {"records": []}

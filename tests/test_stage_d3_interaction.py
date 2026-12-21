"""Stage D-3: interaction completeness and frontend business feedback.

Frontend error translation (422 field location, 403/409/server wording),
region loading that keeps readable data, empty states with next steps,
form validation, permission pre-disable, dead-code cleanup (REJECTED
mapping, raw idempotency key in audit page) and planning-assumption
source labelling are asserted statically; the API error shapes the
frontend consumes are verified against the real app.
"""
import os
import pathlib

os.environ["SUPPLYMIND_DATABASE_URL"] = "sqlite://"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

client = TestClient(app)
HTML = (pathlib.Path(__file__).parent.parent
        / "app" / "static" / "index.html").read_text(encoding="utf-8")


def test_422_detail_is_field_located_for_frontend():
    r = client.post("/plans/1/reject", json={"actor": "", "reason": "x"})
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert isinstance(detail, list) and detail
    assert "actor" in detail[0]["loc"]


def test_error_translation_covers_422_403_409_and_server():
    assert "formatApiError" in HTML
    assert "填写有误" in HTML and "fieldLabel" in HTML
    assert "无权限" in HTML and "状态冲突" in HTML
    assert "服务器暂时异常，操作未确认成功" in HTML
    assert "网络连接失败，操作未确认成功" in HTML
    # raw detail / status fallback no longer shown to users
    assert 'body.detail||("请求失败 "' not in HTML


def test_region_loading_keeps_existing_data():
    assert 'id="loading"' in HTML and "当前内容保持可读" in HTML
    assert 'view.setAttribute("aria-busy","true")' in HTML
    assert "已保留当前内容" in HTML
    assert "刷新失败，已保留当前数据" in HTML
    # refresh success message only after load+render succeed
    assert "await loadAll();await render();showMsg" in HTML


def test_empty_states_offer_next_step():
    assert "function emptyState" in HTML
    assert "暂无处置方案" in HTML and "去生产订单生成方案" in HTML
    assert "当前工厂范围暂无待处理异常" in HTML
    assert "暂无待办" in HTML


def test_form_validation_frontend():
    assert "预计影响日期不能早于业务日期" in HTML
    assert "情况说明不能为空" in HTML and "markInvalid" in HTML
    assert "生产数量应为大于 0 的数字" in HTML
    assert "关闭原因不能为空" in HTML
    assert "BOM 展开失败，已保留上次结果" in HTML


def test_permission_predisable_keeps_backend_rule():
    assert "与创建人相同，不能审批" in HTML
    assert "职责分离" in HTML
    assert "供应链经理操作，当前用户无关闭权限" in HTML


def test_dead_code_and_technical_fields_cleaned():
    # reject returns to DRAFT; there is no REJECTED plan status
    assert "REJECTED" not in HTML
    # audit page no longer prints the raw idempotency key
    assert "esc(r.idempotency_key)" not in HTML
    assert "幂等记录已落库，原文不在页面展示" in HTML


def test_planning_assumption_source_labelled():
    assert "planning-assumptions-v1" in HTML
    assert "不是真实报价或发生概率" in HTML
    assert "延期 14 天为规划假设" in HTML
    assert "非供应商承诺" in HTML

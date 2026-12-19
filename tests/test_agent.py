"""SM-011 rule-agent tests: parsing is rules, numbers come from the engine."""
import os

os.environ.setdefault("SUPPLYMIND_DATABASE_URL", "sqlite:///:memory:")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.agent import RuleAgent  # noqa: E402
from app.engine import ImpactAnalyzer  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Material, Plan, ProductionOrder  # noqa: E402

client = TestClient(app)


def ask(session, text, **kw):
    return RuleAgent(session).ask(text, **kw)


# ---- supplier delay ----
def test_delay_arabic_days_matches_engine(session):
    r = ask(session, "电芯供应商延期14天会有什么影响？")
    assert r["supported"] and r["intent"] == "supplier_delay"
    assert r["slots"] == {"material_code": "M001", "delay_days": 14}
    assert r["llm_used"] is False
    mat = session.scalar(select(Material).where(Material.code == "M001"))
    expected = ImpactAnalyzer(session).analyze_supplier_delay(mat.id, 14)
    assert r["result"] == expected
    sh = next(o for o in r["result"]["affected_orders"]
              if o["order_code"] == "WO-2027-001")
    assert (sh["producible_before"], sh["producible_after"]) == (140, 64)
    assert any("M001" in a for a in r["assumptions"])  # 电芯 alias disclosed


@pytest.mark.parametrize("text,days", [
    ("电芯延期两周", 14), ("M001 延期十四天", 14), ("电芯推迟一周", 7),
    ("域控制器延期 30 天", 30), ("磷酸铁锂电芯延期3天", 3),
])
def test_delay_variants(session, text, days):
    r = ask(session, text)
    assert r["supported"] and r["slots"]["delay_days"] == days


def test_delay_lfp_not_confused_with_primary(session):
    r = ask(session, "磷酸铁锂电芯延期3天")
    assert r["slots"]["material_code"] == "M002"


def test_delay_missing_days_asks_clarification(session):
    r = ask(session, "电芯供应商延期了")
    assert not r["supported"] and r["status"] == "needs_clarification"
    assert r["result"] is None and r["examples"]


def test_delay_half_month_not_assumed(session):
    r = ask(session, "电芯延期半个月")
    assert not r["supported"] and r["status"] == "needs_clarification"


def test_delay_missing_material_asks(session):
    r = ask(session, "供应商延期14天")
    assert not r["supported"] and r["status"] == "needs_clarification"


def test_delay_by_supplier_name(session):
    r = ask(session, "华东电芯科技延期14天")
    assert r["supported"] and r["slots"]["material_code"] == "M001"
    assert r["slots"]["supplier"] == "华东电芯科技"


# ---- order impact ----
def test_shanghai_shortage_numbers_from_engine(session):
    r = ask(session, "上海订单缺多少料")
    assert r["intent"] == "order_impact"
    assert r["slots"]["order_code"] == "WO-2027-001"
    order = session.scalar(select(ProductionOrder).where(
        ProductionOrder.code == "WO-2027-001"))
    assert r["result"] == ImpactAnalyzer(session).analyze_order(order)
    assert "46296" in r["answer"] and "140" in r["answer"]


def test_hefei_order_by_city(session):
    r = ask(session, "合肥订单能生产多少台？")
    assert r["slots"]["order_code"] == "WO-2027-002"
    assert r["result"]["producible_qty"] == 150


def test_order_by_code(session):
    r = ask(session, "WO-2027-001 缺口是多少")
    assert r["slots"]["order_code"] == "WO-2027-001"


def test_unknown_order_code_not_invented(session):
    r = ask(session, "WO-2027-999 缺多少料")
    assert not r["supported"] and r["result"] is None


def test_unspecified_order_defaults_with_disclosure(session):
    r = ask(session, "订单缺多少料")
    assert r["supported"] and r["slots"]["order_code"] == "WO-2027-001"
    assert any("默认" in a for a in r["assumptions"])


# ---- plan generation ----
def test_generate_plans_preview_not_persisted(session):
    before = len(list(session.scalars(select(Plan))))
    r = ask(session, "生成处置方案")
    assert r["intent"] == "generate_plans"
    assert r["result"]["persisted"] is False
    assert len(r["result"]["plans"]) == 5
    top = r["result"]["plans"][0]
    assert top["strategy"] == "combined" and top["producible_after"] == 200
    assert len(list(session.scalars(select(Plan)))) == before
    assert any("未落库" in a for a in r["assumptions"])


def test_generate_plans_persist_creates_drafts_only(session):
    r = ask(session, "为上海订单生成处置方案", persist_plans=True)
    assert r["result"]["persisted"] is True
    plans = list(session.scalars(select(Plan)))
    assert len(plans) == 5 and all(p.status == "DRAFT" for p in plans)


def test_generate_plans_no_shortage_order(session):
    r = ask(session, "为合肥订单生成处置方案")
    assert r["supported"] and r["result"]["plans"] == []


# ---- bom / overview / integrity ----
def test_bom_expand_with_qty(session):
    r = ask(session, "EV-X1 生产200台需要哪些物料？")
    assert r["intent"] == "bom_expand" and r["slots"]["qty"] == 200
    cells = next(x for x in r["result"]["requirements"] if x["code"] == "M001")
    # 200 vehicles * 8 modules * 96 cells * 1.02 scrap, hand-computed.
    assert cells["gross_qty"] == pytest.approx(200 * 8 * 96 * 1.02)


def test_overview(session):
    r = ask(session, "现在有哪些供应链异常？")
    assert r["intent"] == "overview"
    assert len(r["result"]["orders"]) == 2
    assert sum(o["at_risk"] for o in r["result"]["orders"]) == 1


def test_integrity(session):
    r = ask(session, "检查一下数据完整性")
    assert r["intent"] == "integrity_check"
    assert any(i["type"] == "unvalidated_substitute"
               for i in r["result"]["issues"])


# ---- unsupported / safety ----
@pytest.mark.parametrize("text", [
    "今天天气怎么样", "帮我写一首诗", "股价会涨吗", "", "   ",
])
def test_unsupported_explicit(session, text):
    r = ask(session, text)
    assert not r["supported"] and r["result"] is None and r["examples"]


@pytest.mark.parametrize("text", [
    "批准这个方案", "直接执行方案", "回滚方案", "删除库存", "修改库存数量",
])
def test_mutating_requests_refused(session, text):
    r = ask(session, text)
    assert not r["supported"] and r["result"] is None


# ---- API surface ----
def test_agent_api_and_capabilities():
    caps = client.get("/agent/capabilities")
    assert caps.status_code == 200
    assert caps.json()["llm_required"] is False
    assert caps.json()["examples"]
    r = client.post("/agent/ask", json={"text": "上海订单缺多少料"})
    assert r.status_code == 200 and r.json()["supported"] is True
    assert client.post("/agent/ask", json={"text": ""}).status_code == 422
    assert client.post("/agent/ask",
                       json={"text": "x" * 501}).status_code == 422

"""Stage 2A: resource-arc catalog + semantic fixes.

Shared substitute pool, whole-PO expedite, residual split combination.
"""
import pytest
from sqlalchemy import select

from app.models import Material, ProductionOrder, Substitute
from app.optimization.catalog import build_catalog
from app.plans import PlanGenerator


@pytest.fixture()
def order(session):
    return session.scalar(select(ProductionOrder).where(
        ProductionOrder.code == "WO-2027-001"))


def test_catalog_arcs_seed(session, order):
    gen = PlanGenerator(session)
    _, shortages = gen.shortages_for(order)
    cat = build_catalog(gen, order, shortages)
    kinds = {(a.kind, a.material_code) for a in cat.arcs}
    assert ("substitute", "M001") in kinds
    assert ("transfer", "M001") in kinds
    assert ("transfer", "M400") in kinds
    assert ("expedite", "M001") in kinds
    exp = next(a for a in cat.arcs if a.kind == "expedite")
    assert exp.whole is True and exp.capacity_cover == pytest.approx(80000)
    assert exp.fixed_cost == 5000
    sub = next(a for a in cat.arcs if a.kind == "substitute")
    assert sub.pool_capacity == pytest.approx(19000)
    assert sub.capacity_cover == pytest.approx(19000 / 1.08)
    assert cat.pools == {"substitute:M002": pytest.approx(19000)}
    assert cat.assumption_version == "planning-assumptions-v1"
    assert len(cat.fingerprint()) == 64


def test_shared_substitute_pool_not_double_counted(session, order):
    # Add a second validated relation drawing on the same M002 pool.
    mats = {m.code: m for m in session.scalars(select(Material))}
    session.add(Substitute(material_id=mats["M400"].id,
                           substitute_id=mats["M002"].id, ratio=10.0,
                           validated=True, note="test shared pool"))
    session.commit()
    gen = PlanGenerator(session)
    _, shortages = gen.shortages_for(order)
    actions = gen.probe_substitutes(order, shortages)["actions"]
    total_consumed = sum(a["qty"] for a in actions)
    assert total_consumed <= 19000 + 1e-6
    # M400 shortage is 5, ratio 10 -> consumes 50 of the pool.
    assert total_consumed == pytest.approx(19000)


def test_expedite_whole_po_semantics(session, order):
    gen = PlanGenerator(session)
    _, shortages = gen.shortages_for(order)
    actions = gen.probe_expedites(order, shortages)["actions"]
    assert len(actions) == 1
    assert actions[0]["qty"] == pytest.approx(80000)
    assert actions[0]["total_cost"] == pytest.approx(89000)


def test_residual_split_combines_with_resource_actions(session, order):
    gen = PlanGenerator(session)
    baseline, _ = gen.shortages_for(order)
    plans = {p["strategy"]: p for p in gen.generate(order)}
    transfer = plans["transfer"]          # producible 194, residual 6
    merged = gen.attach_residual_split(order, baseline, transfer)
    split = next(a for a in merged["actions"]
                 if a["action_type"] == "split")
    assert split["qty"] == pytest.approx(6)
    assert split["detail"]["deliver_now"] == 194
    assert merged["producible_after"] == 194
    assert merged["total_cost"] == pytest.approx(
        transfer["total_cost"] + 6 * 12 * 1200)
    # Fully-covering candidate gets no split.
    combined = gen.attach_residual_split(order, baseline, plans["combined"])
    assert not any(a["action_type"] == "split"
                   for a in combined["actions"])

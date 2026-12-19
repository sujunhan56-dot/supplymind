"""Phase 4 plan engine: hand-checked numbers on the synthetic dataset.

Baseline WO-2027-001 (Shanghai, 200 vehicles, due base+14):
  M001 demand 127296, usable 21000, on-time inbound 60000 -> shortage 46296
  M400 demand 200, usable 195 -> shortage 5
  producible 140.
"""
import pytest
from sqlalchemy import select

from app.models import Inventory, Material, ProductionOrder, Substitute
from app.plans import PlanGenerator


@pytest.fixture()
def order(session):
    return session.scalar(select(ProductionOrder).where(
        ProductionOrder.code == "WO-2027-001"))


@pytest.fixture()
def plans(session, order):
    return {p["strategy"]: p for p in PlanGenerator(session).generate(order)}


def test_generates_all_strategies_ranked(plans):
    assert set(plans) == {"substitute", "transfer", "expedite", "split", "combined"}
    ranks = sorted(p["rank"] for p in plans.values())
    assert ranks == [1, 2, 3, 4, 5]
    assert plans["combined"]["rank"] == 1
    assert plans["combined"]["recommended"] is True


def test_combined_fully_covers(plans):
    combined = plans["combined"]
    assert combined["producible_before"] == 140
    assert combined["producible_after"] == 200
    assert combined["fully_covers"] is True
    assert combined["remaining_leaf_shortages"] == {}


def test_substitute_uses_only_validated_and_usable_stock(plans):
    sub = plans["substitute"]
    assert len(sub["actions"]) == 1
    action = sub["actions"][0]
    # M002 usable = 20000 - 1000 safety = 19000; ratio 1.08 -> cover 17592.59
    assert action["qty"] == pytest.approx(19000)
    assert action["cover_qty"] == pytest.approx(19000 / 1.08)
    assert action["detail"]["validated"] is True
    assert sub["producible_after"] == 163
    assert sub["remaining_leaf_shortages"]["M400"] == pytest.approx(5)


def test_unvalidated_substitute_never_used(session, order):
    # Reverse direction M002->M001 is unvalidated; make M002 the shortage by
    # checking generator output never references an unvalidated relation.
    gen = PlanGenerator(session)
    for plan in gen.generate(order):
        for action in plan["actions"]:
            if action["action_type"] == "substitute":
                rel = session.scalar(select(Substitute).where(
                    Substitute.material_id == action["material_id"],
                    Substitute.substitute_id == action["substitute_id"]))
                assert rel is not None and rel.validated


def test_transfer_respects_donor_own_need(plans):
    transfer = plans["transfer"]
    cell = next(a for a in transfer["actions"] if a["cover_qty"] > 1000)
    # Hefei M001 usable 86000, own need 84211.2-40000=44211.2 -> surplus 41788.8
    assert cell["qty"] == pytest.approx(41788.8, abs=0.1)
    assert cell["detail"]["donor_surplus"] == pytest.approx(41788.8, abs=0.1)
    assert transfer["producible_after"] == 194
    assert transfer["remaining_leaf_shortages"]["M001"] == pytest.approx(4507.2, abs=0.1)


def test_expedite_pulls_late_po_to_due_date(plans):
    expedite = plans["expedite"]
    assert len(expedite["actions"]) == 1
    action = expedite["actions"][0]
    # Stage 2A whole-PO semantics: execution moves the entire PO ETA,
    # so qty/cover are the whole PO (80000), not the shortage slice.
    assert action["qty"] == pytest.approx(80000)
    assert action["cover_qty"] == pytest.approx(80000)
    assert action["detail"]["whole_po"] is True
    assert expedite["total_cost"] == pytest.approx(5000 + 80000 * 4.2 * 0.25)
    assert action["detail"]["po_code"] == "PO-1002"
    assert action["detail"]["eta_after"] < action["detail"]["eta_before"]
    # M400 shortage remains, so producible caps at 195, honestly reported.
    assert expedite["producible_after"] == 195
    assert expedite["remaining_leaf_shortages"] == {"M400": pytest.approx(5)}


def test_split_delivers_producible_now(plans):
    split = plans["split"]
    action = split["actions"][0]
    assert action["detail"]["deliver_now"] == 140
    assert action["detail"]["deliver_later"] == 60
    assert action["detail"]["delay_days"] == 12  # PO-1002 eta base+26, due base+14
    assert split["total_cost"] == pytest.approx(60 * 12 * 1200)
    assert split["producible_after"] == 140


def test_costs_are_positive_and_ordered_by_score(plans):
    for plan in plans.values():
        assert plan["total_cost"] > 0
        assert 0 <= plan["risk_score"] <= 1
    scores = [p["score"] for p in sorted(plans.values(), key=lambda p: p["rank"])]
    assert scores == sorted(scores, reverse=True)


def test_no_shortage_no_plans(session):
    order = session.scalar(select(ProductionOrder).where(
        ProductionOrder.code == "WO-2027-002"))
    assert PlanGenerator(session).generate(order) == []


def test_generate_is_read_only(session, order):
    before = {(i.factory_id, i.material_id): (i.on_hand, i.allocated)
              for i in session.scalars(select(Inventory))}
    PlanGenerator(session).generate(order)
    after = {(i.factory_id, i.material_id): (i.on_hand, i.allocated)
             for i in session.scalars(select(Inventory))}
    assert before == after


def test_persist_creates_draft_plans(session, order):
    gen = PlanGenerator(session)
    persisted = gen.persist(order, gen.generate(order), created_by="planner")
    assert len(persisted) == 5
    assert all(p.status == "DRAFT" and p.version == 1 for p in persisted)
    assert len({p.code for p in persisted}) == 5

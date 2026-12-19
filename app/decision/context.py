"""DecisionContext + business-data snapshot hashing."""
from __future__ import annotations

import hashlib
import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import (BomItem, ExceptionCase, Inventory, Material,
                      ProductionOrder, PurchaseOrder, Substitute)


def canonical_hash(payload) -> str:
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, ensure_ascii=False, default=str
    ).encode()).hexdigest()


def snapshot_hash(session: Session) -> str:
    """Verifiable fingerprint of the business data a run saw.

    Covers orders, inventory, purchase orders, substitutes and BOM —
    everything that can change a number. Replay-check compares this
    hash; it does not re-execute tools or writes.
    """
    def rows(model, fields):
        return sorted(tuple(str(getattr(r, f)) for f in fields)
                      for r in session.scalars(select(model)))
    return canonical_hash({
        "orders": rows(ProductionOrder,
                       ["code", "factory_id", "product_id", "qty",
                        "due_date", "status"]),
        "inventory": rows(Inventory,
                          ["factory_id", "material_id", "on_hand",
                           "allocated", "safety_stock"]),
        "purchase_orders": rows(PurchaseOrder,
                                ["code", "supplier_id", "factory_id",
                                 "material_id", "qty", "eta", "status",
                                 "unit_price"]),
        "substitutes": rows(Substitute,
                            ["material_id", "substitute_id", "ratio",
                             "validated"]),
        "bom": rows(BomItem, ["parent_id", "child_id", "qty_per",
                              "scrap_rate", "unit"]),
    })


def build_context(session: Session, case: ExceptionCase,
                  structured_params: dict | None) -> dict:
    params = dict(structured_params or {})
    snapshot = {}
    try:
        snapshot = json.loads(case.snapshot or "{}")
    except json.JSONDecodeError:
        snapshot = {}
    if snapshot.get("purchase_order_code") and "purchase_order_code" not in params:
        params["purchase_order_code"] = snapshot["purchase_order_code"]
    ctx = {
        "exception_code": case.code, "source": case.source,
        "exception_type": case.type,
        "material_code": case.material.code if case.material else snapshot.get("material_code"),
        "factory_code": case.factory.code if case.factory else snapshot.get("factory_code"),
        "order_code": case.order.code if case.order else snapshot.get("order_code"),
        "risk_level": case.risk_level,
        "expected_impact_date": (case.expected_impact_date.isoformat()
                                 if case.expected_impact_date else None),
        "description": case.description,
        "structured_params": params,
        "unknowns": [],
    }
    ctx["context_hash"] = canonical_hash(
        {k: v for k, v in ctx.items() if k != "description"})
    return ctx

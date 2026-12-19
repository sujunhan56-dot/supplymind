"""Typed tool input schemas (stage 1). Unknown fields are rejected."""
from pydantic import BaseModel, ConfigDict, Field


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ContextIn(_In):
    exception_code: str = Field(min_length=1)


class OrderImpactIn(_In):
    order_code: str = Field(min_length=1)


class SupplierDelayIn(_In):
    material_code: str = Field(min_length=1)
    delay_days: int = Field(ge=0, le=365)
    purchase_order_code: str | None = None
    supplier_code: str | None = None


class ProbeIn(_In):
    order_code: str = Field(min_length=1)


class GenerateIn(_In):
    order_code: str = Field(min_length=1)
    probe_fingerprint: str = Field(min_length=1)


class PersistIn(_In):
    order_code: str = Field(min_length=1)
    candidate_count: int = Field(ge=1, le=20)


class OptimizeIn(_In):
    order_code: str = Field(min_length=1)
    probe_fingerprint: str = Field(min_length=1)
    preference: str = Field(default="balanced",
                            pattern="^(balanced|cost|lead|risk)$")
    budget_cap: float | None = Field(default=None, gt=0)
    lead_cap: float | None = Field(default=None, ge=0)
    risk_cap: float | None = Field(default=None, ge=0, le=1)

"""Structured LLM outputs. Unknown fields are rejected."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


ExceptionType = Literal[
    "物料短缺", "供应商延期", "采购到货延迟", "替代料未验证",
    "设备故障", "来料质量异常", "质量问题", "物流异常", "运输延误",
]


class ExtractedSlots(_Strict):
    exception_type: ExceptionType | None = None
    material_code: str | None = Field(default=None, max_length=32)
    factory_code: str | None = Field(default=None, max_length=32)
    order_code: str | None = Field(default=None, max_length=32)
    supplier_code: str | None = Field(default=None, max_length=32)
    purchase_order_code: str | None = Field(default=None, max_length=32)
    delay_days: int | None = Field(default=None, ge=0, le=365)
    risk_level: Literal["高", "中", "低"] | None = None
    preference: Literal["balanced", "cost", "lead", "risk"] | None = None
    budget_cap: float | None = Field(default=None, gt=0)
    lead_cap: float | None = Field(default=None, ge=0)
    risk_cap: float | None = Field(default=None, ge=0, le=1)
    confidence: float = Field(default=0.0, ge=0, le=1)
    evidence_spans: list[str] = Field(default_factory=list, max_length=8)
    unknowns: list[str] = Field(default_factory=list, max_length=16)


class ClarificationQuestion(_Strict):
    """LLM may only phrase a question about rule-computed missing
    slots; it cannot add slots, values, tools, or permissions."""
    question: str = Field(min_length=1, max_length=512)


class ToolSuggestion(_Strict):
    tool: str = Field(min_length=1, max_length=64)
    args: dict = Field(default_factory=dict)
    reason: str = Field(default="", max_length=512)


MetricField = Literal[
    "rank", "strategy", "title", "producible_before", "producible_after",
    "planned_qty", "total_cost", "lead_time_impact_days", "risk_score",
    "score", "fully_covers",
]


class MetricReference(_Strict):
    candidate_key: str = Field(min_length=1, max_length=64)
    field: MetricField


class ExplanationSegment(_Strict):
    text_template: str = Field(min_length=1, max_length=1000)
    metric_refs: list[MetricReference] = Field(
        default_factory=list, max_length=12)


class ExplanationDraft(_Strict):
    segments: list[ExplanationSegment] = Field(min_length=1, max_length=12)

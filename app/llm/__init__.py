"""Stage-3 LLM boundary: understanding/extraction/clarification/explanation only.

Deterministic engines remain authoritative for every quantity, cost,
lead time, risk, feasibility and workflow transition.
"""
from .audit import (AuditPersistenceError, SqlAlchemyAuditSink,
                    startup_audit_recovery)
from .budget import (BudgetExceeded, BudgetPolicy, BudgetedProvider,
                     DailyCostLedger, RuntimeBudget, compute_retry_delay,
                     governed_provider, retry_decision)
from .usage import (CostEstimate, CostEstimator, ModelPrice,
                    PricingConfig, Usage, normalize_usage)
from .clarification import (ClarificationConflict, ClarificationExpired,
                            answer_clarification, get_clarification,
                            start_clarification)
from .explanation import explain_pareto_candidates
from .extraction import extract_exception
from .provider import (LLMError, LLMResult, LLMUnavailable, MockProvider,
                       NullProvider, OpenAICompatibleProvider,
                       parse_retry_after, provider_from_env)
from .schemas import ExtractedSlots, ToolSuggestion

__all__ = [
    "ExtractedSlots", "LLMError", "LLMResult", "LLMUnavailable",
    "MockProvider", "NullProvider", "OpenAICompatibleProvider",
    "ToolSuggestion", "BudgetExceeded", "BudgetPolicy", "BudgetedProvider",
    "ClarificationConflict",
    "ClarificationExpired", "answer_clarification",
    "explain_pareto_candidates", "extract_exception",
    "governed_provider", "RuntimeBudget", "DailyCostLedger",
    "compute_retry_delay", "retry_decision",
    "AuditPersistenceError", "SqlAlchemyAuditSink",
    "startup_audit_recovery",
    "CostEstimate", "CostEstimator", "ModelPrice", "PricingConfig",
    "Usage", "normalize_usage",
    "get_clarification", "parse_retry_after", "provider_from_env",
    "start_clarification",
]

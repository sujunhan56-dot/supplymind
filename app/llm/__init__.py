"""Stage-3A LLM boundary: understanding/extraction only.

Deterministic engines remain authoritative for every quantity, cost,
lead time, risk, feasibility and workflow transition.
"""
from .extraction import extract_exception
from .provider import (LLMError, LLMResult, LLMUnavailable, MockProvider,
                       NullProvider, OpenAICompatibleProvider,
                       provider_from_env)
from .schemas import ExtractedSlots, ToolSuggestion

__all__ = [
    "ExtractedSlots", "LLMError", "LLMResult", "LLMUnavailable",
    "MockProvider", "NullProvider", "OpenAICompatibleProvider",
    "ToolSuggestion", "extract_exception", "provider_from_env",
]

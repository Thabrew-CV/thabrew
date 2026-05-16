"""LLM event router (Phase 7).

Public surface:
  - `LLMClient`             — async wrapper around `anthropic.AsyncAnthropic`
                              with cost tracking + budget guardrails.
  - `LLMResult`             — structured return shape from `LLMClient.call`.
  - `LLMScannerHalted`      — raised when daily spend exceeds the halt
                              multiplier. Scanner only — other strategies
                              keep running.
  - `BudgetState`           — current spend posture (HEALTHY / APPROACHING /
                              OVER / HALTED). Lets tests + the scanner reason
                              about which model the next call will use.
  - `pricing_for_model`     — strict lookup; raises on unknown model so
                              cost can never silently default to zero.
"""

from thabrew.llm.client import (
    BudgetState,
    LLMClient,
    LLMResult,
    LLMScannerHalted,
    pricing_for_model,
)
from thabrew.llm.parser import parse_llm_response
from thabrew.llm.prefilter import RelevanceConfig, pre_filter_items
from thabrew.llm.prompts import EVENT_ANALYSIS_TOOL, render_event_analysis_prompt
from thabrew.llm.schemas import (
    FeedItem,
    HedgeLeg,
    LLMProposal,
    LLMProposals,
)

__all__ = [
    "EVENT_ANALYSIS_TOOL",
    "BudgetState",
    "FeedItem",
    "HedgeLeg",
    "LLMClient",
    "LLMProposal",
    "LLMProposals",
    "LLMResult",
    "LLMScannerHalted",
    "RelevanceConfig",
    "parse_llm_response",
    "pre_filter_items",
    "pricing_for_model",
    "render_event_analysis_prompt",
]

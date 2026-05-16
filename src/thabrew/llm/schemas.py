"""Pydantic schemas for the LLM event router (Phase 7 step 2).

Three shapes live here:

  * `FeedItem`      — the input rows the scanner passes to the LLM. One
                      per news article / social post / on-chain event /
                      polymarket-market-of-interest. Step 3 will populate
                      these from real feeds; step 2 only needs the shape.
  * `LLMProposal`   — one tradeable setup emitted by the LLM. Confidence
                      is constrained to the venture-policy floor at parse
                      time (Field(ge=0.60)). Venue-specific fields are
                      optional but cross-validated by venue.
  * `HedgeLeg`      — a single leg of a hedge proposal. Same field set as
                      a venue-specific proposal sans the LLM-level
                      thesis/catalyst/confidence (those live on the
                      parent `LLMProposal`).

The wrapping shape the LLM returns is `LLMProposals(proposals=[...])`.
We derive the tool JSON schema directly from these Pydantic models via
`model_json_schema()` so the tool contract + parser have a single source
of truth.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

# ────────────────────────────────────────────────────────────────────────────
# Inputs — feed items fed to the LLM
# ────────────────────────────────────────────────────────────────────────────


FeedItemType = Literal[
    "news",
    "social",
    "onchain",
    "market_structure",     # funding spikes, OI jumps, liquidation cascades
    "polymarket_market",    # surfaced by the Gamma feed as an asymmetric-bet candidate
]


class FeedItem(BaseModel):
    """One item the scanner has decided is worth presenting to the LLM.

    Pre-LLM filtering (age < 60 min, dedup, symbol-relevance) happens
    upstream. The LLM sees only items the pre-filter approved.
    """

    model_config = ConfigDict(frozen=True)

    id: str
    type: FeedItemType
    timestamp: datetime
    symbols: list[str] = Field(default_factory=list)
    content: str
    source: str                  # cryptopanic | coindesk | gamma | whale_alert | ...
    url: str | None = None
    # Polymarket-market items carry extra context the LLM uses to size
    # asymmetric bets (see docs/02-strategies.md -> Strategy 2 -> Asymmetric
    # Polymarket bets). For non-polymarket items this is None.
    polymarket_meta: dict | None = None


# ────────────────────────────────────────────────────────────────────────────
# Outputs — LLM proposals
# ────────────────────────────────────────────────────────────────────────────


ProposalVenue = Literal["hyperliquid", "bybit", "polymarket", "hedge"]
ProposalSide = Literal["long", "short", "yes", "no"]


# Floor enforced at schema time per docs/03-risk-rules.md. The risk
# manager would reject anything below 0.60 with LOW_CONFIDENCE; we save
# a round trip and surface bad LLM output as a parse failure instead.
_CONFIDENCE_FLOOR = 0.60


class HedgeLeg(BaseModel):
    """A single leg of a hedge proposal. The parent LLMProposal carries
    thesis/catalyst/confidence; each leg specifies how to execute its
    side."""

    model_config = ConfigDict(frozen=True)

    venue: Literal["hyperliquid", "bybit", "polymarket"]
    symbol_or_market: str
    side: ProposalSide
    # Perp-only fields.
    suggested_stop_pct: float | None = Field(default=None, gt=0, le=0.10)
    suggested_tp_pct: float | None = Field(default=None, gt=0, le=0.30)
    # Polymarket-only fields.
    polymarket_entry_price_max: float | None = Field(default=None, gt=0, lt=1.0)
    polymarket_target_price: float | None = Field(default=None, gt=0, le=1.0)

    @model_validator(mode="after")
    def _validate_venue_fields(self) -> HedgeLeg:
        return _validate_venue_fields_on(self)  # type: ignore[return-value]


class LLMProposal(BaseModel):
    """One tradeable setup emitted by the LLM.

    Field-by-field comments map to `docs/02-strategies.md -> Strategy 2 ->
    LLM prompt structure`. The cross-field validator below enforces
    per-venue field requirements (perp fields required for hyperliquid/
    bybit; polymarket fields required for polymarket; hedge_legs required
    for hedge).
    """

    model_config = ConfigDict(frozen=True)

    # Lineage — links back to the source feed items so the operator can
    # audit "why did the bot propose this?".
    item_ids: list[str] = Field(min_length=1)

    venue: ProposalVenue
    symbol_or_market: str
    side: ProposalSide | None = None      # None for hedge venue (legs carry side)

    thesis: str = Field(min_length=10, max_length=400)
    catalyst: str = Field(min_length=5, max_length=200)

    # Confidence floor enforced here so a sub-floor LLM emission becomes
    # a Pydantic ValidationError that the parser logs + drops, never a
    # downstream risk-manager round trip.
    confidence: float = Field(ge=_CONFIDENCE_FLOOR, le=1.0)

    time_horizon_hours: int = Field(gt=0, le=180 * 24)  # cap at Polymarket's 180d

    # Perp-only fields. Null for polymarket / hedge.
    suggested_stop_pct: float | None = Field(default=None, gt=0, le=0.10)
    suggested_tp_pct: float | None = Field(default=None, gt=0, le=0.30)

    # Polymarket-only fields. Null for perps / hedge.
    polymarket_entry_price_max: float | None = Field(default=None, gt=0, lt=1.0)
    polymarket_target_price: float | None = Field(default=None, gt=0, le=1.0)

    # Hedge-only field. Null for non-hedge proposals.
    hedge_legs: list[HedgeLeg] | None = None

    # Free-form risk callouts the LLM wants the operator to see. Examples:
    # "thin order book", "resolution date assumes Fed schedule unchanged",
    # "small sample of comparable past catalysts". Empty list when none.
    risk_flags: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_venue_fields(self) -> LLMProposal:
        return _validate_proposal_venue_fields(self)


class LLMProposals(BaseModel):
    """The top-level envelope the LLM returns. Empty list = no actionable
    setups found in the batch (correct behavior — the spec explicitly
    asks the LLM not to invent proposals)."""

    model_config = ConfigDict(frozen=True)

    proposals: list[LLMProposal] = Field(default_factory=list)


# ────────────────────────────────────────────────────────────────────────────
# Cross-field validators (shared between LLMProposal and HedgeLeg)
# ────────────────────────────────────────────────────────────────────────────


def _validate_proposal_venue_fields(proposal: LLMProposal) -> LLMProposal:
    """Enforce that the right venue-specific fields are populated.

    Rules:
      - venue in {hyperliquid, bybit}: side in {long, short},
        suggested_stop_pct + suggested_tp_pct both required,
        polymarket fields must be None, hedge_legs must be None.
      - venue == polymarket: side in {yes, no},
        polymarket_entry_price_max + polymarket_target_price required,
        perp fields must be None, hedge_legs must be None.
      - venue == hedge: hedge_legs required (>= 2 legs); side, perp
        fields, and polymarket fields on the parent must be None
        (the legs carry their own).
    """
    v = proposal.venue
    if v in ("hyperliquid", "bybit"):
        if proposal.side not in ("long", "short"):
            raise ValueError(
                f"side for {v} must be 'long' or 'short', got {proposal.side!r}"
            )
        if proposal.suggested_stop_pct is None or proposal.suggested_tp_pct is None:
            raise ValueError(
                f"{v} proposals require suggested_stop_pct + suggested_tp_pct"
            )
        if (
            proposal.polymarket_entry_price_max is not None
            or proposal.polymarket_target_price is not None
        ):
            raise ValueError(
                f"{v} proposals must not set polymarket_* fields"
            )
        if proposal.hedge_legs is not None:
            raise ValueError(f"{v} proposals must not set hedge_legs")
    elif v == "polymarket":
        if proposal.side not in ("yes", "no"):
            raise ValueError(
                f"side for polymarket must be 'yes' or 'no', got {proposal.side!r}"
            )
        if (
            proposal.polymarket_entry_price_max is None
            or proposal.polymarket_target_price is None
        ):
            raise ValueError(
                "polymarket proposals require polymarket_entry_price_max + "
                "polymarket_target_price"
            )
        if (
            proposal.suggested_stop_pct is not None
            or proposal.suggested_tp_pct is not None
        ):
            raise ValueError(
                "polymarket proposals must not set perp suggested_*_pct fields"
            )
        if proposal.hedge_legs is not None:
            raise ValueError("polymarket proposals must not set hedge_legs")
        # Target > entry sanity — selling back has to be at a higher price.
        if (
            proposal.polymarket_target_price is not None
            and proposal.polymarket_entry_price_max is not None
            and proposal.polymarket_target_price <= proposal.polymarket_entry_price_max
        ):
            raise ValueError(
                f"polymarket_target_price ({proposal.polymarket_target_price}) "
                f"must be > polymarket_entry_price_max "
                f"({proposal.polymarket_entry_price_max})"
            )
    elif v == "hedge":
        if proposal.hedge_legs is None or len(proposal.hedge_legs) < 2:
            raise ValueError(
                "hedge proposals require >= 2 hedge_legs"
            )
        if proposal.side is not None:
            raise ValueError(
                "hedge proposals must not set top-level side; legs carry their own"
            )
        if (
            proposal.suggested_stop_pct is not None
            or proposal.suggested_tp_pct is not None
            or proposal.polymarket_entry_price_max is not None
            or proposal.polymarket_target_price is not None
        ):
            raise ValueError(
                "hedge proposals must not set venue-specific fields on the "
                "parent; legs carry their own"
            )
    # else branch unreachable — Literal type bounds the value.
    return proposal


def _validate_venue_fields_on(leg: HedgeLeg) -> HedgeLeg:
    """Same per-venue rules applied to a single hedge leg."""
    v = leg.venue
    if v in ("hyperliquid", "bybit"):
        if leg.side not in ("long", "short"):
            raise ValueError(
                f"hedge leg side for {v} must be 'long' or 'short', got {leg.side!r}"
            )
        if leg.suggested_stop_pct is None or leg.suggested_tp_pct is None:
            raise ValueError(
                f"hedge leg on {v} requires suggested_stop_pct + suggested_tp_pct"
            )
        if (
            leg.polymarket_entry_price_max is not None
            or leg.polymarket_target_price is not None
        ):
            raise ValueError(
                f"hedge leg on {v} must not set polymarket_* fields"
            )
    elif v == "polymarket":
        if leg.side not in ("yes", "no"):
            raise ValueError(
                f"hedge leg side for polymarket must be 'yes' or 'no', "
                f"got {leg.side!r}"
            )
        if (
            leg.polymarket_entry_price_max is None
            or leg.polymarket_target_price is None
        ):
            raise ValueError(
                "hedge leg on polymarket requires polymarket_entry_price_max + "
                "polymarket_target_price"
            )
        if leg.suggested_stop_pct is not None or leg.suggested_tp_pct is not None:
            raise ValueError(
                "hedge leg on polymarket must not set perp suggested_*_pct fields"
            )
    return leg


__all__ = [
    "FeedItem",
    "FeedItemType",
    "HedgeLeg",
    "LLMProposal",
    "LLMProposals",
    "ProposalSide",
    "ProposalVenue",
]

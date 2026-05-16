"""Tests for `thabrew.llm.schemas`.

Cover:
  - Pydantic validation of LLMProposal across all four venue paths.
  - Confidence floor enforcement (0.60 hard at schema level).
  - Cross-field validators (perp vs polymarket vs hedge field combos).
  - HedgeLeg validates the same way as the proposal-level perp/poly rules.
  - target_price > entry_price_max for Polymarket.
  - JSON-schema generation succeeds (smoke).
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from thabrew.llm.schemas import (
    FeedItem,
    HedgeLeg,
    LLMProposal,
    LLMProposals,
)

# ────────────────────────────────────────────────────────────────────────────
# FeedItem smoke
# ────────────────────────────────────────────────────────────────────────────


class TestFeedItem:
    def test_minimum_fields(self) -> None:
        item = FeedItem(
            id="i-1",
            type="news",
            timestamp=datetime(2026, 5, 14, 12, 0, tzinfo=UTC),
            content="some news",
            source="coindesk",
        )
        assert item.symbols == []
        assert item.polymarket_meta is None

    def test_polymarket_market_with_meta(self) -> None:
        item = FeedItem(
            id="pm-1",
            type="polymarket_market",
            timestamp=datetime(2026, 5, 14, 12, 0, tzinfo=UTC),
            content="Fed cuts rates in June?",
            source="gamma",
            polymarket_meta={
                "slug": "fed-cuts-june-2026",
                "yes_price": 0.15,
                "no_price": 0.85,
                "volume_24h_usd": 82000,
                "resolves_at": "2026-06-18T18:00:00Z",
            },
        )
        assert item.polymarket_meta["yes_price"] == 0.15  # type: ignore[index]


# ────────────────────────────────────────────────────────────────────────────
# Confidence floor
# ────────────────────────────────────────────────────────────────────────────


def _perp_proposal_kwargs(**overrides) -> dict:
    base = {
        "item_ids": ["i-1"],
        "venue": "hyperliquid",
        "symbol_or_market": "BTC",
        "side": "long",
        "thesis": "ETF inflow data + funding flip negative.",
        "catalyst": "Fidelity ETF inflow announcement",
        "confidence": 0.80,
        "time_horizon_hours": 24,
        "suggested_stop_pct": 0.03,
        "suggested_tp_pct": 0.07,
    }
    base.update(overrides)
    return base


class TestConfidenceFloor:
    def test_at_floor_accepted(self) -> None:
        p = LLMProposal(**_perp_proposal_kwargs(confidence=0.60))
        assert p.confidence == 0.60

    @pytest.mark.parametrize("conf", [0.0, 0.40, 0.59, 0.5999])
    def test_below_floor_rejected_at_parse_time(self, conf: float) -> None:
        with pytest.raises(ValidationError, match="confidence"):
            LLMProposal(**_perp_proposal_kwargs(confidence=conf))

    def test_above_one_rejected(self) -> None:
        with pytest.raises(ValidationError, match="confidence"):
            LLMProposal(**_perp_proposal_kwargs(confidence=1.01))


# ────────────────────────────────────────────────────────────────────────────
# Venue cross-field validation
# ────────────────────────────────────────────────────────────────────────────


class TestVenueCrossFields:
    def test_perp_happy(self) -> None:
        LLMProposal(**_perp_proposal_kwargs())

    def test_perp_missing_stop_rejected(self) -> None:
        with pytest.raises(ValidationError, match="suggested_stop_pct"):
            LLMProposal(**_perp_proposal_kwargs(suggested_stop_pct=None))

    def test_perp_invalid_side_rejected(self) -> None:
        with pytest.raises(ValidationError, match="side"):
            LLMProposal(**_perp_proposal_kwargs(side="yes"))

    def test_perp_with_polymarket_fields_rejected(self) -> None:
        with pytest.raises(ValidationError, match="polymarket_"):
            LLMProposal(
                **_perp_proposal_kwargs(polymarket_entry_price_max=0.15)
            )

    def test_polymarket_happy(self) -> None:
        LLMProposal(
            item_ids=["i-1"],
            venue="polymarket",
            symbol_or_market="fed-cuts-june-2026",
            side="yes",
            thesis="Market underpricing rate-cut probability.",
            catalyst="Powell dovish testimony",
            confidence=0.85,
            time_horizon_hours=36 * 24,
            polymarket_entry_price_max=0.15,
            polymarket_target_price=0.40,
        )

    def test_polymarket_target_must_exceed_entry(self) -> None:
        with pytest.raises(ValidationError, match="polymarket_target_price"):
            LLMProposal(
                item_ids=["i-1"], venue="polymarket",
                symbol_or_market="x", side="yes",
                thesis="thesis text here for length.",
                catalyst="catalyst text",
                confidence=0.80, time_horizon_hours=24,
                polymarket_entry_price_max=0.40,
                polymarket_target_price=0.30,
            )

    def test_polymarket_with_perp_fields_rejected(self) -> None:
        with pytest.raises(ValidationError, match="suggested_"):
            LLMProposal(
                item_ids=["i-1"], venue="polymarket",
                symbol_or_market="x", side="yes",
                thesis="thesis text here for length.",
                catalyst="catalyst text",
                confidence=0.80, time_horizon_hours=24,
                polymarket_entry_price_max=0.15,
                polymarket_target_price=0.40,
                suggested_stop_pct=0.02,
            )

    def test_polymarket_invalid_side_rejected(self) -> None:
        with pytest.raises(ValidationError, match="side"):
            LLMProposal(
                item_ids=["i-1"], venue="polymarket",
                symbol_or_market="x", side="long",
                thesis="thesis text here for length.",
                catalyst="catalyst text",
                confidence=0.80, time_horizon_hours=24,
                polymarket_entry_price_max=0.15,
                polymarket_target_price=0.40,
            )

    def test_hedge_happy(self) -> None:
        LLMProposal(
            item_ids=["i-1", "i-2"],
            venue="hedge",
            symbol_or_market="BTC + ETF-NO hedge",
            thesis="Win either way on the spot ETF decision Friday.",
            catalyst="Spot ETF decision Friday",
            confidence=0.80,
            time_horizon_hours=72,
            hedge_legs=[
                HedgeLeg(
                    venue="hyperliquid", symbol_or_market="BTC", side="long",
                    suggested_stop_pct=0.02, suggested_tp_pct=0.05,
                ),
                HedgeLeg(
                    venue="polymarket", symbol_or_market="etf-approved-no",
                    side="yes",
                    polymarket_entry_price_max=0.30,
                    polymarket_target_price=0.60,
                ),
            ],
        )

    def test_hedge_requires_two_legs(self) -> None:
        with pytest.raises(ValidationError, match="hedge_legs"):
            LLMProposal(
                item_ids=["i-1"],
                venue="hedge",
                symbol_or_market="x",
                thesis="thesis text here for length.",
                catalyst="catalyst text",
                confidence=0.80,
                time_horizon_hours=24,
                hedge_legs=None,
            )

    def test_hedge_with_top_level_side_rejected(self) -> None:
        with pytest.raises(ValidationError, match="side"):
            LLMProposal(
                item_ids=["i-1"], venue="hedge", symbol_or_market="x",
                side="long",
                thesis="thesis text here for length.",
                catalyst="catalyst text",
                confidence=0.80, time_horizon_hours=24,
                hedge_legs=[
                    HedgeLeg(
                        venue="hyperliquid", symbol_or_market="BTC", side="long",
                        suggested_stop_pct=0.02, suggested_tp_pct=0.05,
                    ),
                    HedgeLeg(
                        venue="polymarket", symbol_or_market="x", side="yes",
                        polymarket_entry_price_max=0.30,
                        polymarket_target_price=0.60,
                    ),
                ],
            )


# ────────────────────────────────────────────────────────────────────────────
# HedgeLeg standalone validation
# ────────────────────────────────────────────────────────────────────────────


class TestHedgeLeg:
    def test_perp_leg_happy(self) -> None:
        HedgeLeg(
            venue="hyperliquid", symbol_or_market="BTC", side="long",
            suggested_stop_pct=0.02, suggested_tp_pct=0.05,
        )

    def test_perp_leg_missing_stop_rejected(self) -> None:
        with pytest.raises(ValidationError, match="suggested_stop_pct"):
            HedgeLeg(
                venue="hyperliquid", symbol_or_market="BTC", side="long",
                suggested_tp_pct=0.05,
            )

    def test_polymarket_leg_happy(self) -> None:
        HedgeLeg(
            venue="polymarket", symbol_or_market="x", side="yes",
            polymarket_entry_price_max=0.30, polymarket_target_price=0.60,
        )

    def test_polymarket_leg_invalid_side_rejected(self) -> None:
        with pytest.raises(ValidationError, match="side"):
            HedgeLeg(
                venue="polymarket", symbol_or_market="x", side="long",
                polymarket_entry_price_max=0.30, polymarket_target_price=0.60,
            )


# ────────────────────────────────────────────────────────────────────────────
# JSON schema smoke
# ────────────────────────────────────────────────────────────────────────────


def test_json_schema_generation_smoke() -> None:
    schema = LLMProposals.model_json_schema()
    # Must include a $defs section because of nested LLMProposal / HedgeLeg.
    assert "$defs" in schema
    assert "LLMProposal" in schema["$defs"]
    # Confidence floor must be visible in the schema so the LLM sees it.
    proposal_schema = schema["$defs"]["LLMProposal"]
    assert proposal_schema["properties"]["confidence"]["minimum"] == 0.60

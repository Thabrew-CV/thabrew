"""Tests for `thabrew.llm.parser.parse_llm_response`.

Cover:
  - Happy path: valid proposals lift cleanly.
  - One bad proposal in batch is dropped, others retained.
  - Envelope failures (args not a dict, proposals not a list).
  - Drop log carries field path + value + symbol + request_hash.
  - Golden-file: a representative response args -> stable parsed output.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from thabrew.llm.parser import parse_llm_response

from ._goldens import assert_golden_json

# ────────────────────────────────────────────────────────────────────────────
# Fixtures
# ────────────────────────────────────────────────────────────────────────────


def _good_perp() -> dict[str, Any]:
    return {
        "item_ids": ["i-1"],
        "venue": "hyperliquid",
        "symbol_or_market": "BTC",
        "side": "long",
        "thesis": "ETF inflow + funding flip negative supports continuation.",
        "catalyst": "Fidelity ETF inflow data",
        "confidence": 0.82,
        "time_horizon_hours": 24,
        "suggested_stop_pct": 0.03,
        "suggested_tp_pct": 0.07,
        "risk_flags": [],
    }


def _good_polymarket() -> dict[str, Any]:
    return {
        "item_ids": ["i-2"],
        "venue": "polymarket",
        "symbol_or_market": "fed-cuts-june-2026",
        "side": "yes",
        "thesis": "Market still anchored on no-cut base case; testimony pivot.",
        "catalyst": "Powell dovish testimony + soft CPI",
        "confidence": 0.88,
        "time_horizon_hours": 36 * 24,
        "polymarket_entry_price_max": 0.15,
        "polymarket_target_price": 0.40,
        "risk_flags": ["depends_on_fomc_unchanged_schedule"],
    }


def _good_hedge() -> dict[str, Any]:
    return {
        "item_ids": ["i-1", "i-3"],
        "venue": "hedge",
        "symbol_or_market": "BTC + ETF-NO hedge",
        "thesis": "Win either way on the spot ETF decision Friday.",
        "catalyst": "Spot ETF decision Friday",
        "confidence": 0.80,
        "time_horizon_hours": 72,
        "hedge_legs": [
            {
                "venue": "hyperliquid", "symbol_or_market": "BTC", "side": "long",
                "suggested_stop_pct": 0.02, "suggested_tp_pct": 0.05,
            },
            {
                "venue": "polymarket", "symbol_or_market": "etf-approved-no",
                "side": "yes",
                "polymarket_entry_price_max": 0.30,
                "polymarket_target_price": 0.60,
            },
        ],
    }


# ────────────────────────────────────────────────────────────────────────────
# Happy path
# ────────────────────────────────────────────────────────────────────────────


class TestParserHappy:
    def test_empty_proposals_returns_empty_list(self) -> None:
        assert parse_llm_response({"proposals": []}) == []

    def test_one_perp(self) -> None:
        out = parse_llm_response({"proposals": [_good_perp()]})
        assert len(out) == 1
        assert out[0].venue == "hyperliquid"
        assert out[0].confidence == 0.82

    def test_mixed_batch(self) -> None:
        out = parse_llm_response(
            {"proposals": [_good_perp(), _good_polymarket(), _good_hedge()]}
        )
        assert [p.venue for p in out] == ["hyperliquid", "polymarket", "hedge"]


# ────────────────────────────────────────────────────────────────────────────
# Drop-and-keep-batch behaviour
# ────────────────────────────────────────────────────────────────────────────


class TestParserDropping:
    def test_one_bad_proposal_dropped_others_retained(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        bad = _good_perp().copy()
        bad["confidence"] = 0.30  # below floor
        bad["symbol_or_market"] = "ETH"  # for the log to surface
        with caplog.at_level(logging.ERROR, logger="thabrew.llm.parser"):
            out = parse_llm_response(
                {"proposals": [_good_perp(), bad, _good_polymarket()]},
                request_hash="req-abc",
            )
        assert [p.symbol_or_market for p in out] == ["BTC", "fed-cuts-june-2026"]
        # Log contains the dropped-proposal details.
        records = [r for r in caplog.records if "llm_proposal_dropped" in r.getMessage()]
        assert len(records) == 1
        msg = records[0].getMessage()
        assert "index=1" in msg
        assert "symbol='ETH'" in msg
        assert "field=confidence" in msg
        assert "request_hash=req-abc" in msg

    def test_envelope_not_dict_returns_empty(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level(logging.ERROR, logger="thabrew.llm.parser"):
            out = parse_llm_response("not a dict", request_hash="req-1")
        assert out == []
        assert any(
            "llm_parse_args_not_dict" in r.getMessage()
            and "request_hash=req-1" in r.getMessage()
            for r in caplog.records
        )

    def test_proposals_not_list_returns_empty(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level(logging.ERROR, logger="thabrew.llm.parser"):
            out = parse_llm_response(
                {"proposals": "not a list"}, request_hash="req-2",
            )
        assert out == []
        assert any(
            "llm_parse_proposals_not_list" in r.getMessage()
            for r in caplog.records
        )

    def test_proposals_key_missing_returns_empty(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level(logging.ERROR, logger="thabrew.llm.parser"):
            out = parse_llm_response({}, request_hash="req-3")
        assert out == []

    def test_non_dict_proposal_dropped(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Pydantic ValidationError handles this — model_validate on a
        # non-dict gets a clean rejection log.
        with caplog.at_level(logging.ERROR, logger="thabrew.llm.parser"):
            out = parse_llm_response(
                {"proposals": [_good_perp(), "garbage", 42]},
                request_hash="req-4",
            )
        assert len(out) == 1  # only the perp survives
        # At least one log per dropped item.
        dropped_logs = [
            r for r in caplog.records
            if "llm_proposal_dropped" in r.getMessage()
        ]
        assert len(dropped_logs) == 2


# ────────────────────────────────────────────────────────────────────────────
# Golden: parsed-response shape stays stable
# ────────────────────────────────────────────────────────────────────────────


def test_parsed_proposals_golden() -> None:
    """The Pydantic-dumped shape of a representative batch is pinned via
    golden file. If LLMProposal field ordering, defaults, or coercions
    change, this fails loudly and the operator can regen with
    THABREW_UPDATE_GOLDENS=1."""
    args = {
        "proposals": [_good_perp(), _good_polymarket(), _good_hedge()],
    }
    parsed = parse_llm_response(args, request_hash="golden-fixture")
    dumped = [p.model_dump(mode="json") for p in parsed]
    assert_golden_json("parsed_proposals_basic.json", dumped)


def test_overlong_catalyst_and_thesis_are_clipped_not_dropped() -> None:
    """A verbose-but-valid proposal (catalyst > 200, thesis > 400) must
    survive: the parser clips the free-text to the schema cap instead of
    dropping the whole trade idea. (Recovers the live `field=catalyst`
    drops on real HYPE/NVDA setups.)"""
    item = _good_perp()
    item["catalyst"] = "X" * 350      # over the 200 cap
    item["thesis"] = "Y" * 600        # over the 400 cap
    parsed = parse_llm_response({"proposals": [item]})
    assert len(parsed) == 1, "over-length proposal should be kept, not dropped"
    assert len(parsed[0].catalyst) <= 200
    assert len(parsed[0].thesis) <= 400


def test_too_short_thesis_still_dropped() -> None:
    """Clipping only fixes over-length; a genuinely empty/too-short
    thesis (below min_length) is still a bad proposal and is dropped."""
    item = _good_perp()
    item["thesis"] = "no"   # below min_length=10
    parsed = parse_llm_response({"proposals": [item]})
    assert parsed == []

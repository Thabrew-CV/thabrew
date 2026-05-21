"""Tests for thabrew.strategies.polymarket_arb_scanner (Phase 7.5).

Fakes the Gamma + CLOB read clients so there's zero network. Covers
opportunity detection (edge present vs absent), the deterministic
edge→confidence mapping, and the two-leg builder (equal shares, hedge
flag, USD sizing).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from thabrew.data.polymarket_clob import BookLevel, OrderBook
from thabrew.data.polymarket_gamma import GammaMarket
from thabrew.strategies.polymarket_arb_scanner import (
    PolymarketArbOpportunity,
    PolymarketArbScanner,
    build_arb_legs,
    confidence_for_edge,
)

_NOW = datetime(2026, 5, 21, tzinfo=UTC)


def _market(slug="m1", vol=250_000.0, days=10.0) -> GammaMarket:
    return GammaMarket(
        slug=slug,
        question=f"Question for {slug}?",
        token_ids=[f"{slug}-yes", f"{slug}-no"],
        outcome_prices=[0.45, 0.50],
        volume_24h_usd=vol,
        end_date=_NOW + timedelta(days=days),
        closed=False,
        active=True,
    )


def _book(token_id: str, ask_price: float, ask_size: float = 1000.0) -> OrderBook:
    return OrderBook(
        token_id=token_id,
        bids=[BookLevel(price=ask_price - 0.05, size=ask_size)],
        asks=[BookLevel(price=ask_price, size=ask_size)],
    )


class FakeGamma:
    def __init__(self, markets):
        self._markets = markets

    async def fetch_active_markets(self):
        return list(self._markets)


class FakeClob:
    def __init__(self, books: dict[str, OrderBook]):
        self._books = books

    async def fetch_book(self, token_id: str):
        return self._books.get(token_id)


def _scanner(markets, books, **kw):
    return PolymarketArbScanner(
        gamma=FakeGamma(markets), clob=FakeClob(books),
        time_provider=lambda: _NOW, **kw,
    )


# ── detection ───────────────────────────────────────────────────────────────


class TestScanOnce:
    async def test_detects_negative_spread_arb(self):
        # YES 0.42 + NO 0.42 = 0.84 cost; gross 16pp. After ~2% fees on
        # 0.84 + $0.05 amortised gas + 2% haircut, net edge ~7pp > 1.5%.
        # (A 10pp gross — 0.45/0.45 — nets only ~1.2pp and is correctly
        # rejected; the fixed gas haircut is why live arbs are rare.)
        m = _market()
        books = {"m1-yes": _book("m1-yes", 0.42), "m1-no": _book("m1-no", 0.42)}
        opps = await _scanner([m], books).scan_once()
        assert len(opps) == 1
        opp = opps[0]
        assert opp.market_slug == "m1"
        assert opp.yes_ask == 0.42 and opp.no_ask == 0.42
        assert opp.net_edge > 0.015
        assert 0.70 <= opp.confidence <= 0.85

    async def test_no_edge_when_pair_priced_near_one(self):
        # YES 0.50 + NO 0.49 = 0.99 → no edge after frictions.
        m = _market()
        books = {"m1-yes": _book("m1-yes", 0.50), "m1-no": _book("m1-no", 0.49)}
        opps = await _scanner([m], books).scan_once()
        assert opps == []

    async def test_ineligible_market_skipped(self):
        # Thin market (< $50k 24h vol) is filtered before booking.
        m = _market(vol=10_000.0)
        books = {"m1-yes": _book("m1-yes", 0.45), "m1-no": _book("m1-no", 0.45)}
        opps = await _scanner([m], books).scan_once()
        assert opps == []

    async def test_missing_book_skipped(self):
        m = _market()
        books = {"m1-yes": _book("m1-yes", 0.45)}  # no NO book
        opps = await _scanner([m], books).scan_once()
        assert opps == []

    async def test_on_opportunity_callback_fires(self):
        m = _market()
        books = {"m1-yes": _book("m1-yes", 0.42), "m1-no": _book("m1-no", 0.42)}
        seen = []

        async def cb(opp):
            seen.append(opp.market_slug)
        await _scanner([m], books, on_opportunity=cb).scan_once()
        assert seen == ["m1"]

    async def test_max_markets_cap(self):
        markets = [_market(slug=f"m{i}") for i in range(5)]
        books = {}
        for i in range(5):
            books[f"m{i}-yes"] = _book(f"m{i}-yes", 0.42)
            books[f"m{i}-no"] = _book(f"m{i}-no", 0.42)
        opps = await _scanner(markets, books, max_markets_per_tick=2).scan_once()
        # Only 2 markets evaluated despite 5 having edges → cap honored.
        assert len(opps) == 2


# ── confidence mapping ──────────────────────────────────────────────────────


class TestConfidenceForEdge:
    def test_low_edge_floor(self):
        assert confidence_for_edge(0.015) == 0.70
        assert confidence_for_edge(0.02) == 0.70

    def test_high_edge_cap(self):
        assert confidence_for_edge(0.05) == 0.85
        assert confidence_for_edge(0.20) == 0.85

    def test_midpoint_interpolates(self):
        # 0.035 is halfway between 0.02 and 0.05 → halfway 0.70..0.85 = 0.775
        assert confidence_for_edge(0.035) == pytest.approx(0.775, abs=1e-3)

    def test_monotonic(self):
        vals = [confidence_for_edge(e) for e in (0.02, 0.03, 0.04, 0.05)]
        assert vals == sorted(vals)


# ── leg builder ─────────────────────────────────────────────────────────────


class TestBuildArbLegs:
    def _opp(self) -> PolymarketArbOpportunity:
        return PolymarketArbOpportunity(
            market_slug="m1", question="Q?", yes_token_id="m1-yes",
            no_token_id="m1-no", yes_ask=0.45, no_ask=0.45, net_edge=0.05,
            annualised_edge=1.0, fillable_depth_usd=500.0,
            hours_to_resolution=240.0, confidence=0.85,
        )

    def test_equal_shares_both_legs(self):
        yes, no = build_arb_legs(self._opp(), shares=100, signal_id="s1")
        assert yes.outcome == "yes" and no.outcome == "no"
        # position_size_usd = shares * ask
        assert yes.position_size_usd == pytest.approx(45.0)
        assert no.position_size_usd == pytest.approx(45.0)
        # floor(size/price) recovers the share count in the risk manager.
        assert int(yes.position_size_usd / yes.max_entry_price) == 100

    def test_both_legs_flagged_hedge(self):
        yes, no = build_arb_legs(self._opp(), shares=10, signal_id="s1")
        assert yes.is_hedge_leg is True
        assert no.is_hedge_leg is True

    def test_source_strategy_and_tokens(self):
        yes, no = build_arb_legs(self._opp(), shares=10, signal_id="s1")
        assert yes.source_strategy == "polymarket_arb"
        assert yes.token_id == "m1-yes"
        assert no.token_id == "m1-no"
        assert yes.target_exit_price == 1.0

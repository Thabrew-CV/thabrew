"""Fixture-based tests for the Track A pure logic — zero network.

Covers the correctness-critical, side-effect-free functions only:
Gamma/CLOB parsing, the canonical risk-rule eligibility filter, and the
§2.1+§3 negative-spread edge math. The live HTTP recorder loop is not
unit-tested here (research tooling, lighter bar per CLAUDE.md); its
correctness rests on these pure pieces.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from thabrew.data.polymarket_clob import OrderBook, parse_order_book
from thabrew.data.polymarket_gamma import parse_gamma_market
from thabrew.scripts.record_polymarket_arb import (
    MIN_NET_EDGE,
    market_is_eligible,
    negative_spread_edge,
)

_NOW = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)


# ── Gamma parsing ───────────────────────────────────────────────────────────

def test_parse_gamma_market_handles_stringified_arrays() -> None:
    raw = {
        "slug": "fed-cuts-june-2026",
        "question": "Will the Fed cut in June 2026?",
        "clobTokenIds": '["111", "222"]',
        "outcomePrices": '["0.42", "0.55"]',
        "volume24hr": "75000",
        "endDate": "2026-06-18T00:00:00Z",
        "closed": False,
        "active": True,
    }
    m = parse_gamma_market(raw)
    assert m is not None
    assert m.is_binary()
    assert m.token_ids == ["111", "222"]
    assert m.outcome_prices == [0.42, 0.55]
    assert m.volume_24h_usd == 75000.0
    assert m.end_date == datetime(2026, 6, 18, tzinfo=UTC)


def test_parse_gamma_market_handles_native_lists() -> None:
    m = parse_gamma_market({
        "slug": "s", "question": "q",
        "clobTokenIds": ["1", "2"], "outcomePrices": [0.3, 0.7],
        "volume24hr": 60000, "endDate": "2026-07-01T00:00:00+00:00",
    })
    assert m is not None and m.token_ids == ["1", "2"]
    assert m.outcome_prices == [0.3, 0.7]


def test_parse_gamma_market_rejects_slugless_row() -> None:
    assert parse_gamma_market({"question": "no slug"}) is None


# ── Eligibility (canonical docs/03 Part B gates) ────────────────────────────

def _market(**over):
    base = {
        "slug": "m",
        "question": "q",
        "clobTokenIds": ["1", "2"],
        "outcomePrices": ["0.4", "0.5"],
        "volume24hr": "60000",
        "endDate": (_NOW + timedelta(days=10)).isoformat(),
        "closed": False,
        "active": True,
    }
    base.update(over)
    m = parse_gamma_market(base)
    assert m is not None
    return m


def test_eligible_happy_path() -> None:
    assert market_is_eligible(_market(), now=_NOW) is True


def test_ineligible_thin_volume() -> None:
    assert market_is_eligible(_market(volume24hr="49999"), now=_NOW) is False


def test_ineligible_resolution_too_far() -> None:
    far = (_NOW + timedelta(days=200)).isoformat()
    assert market_is_eligible(_market(endDate=far), now=_NOW) is False


def test_ineligible_resolution_too_soon() -> None:
    soon = (_NOW + timedelta(minutes=30)).isoformat()
    assert market_is_eligible(_market(endDate=soon), now=_NOW) is False


def test_ineligible_closed() -> None:
    assert market_is_eligible(_market(closed=True), now=_NOW) is False


def test_ineligible_non_binary() -> None:
    assert market_is_eligible(_market(clobTokenIds=["only-one"]), now=_NOW) is False


# ── Order-book parsing + edge math ──────────────────────────────────────────

def _book(token: str, asks: list[tuple[float, float]]) -> OrderBook:
    return parse_order_book(
        token, {"bids": [], "asks": [{"price": p, "size": s} for p, s in asks]}
    )


def test_parse_order_book_skips_malformed_levels() -> None:
    b = parse_order_book("t", {"asks": [{"price": 0.5, "size": 10}, {"bad": 1}], "bids": []})
    assert len(b.asks) == 1
    assert b.best_ask() is not None and b.best_ask().price == 0.5


def test_no_edge_when_pair_costs_about_one() -> None:
    yes = _book("y", [(0.52, 1000)])
    no = _book("n", [(0.50, 1000)])  # pair 1.02 → negative gross
    r = negative_spread_edge(yes, no, hours_to_resolution=72)
    assert r.has_edge is False
    assert r.net_edge < 0
    assert r.reason == "net_edge_below_floor"


def test_clear_edge_passes_full_friction_model() -> None:
    # pair 0.88 → gross 0.12; fees 0.88*0.02=0.0176; gas 0.05; haircut
    # 0.02 → net 0.0324 (> 0.015 floor). days=3 → annualised huge.
    yes = _book("y", [(0.44, 5000)])
    no = _book("n", [(0.44, 5000)])
    r = negative_spread_edge(yes, no, hours_to_resolution=72)
    assert r.gross_edge == pytest.approx(0.12, abs=1e-6)
    assert r.net_edge == pytest.approx(0.0324, abs=1e-6)
    assert r.net_edge >= MIN_NET_EDGE
    assert r.annualised_edge > 1.0
    assert r.fillable_depth_usd == pytest.approx(0.44 * 5000, abs=1e-6)
    assert r.has_edge is True
    assert r.reason == "eligible"


def test_edge_killed_by_insufficient_depth() -> None:
    # Same favourable prices but only 10 shares each → ~$4.40 depth,
    # below the $20 §3.2 floor.
    yes = _book("y", [(0.44, 10)])
    no = _book("n", [(0.44, 10)])
    r = negative_spread_edge(yes, no, hours_to_resolution=72)
    assert r.has_edge is False
    assert r.reason == "insufficient_depth"


def test_edge_killed_by_annualisation_when_locked_too_long() -> None:
    # Thin net edge that is fine per-trade but trivial annualised over a
    # very long lock — exercises the §3.5 opportunity-cost floor.
    yes = _book("y", [(0.49, 5000)])
    no = _book("n", [(0.40, 5000)])  # pair 0.89, gross 0.11
    # net = 0.11 - 0.89*0.02 - 0.05 - 0.02 = 0.0222 (clears net floor)
    r = negative_spread_edge(
        yes, no, hours_to_resolution=179 * 24, min_annualised=0.20
    )
    assert r.net_edge >= MIN_NET_EDGE
    assert r.reason == "annualised_below_floor"
    assert r.has_edge is False


def test_no_book_yields_no_edge() -> None:
    empty = parse_order_book("e", {"bids": [], "asks": []})
    r = negative_spread_edge(empty, empty, hours_to_resolution=24)
    assert r.has_edge is False
    assert r.reason == "no_two_sided_book"

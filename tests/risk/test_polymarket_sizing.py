"""Tests for the Polymarket convexity-aware sizing helpers
(`convexity_multiplier`, `polymarket_event_size_usd`) in
`thabrew.risk.manager`.

Spec: docs/POLYMARKET-STRATEGY.md §2C — confidence says *how sure*, entry
price says the *payoff shape*. Cheap convex entries are sized UP, expensive
non-convex entries DOWN; the per-position cap binds on top.
"""

from __future__ import annotations

import pytest

from thabrew.risk.manager import (
    RiskConfig,
    convexity_multiplier,
    polymarket_event_size_usd,
)


class TestConvexityMultiplier:
    def test_cheapest_entry_hits_boost_max(self):
        # price → 0 approaches boost_max (1.5 default).
        cfg = RiskConfig()
        m = convexity_multiplier(0.01, cfg)
        assert m == pytest.approx(cfg.polymarket_convexity_boost_max, abs=0.05)
        assert m > 1.0

    def test_cheap_threshold_is_neutral(self):
        cfg = RiskConfig()
        assert convexity_multiplier(cfg.polymarket_cheap_entry_threshold, cfg) == (
            pytest.approx(1.0)
        )

    def test_mid_band_is_neutral(self):
        # Between cheap (0.20) and expensive (0.50) → 1.0.
        cfg = RiskConfig()
        for px in (0.25, 0.35, 0.49):
            assert convexity_multiplier(px, cfg) == pytest.approx(1.0), px

    def test_expensive_threshold_is_neutral(self):
        cfg = RiskConfig()
        assert convexity_multiplier(
            cfg.polymarket_expensive_entry_threshold, cfg,
        ) == pytest.approx(1.0)

    def test_most_expensive_entry_hits_damp_min(self):
        cfg = RiskConfig()
        m = convexity_multiplier(0.99, cfg)
        assert m == pytest.approx(cfg.polymarket_convexity_damp_min, abs=0.05)
        assert m < 1.0

    def test_monotonic_decreasing_in_price(self):
        cfg = RiskConfig()
        prices = [0.05, 0.10, 0.20, 0.35, 0.50, 0.70, 0.90]
        mults = [convexity_multiplier(p, cfg) for p in prices]
        assert mults == sorted(mults, reverse=True)

    def test_disabled_returns_one(self):
        cfg = RiskConfig(polymarket_convexity_sizing_enabled=False)
        for px in (0.02, 0.30, 0.90):
            assert convexity_multiplier(px, cfg) == 1.0

    @pytest.mark.parametrize("bad", [-0.1, 0.0, 1.0, 1.5])
    def test_out_of_range_price_is_neutral(self, bad):
        # Fail-safe: a bad price never amplifies a stake.
        assert convexity_multiplier(bad, RiskConfig()) == 1.0


class TestPolymarketEventSizeUsd:
    def test_mid_band_matches_plain_tier(self):
        # 0.82 → 0.25 tier; entry 0.40 is mid-band (multiplier 1.0).
        size = polymarket_event_size_usd(0.82, 0.40, 100.0, RiskConfig())
        assert size == pytest.approx(25.0)

    def test_cheap_entry_sizes_up(self):
        # Same confidence/capital, a cheap convex entry stakes MORE than mid.
        cfg = RiskConfig()
        mid = polymarket_event_size_usd(0.82, 0.40, 100.0, cfg)
        cheap = polymarket_event_size_usd(0.82, 0.05, 100.0, cfg)
        assert cheap > mid

    def test_expensive_entry_sizes_down(self):
        cfg = RiskConfig()
        mid = polymarket_event_size_usd(0.82, 0.40, 100.0, cfg)
        pricey = polymarket_event_size_usd(0.82, 0.90, 100.0, cfg)
        assert pricey < mid

    def test_sub_floor_confidence_returns_zero(self):
        assert polymarket_event_size_usd(0.55, 0.10, 100.0, RiskConfig()) == 0.0

    def test_capped_at_per_position_limit(self):
        # Big book + cheap entry would size huge → capped at $100 default.
        size = polymarket_event_size_usd(0.95, 0.05, 1_000_000.0, RiskConfig())
        assert size == pytest.approx(100.0)

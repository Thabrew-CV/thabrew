"""Tests for thabrew.dashboard.cc_queries — control-center helpers."""

from __future__ import annotations

from thabrew.dashboard.cc_queries import (
    build_equity_chart,
    build_safety_rails,
    confidence_ladder,
    plain_reason,
)


class TestEquityChart:
    def test_too_few_points_no_data(self):
        assert build_equity_chart([], start=71.0).has_data is False
        assert build_equity_chart([70.0], start=71.0).has_data is False

    def test_builds_points_and_baseline(self):
        ec = build_equity_chart([71.0, 68.0, 67.0], start=71.0)
        assert ec.has_data is True
        assert "," in ec.line_points and len(ec.line_points.split()) == 3
        assert ec.lo == 67.0 and ec.hi == 71.0
        assert ec.last == 67.0
        assert ec.rising is False        # ended below start
        assert 0 <= ec.baseline_y <= ec.height

    def test_rising_when_above_start(self):
        ec = build_equity_chart([71.0, 75.0, 80.0], start=71.0)
        assert ec.rising is True
        assert ec.hi == 80.0


class TestSafetyRails:
    def test_healthy_book_is_ok(self):
        rails = build_safety_rails(
            equity=67.0, high_water_mark=71.0, day_pnl_pct=-0.02,
            open_positions=2,
        )
        by = {r.label: r for r in rails}
        dd = by["Drawdown"]
        # -5.6% / -60% halt -> ~0.094 fill -> ok
        assert dd.tone == "ok"
        assert 0.0 < dd.fill < 0.2
        assert "halt at -60%" in dd.limit_label
        pos = by["Open trades"]
        assert pos.current_label == "2"
        assert pos.fill == 0.4  # 2/5

    def test_near_drawdown_limit_is_danger(self):
        rails = build_safety_rails(
            equity=30.0, high_water_mark=71.0, day_pnl_pct=-0.05,
            open_positions=1,
        )
        dd = next(r for r in rails if r.label == "Drawdown")
        # -57.7% vs -60% -> fill ~0.96 -> danger
        assert dd.tone == "danger"
        assert dd.fill > 0.9

    def test_always_on_badges_present(self):
        rails = build_safety_rails(
            equity=67.0, high_water_mark=71.0, day_pnl_pct=0.0,
            open_positions=0,
        )
        badges = {r.label for r in rails if r.kind == "badge"}
        assert "Stop-loss on every trade" in badges
        assert "Isolated margin only" in badges
        assert "Liquidity floor" in badges
        # Every rail has a plain-English "protects you" line.
        assert all(r.protects for r in rails)


class TestLadder:
    def test_ladder_matches_tiers(self):
        rows = confidence_ladder()
        assert rows[0].band == "60-70%"
        assert rows[0].pct_label == "5% of equity"
        assert rows[-1].pct_label == "25% of equity"


class TestPlainReason:
    def test_known_code(self):
        assert "same direction" in plain_reason("DIRECTIONAL_EXPOSURE_LIMIT")

    def test_unknown_code_humanized(self):
        assert plain_reason("SOME_NEW_CODE") == "some new code"

    def test_empty(self):
        assert plain_reason(None) == ""

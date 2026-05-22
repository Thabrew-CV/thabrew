"""Tests for thabrew.dashboard.cc_queries — control-center helpers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from thabrew.dashboard.cc_queries import (
    build_safety_rails,
    confidence_ladder,
    plain_reason,
    shape_calibration_board,
    shape_category_calibration,
    shape_equity_series,
    shape_scan_funnel,
)


class TestCategoryCalibration:
    """Per-niche calibration shaper (POLYMARKET-STRATEGY §2I)."""

    def test_empty_is_empty(self):
        assert shape_category_calibration([]) == []

    def test_groups_and_sorts_by_sample(self):
        recs = (
            [{"category": "macro", "won": True, "pnl": 5.0}] * 6
            + [{"category": "sports", "won": False, "pnl": -2.0}] * 3
        )
        rows = shape_category_calibration(recs)
        assert [r.category for r in rows] == ["Macro", "Sports"]  # busiest first
        macro = rows[0]
        assert macro.sample == 6 and macro.wins == 6 and macro.win_pct == 100
        assert macro.ev_usd == 5.0 and macro.total_pnl_usd == 30.0
        assert macro.tone == "good" and macro.enough is True

    def test_small_sample_is_idle(self):
        rows = shape_category_calibration(
            [{"category": "crypto", "won": True, "pnl": 1.0}] * 3
        )
        assert rows[0].enough is False and rows[0].tone == "idle"

    def test_losing_niche_reads_bad(self):
        rows = shape_category_calibration(
            [{"category": "politics", "won": False, "pnl": -3.0}] * 5
        )
        assert rows[0].tone == "bad" and rows[0].total_pnl_usd == -15.0


class TestEquitySeries:
    """The fixture-testable core of the interactive equity chart."""

    def _rows(self, vals):
        base = datetime(2026, 5, 20, tzinfo=UTC)
        return [(base + timedelta(hours=i), v) for i, v in enumerate(vals)]

    def test_too_few_points_no_data(self):
        assert shape_equity_series([], start=71.0).has_data is False
        assert shape_equity_series(
            self._rows([70.0]), start=71.0
        ).has_data is False

    def test_builds_points_and_bounds(self):
        s = shape_equity_series(self._rows([71.0, 68.0, 67.0]), start=71.0)
        assert s.has_data is True
        assert len(s.points) == 3
        ts = [p["time"] for p in s.points]
        assert ts == sorted(ts) and len(set(ts)) == 3   # strictly ascending+unique
        assert s.lo == 67.0 and s.hi == 71.0
        assert s.first == 71.0 and s.last == 67.0
        assert s.start == 71.0

    def test_to_dict_is_json_shaped(self):
        d = shape_equity_series(self._rows([71.0, 72.0]), start=71.0).to_dict()
        assert set(d) >= {
            "has_data", "range", "start", "points", "markers",
            "lo", "hi", "first", "last",
        }

    def test_entry_and_exit_markers(self):
        base = datetime(2026, 5, 20, tzinfo=UTC)
        s = shape_equity_series(
            self._rows([71.0, 70.0, 69.0]), start=71.0,
            entries=[(base + timedelta(minutes=5), "long", "SOL")],
            exits=[(base + timedelta(hours=2), "long", "SOL", -1.5)],
        )
        shapes = {m["shape"] for m in s.markers}
        assert "arrowUp" in shapes          # a long bet opened
        assert "circle" in shapes           # a bet closed
        exit_m = next(m for m in s.markers if m["shape"] == "circle")
        assert exit_m["color"].lower() == "#ff5d6c"   # a loss is red
        assert "-$1.50" in exit_m["text"]
        # markers snap onto plotted points and stay ascending (chart needs it)
        times = [p["time"] for p in s.points]
        assert all(m["time"] in times for m in s.markers)
        assert [m["time"] for m in s.markers] == sorted(
            m["time"] for m in s.markers
        )

    def test_short_entry_is_down_arrow(self):
        base = datetime(2026, 5, 20, tzinfo=UTC)
        s = shape_equity_series(
            self._rows([71.0, 70.0]), start=71.0,
            entries=[(base, "short", "BTC")],
        )
        assert any(m["shape"] == "arrowDown" for m in s.markers)

    def test_downsample_keeps_latest(self):
        rows = self._rows([70.0 + i * 0.01 for i in range(50)])
        s = shape_equity_series(rows, start=71.0, max_points=10)
        assert len(s.points) <= 12
        assert s.last == round(rows[-1][1], 2)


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
        assert rows[0].pct_label == "8% of equity"
        assert rows[-1].pct_label == "30% of equity"


class TestPlainReason:
    def test_known_code(self):
        assert "same direction" in plain_reason("DIRECTIONAL_EXPOSURE_LIMIT")

    def test_unknown_code_humanized(self):
        assert plain_reason("SOME_NEW_CODE") == "some new code"

    def test_empty(self):
        assert plain_reason(None) == ""

    def test_code_with_detail_is_parsed(self):
        # the risk manager emits "CODE: detail" — translate code, keep detail
        out = plain_reason("NO_AVERAGING: existing short on BTC")
        assert "double down" in out
        assert "existing short on BTC" in out

    def test_liquidity_code_with_detail(self):
        out = plain_reason("INSUFFICIENT_LIQUIDITY: 24h_vol_usd=0 < 10000000")
        assert "too thin" in out


class TestCalibrationBoard:
    """The 'is the AI's confidence honest?' scoreboard core."""

    def test_empty_is_not_ready_with_four_idle_tiers(self):
        b = shape_calibration_board([], min_for_signal=15)
        assert b.total_closed == 0
        assert b.ready is False
        assert b.trades_to_signal == 15
        assert len(b.rows) == 4
        assert all(r.sample == 0 and r.tone == "idle" for r in b.rows)
        assert "No bets have closed yet" in b.headline

    def test_aggregates_win_rate_and_ev_per_tier(self):
        recs = [
            {"tier": "tier_5", "won": True, "pnl": 4.0},
            {"tier": "tier_5", "won": False, "pnl": -2.0},
            {"tier": "tier_5", "won": True, "pnl": 3.0},
        ]
        b = shape_calibration_board(recs, min_for_signal=15)
        assert b.total_closed == 3
        t5 = next(r for r in b.rows if r.tier == "tier_5")
        assert t5.sample == 3 and t5.wins == 2
        assert t5.realized_pct == round(2 / 3 * 100)        # 67%
        assert t5.ev_usd == round((4 - 2 + 3) / 3, 2)       # +1.67
        assert t5.tone == "idle"                            # < 5 trades = building

    def test_overconfident_tier_flagged_bad(self):
        # tier_5 expects ~62%; 1 win in 6 (17%) -> overconfident
        recs = [
            {"tier": "tier_5", "won": (i == 0),
             "pnl": (5.0 if i == 0 else -2.0)}
            for i in range(6)
        ]
        t5 = next(r for r in shape_calibration_board(recs).rows
                  if r.tier == "tier_5")
        assert t5.sample == 6 and t5.tone == "bad"
        assert "overconfident" in t5.verdict.lower()

    def test_beating_forecast_flagged_good(self):
        recs = [{"tier": "tier_5", "won": True, "pnl": 3.0} for _ in range(6)]
        t5 = next(r for r in shape_calibration_board(recs).rows
                  if r.tier == "tier_5")
        assert t5.tone == "good"
        assert "size up" in t5.verdict.lower()

    def test_ready_headline_once_enough_samples(self):
        recs = [{"tier": "tier_5", "won": True, "pnl": 2.0} for _ in range(15)]
        b = shape_calibration_board(recs, min_for_signal=15)
        assert b.ready is True
        assert b.overall_win_pct == 100
        assert b.total_pnl_usd == 30.0
        assert "average per bet" in b.headline


class TestScanFunnel:
    """leads -> proposals -> trades + cost efficiency."""

    def test_empty(self):
        f = shape_scan_funnel(
            leads=0, reached_ai=0, proposals=0, executed=0,
            analysis_cost_usd=0.0, total_cost_usd=0.0,
        )
        assert f.leads == 0
        assert f.cost_per_proposal == 0.0 and f.cost_per_trade == 0.0
        assert "No scans" in f.headline
        assert len(f.steps) == 4

    def test_ratios_and_waste(self):
        f = shape_scan_funnel(
            leads=450, reached_ai=120, proposals=9, executed=3,
            analysis_cost_usd=8.0, total_cost_usd=10.0,
        )
        assert f.cost_per_proposal == round(10.0 / 9, 2)
        assert f.cost_per_trade == round(10.0 / 3, 2)
        assert round(f.lead_to_proposal_pct, 4) == round(9 / 450, 4)
        assert round(f.filtered_out_pct, 4) == round((450 - 120) / 450, 4)
        # wasted = per-analysis cost * leads that produced no proposal
        assert f.wasted_usd == round((8.0 / 120) * (120 - 9), 2)
        assert f.steps[0].count == 450 and f.steps[-1].count == 3

    def test_filter_off_drops_nothing(self):
        # the bug state: reached_ai == leads -> 0% filtered
        f = shape_scan_funnel(
            leads=450, reached_ai=450, proposals=9, executed=3,
            analysis_cost_usd=8.0, total_cost_usd=10.0,
        )
        assert f.filtered_out_pct == 0.0

"""Tests for thabrew.risk.manager.evaluate_polymarket_order (Phase 7.5).

Covers the docs/03-risk-rules.md Part B pre-trade chain in the documented
order: global state → confidence → portfolio (count, exposure, duplicate,
self-hedge) → market (volume, resolution window, book liquidity) →
position-level (price range, size cap, min shares) → share computation.

A "clean" Polymarket proposal under default RiskConfig:
    position_size_usd = $50, max_entry_price = $0.40
    shares = floor(50 / 0.40) = 125  (>= 5 min)
    usdc_cost = 125 * 0.40 = $50.00
"""

from __future__ import annotations

import pytest

from thabrew.risk.manager import (
    RISK_HARD_CAPS,
    RiskConfig,
    evaluate_polymarket_order,
)
from thabrew.storage.schemas import (
    ApprovedPolymarketOrder,
    OpenPolymarketPositionView,
    PolymarketAccountState,
    ProposedPolymarketOrder,
    RejectedPolymarketOrder,
)

_DAY = 86400.0
_HOUR = 3600.0


def _proposed(**over) -> ProposedPolymarketOrder:
    base = dict(
        signal_id="sig-1",
        market_slug="fed-cuts-june-2026",
        outcome="yes",
        max_entry_price=0.40,
        target_exit_price=0.70,
        position_size_usd=50.0,
        source_strategy="event",
        confidence=0.82,
    )
    base.update(over)
    return ProposedPolymarketOrder(**base)


def _account(**over) -> PolymarketAccountState:
    base = dict(
        equity=1000.0,
        high_water_mark=1000.0,
        daily_starting_equity=1000.0,
        bot_status="running",
        active_capital_usd=1000.0,
        open_polymarket_positions=[],
        market_24h_volume_usd=250_000.0,
        market_last_hour_volume_usd=20_000.0,
        book_depth_usd_at_max_price=5_000.0,
        seconds_to_resolution=10 * _DAY,
    )
    base.update(over)
    return PolymarketAccountState(**base)


# ── Happy path ──────────────────────────────────────────────────────────────


class TestPolymarketHappy:
    def test_clean_proposal_approves_with_correct_shares(self):
        out = evaluate_polymarket_order(_proposed(), _account())
        assert isinstance(out, ApprovedPolymarketOrder)
        assert out.shares == 125  # floor(50 / 0.40)
        assert out.usdc_cost_estimate == pytest.approx(50.0)
        assert out.max_entry_price == 0.40
        assert out.target_exit_price == 0.70

    def test_shares_floor_not_round(self):
        # 50 / 0.30 = 166.67 -> floor 166
        out = evaluate_polymarket_order(
            _proposed(max_entry_price=0.30), _account(),
        )
        assert isinstance(out, ApprovedPolymarketOrder)
        assert out.shares == 166

    def test_no_outcome_also_approves(self):
        out = evaluate_polymarket_order(_proposed(outcome="no"), _account())
        assert isinstance(out, ApprovedPolymarketOrder)


# ── Global state ────────────────────────────────────────────────────────────


class TestPolymarketGlobalState:
    @pytest.mark.parametrize("status", [
        "halted_drawdown", "halted_daily_loss", "halted_manual",
    ])
    def test_halted_bot_rejects(self, status):
        out = evaluate_polymarket_order(_proposed(), _account(bot_status=status))
        assert isinstance(out, RejectedPolymarketOrder)
        assert out.reason == "BOT_HALTED"

    def test_drawdown_breach_rejects(self):
        # equity 390 vs HWM 1000 = -61% <= -60% default halt.
        out = evaluate_polymarket_order(
            _proposed(), _account(equity=390.0, high_water_mark=1000.0,
                                   daily_starting_equity=390.0),
        )
        assert isinstance(out, RejectedPolymarketOrder)
        assert out.reason == "DRAWDOWN_LIMIT_REACHED"

    def test_daily_loss_breach_rejects(self):
        # equity 740 vs day-start 1000 = -26% <= -25% default.
        out = evaluate_polymarket_order(
            _proposed(), _account(equity=740.0, high_water_mark=1000.0,
                                   daily_starting_equity=1000.0),
        )
        assert isinstance(out, RejectedPolymarketOrder)
        assert out.reason == "DAILY_LOSS_LIMIT_REACHED"

    def test_low_confidence_rejects(self):
        out = evaluate_polymarket_order(_proposed(confidence=0.55), _account())
        assert isinstance(out, RejectedPolymarketOrder)
        assert out.reason == "LOW_CONFIDENCE"


# ── Portfolio ───────────────────────────────────────────────────────────────


class TestPolymarketPortfolio:
    def test_max_positions_rejects(self):
        positions = [
            OpenPolymarketPositionView(
                market_slug=f"m-{i}", outcome="yes", usdc_in=10.0,
            )
            for i in range(7)  # default cap is 7
        ]
        out = evaluate_polymarket_order(
            _proposed(), _account(open_polymarket_positions=positions),
        )
        assert isinstance(out, RejectedPolymarketOrder)
        assert out.reason == "POLYMARKET_MAX_POSITIONS"

    def test_total_exposure_limit_rejects(self):
        # active capital 1000, cap 40% = $400. Existing $380 + new $50 = $430.
        positions = [
            OpenPolymarketPositionView(
                market_slug="other", outcome="yes", usdc_in=380.0,
            )
        ]
        out = evaluate_polymarket_order(
            _proposed(position_size_usd=50.0),
            _account(open_polymarket_positions=positions),
        )
        assert isinstance(out, RejectedPolymarketOrder)
        assert out.reason == "POLYMARKET_EXPOSURE_LIMIT"

    def test_duplicate_same_market_same_outcome_rejects(self):
        positions = [
            OpenPolymarketPositionView(
                market_slug="fed-cuts-june-2026", outcome="yes", usdc_in=10.0,
            )
        ]
        out = evaluate_polymarket_order(
            _proposed(outcome="yes"),
            _account(open_polymarket_positions=positions),
        )
        assert isinstance(out, RejectedPolymarketOrder)
        assert out.reason == "POLYMARKET_DUPLICATE"

    def test_self_hedge_opposite_outcome_rejects_unless_flagged(self):
        positions = [
            OpenPolymarketPositionView(
                market_slug="fed-cuts-june-2026", outcome="no", usdc_in=10.0,
            )
        ]
        out = evaluate_polymarket_order(
            _proposed(outcome="yes"),
            _account(open_polymarket_positions=positions),
        )
        assert isinstance(out, RejectedPolymarketOrder)
        assert out.reason == "POLYMARKET_SELF_HEDGE"

    def test_self_hedge_allowed_when_flagged(self):
        positions = [
            OpenPolymarketPositionView(
                market_slug="fed-cuts-june-2026", outcome="no", usdc_in=10.0,
            )
        ]
        out = evaluate_polymarket_order(
            _proposed(outcome="yes", is_hedge_leg=True),
            _account(open_polymarket_positions=positions),
        )
        assert isinstance(out, ApprovedPolymarketOrder)


# ── Market-level ────────────────────────────────────────────────────────────


class TestPolymarketMarketLevel:
    def test_thin_market_rejects(self):
        out = evaluate_polymarket_order(
            _proposed(), _account(market_24h_volume_usd=49_999.0),
        )
        assert isinstance(out, RejectedPolymarketOrder)
        assert out.reason == "POLYMARKET_THIN_MARKET"

    def test_resolution_too_soon_rejects(self):
        out = evaluate_polymarket_order(
            _proposed(), _account(seconds_to_resolution=30 * 60),  # 30 min
        )
        assert isinstance(out, RejectedPolymarketOrder)
        assert out.reason == "POLYMARKET_RESOLUTION_OUT_OF_RANGE"

    def test_resolution_too_far_rejects(self):
        out = evaluate_polymarket_order(
            _proposed(), _account(seconds_to_resolution=181 * _DAY),
        )
        assert isinstance(out, RejectedPolymarketOrder)
        assert out.reason == "POLYMARKET_RESOLUTION_OUT_OF_RANGE"

    def test_resolution_window_boundaries_ok(self):
        for secs in (1 * _HOUR, 180 * _DAY):
            out = evaluate_polymarket_order(
                _proposed(), _account(seconds_to_resolution=secs),
            )
            assert isinstance(out, ApprovedPolymarketOrder), secs

    def test_insufficient_book_depth_rejects(self):
        out = evaluate_polymarket_order(
            _proposed(position_size_usd=50.0),
            _account(book_depth_usd_at_max_price=49.0),
        )
        assert isinstance(out, RejectedPolymarketOrder)
        assert out.reason == "POLYMARKET_INSUFFICIENT_LIQUIDITY"

    def test_size_exceeds_last_hour_volume_fraction_rejects(self):
        # last-hour vol $500, 5% = $25; our $50 > $25.
        out = evaluate_polymarket_order(
            _proposed(position_size_usd=50.0),
            _account(market_last_hour_volume_usd=500.0,
                     book_depth_usd_at_max_price=5000.0),
        )
        assert isinstance(out, RejectedPolymarketOrder)
        assert out.reason == "POLYMARKET_INSUFFICIENT_LIQUIDITY"

    def test_last_hour_volume_unknown_skips_fraction_check(self):
        out = evaluate_polymarket_order(
            _proposed(), _account(market_last_hour_volume_usd=0.0),
        )
        assert isinstance(out, ApprovedPolymarketOrder)


# ── Position-level ──────────────────────────────────────────────────────────


class TestPolymarketPositionLevel:
    def test_entry_price_too_low_rejects(self):
        out = evaluate_polymarket_order(
            _proposed(max_entry_price=0.04), _account(),
        )
        assert isinstance(out, RejectedPolymarketOrder)
        assert out.reason == "POLYMARKET_PRICE_OUT_OF_RANGE"

    def test_entry_price_too_high_rejects(self):
        out = evaluate_polymarket_order(
            _proposed(max_entry_price=0.96), _account(),
        )
        assert isinstance(out, RejectedPolymarketOrder)
        assert out.reason == "POLYMARKET_PRICE_OUT_OF_RANGE"

    def test_entry_price_boundaries_ok(self):
        for px in (0.05, 0.95):
            out = evaluate_polymarket_order(
                _proposed(max_entry_price=px, position_size_usd=50.0),
                _account(),
            )
            assert isinstance(out, ApprovedPolymarketOrder), px

    def test_position_too_large_rejects(self):
        # default per-position cap $100. Bump book depth so liquidity passes.
        out = evaluate_polymarket_order(
            _proposed(position_size_usd=101.0),
            _account(book_depth_usd_at_max_price=5000.0,
                     market_last_hour_volume_usd=0.0),
        )
        assert isinstance(out, RejectedPolymarketOrder)
        assert out.reason == "POLYMARKET_POSITION_TOO_LARGE"

    def test_below_min_shares_rejects(self):
        # $1 at $0.95/share -> floor(1/0.95)=1 share < 5.
        out = evaluate_polymarket_order(
            _proposed(position_size_usd=1.0, max_entry_price=0.95),
            _account(book_depth_usd_at_max_price=5000.0,
                     market_last_hour_volume_usd=0.0),
        )
        assert isinstance(out, RejectedPolymarketOrder)
        assert out.reason == "POLYMARKET_BELOW_MIN_SHARES"


# ── Config hard caps ────────────────────────────────────────────────────────


class TestPolymarketHardCaps:
    def test_per_position_cap_cannot_exceed_hard_cap(self):
        with pytest.raises(ValueError, match="polymarket_max_per_position_usd"):
            RiskConfig(polymarket_max_per_position_usd=201.0)

    def test_total_exposure_cap_cannot_exceed_hard_cap(self):
        with pytest.raises(ValueError, match="polymarket_max_total_exposure_pct"):
            RiskConfig(polymarket_max_total_exposure_pct=0.51)

    def test_max_positions_cannot_exceed_hard_cap(self):
        with pytest.raises(ValueError, match="polymarket_max_positions"):
            RiskConfig(polymarket_max_positions=11)

    def test_defaults_match_docs_part_b(self):
        cfg = RiskConfig()
        assert cfg.polymarket_max_per_position_usd == 100.0
        assert cfg.polymarket_max_total_exposure_pct == 0.40
        assert cfg.polymarket_max_positions == 7
        assert cfg.polymarket_min_market_volume_usd == 50_000.0
        assert cfg.polymarket_min_entry_price == 0.05
        assert cfg.polymarket_max_entry_price == 0.95
        # Hard caps are strictly looser than defaults.
        assert RISK_HARD_CAPS["polymarket_max_per_position_usd"] == 200.0
        assert RISK_HARD_CAPS["polymarket_max_total_exposure_pct"] == 0.50
        assert RISK_HARD_CAPS["polymarket_max_positions"] == 10


# ── Check ordering (first failing rule wins) ────────────────────────────────


class TestPolymarketCheckOrder:
    def test_global_state_beats_everything(self):
        # A proposal that violates many rules at once still surfaces the
        # earliest check (bot halted).
        out = evaluate_polymarket_order(
            _proposed(max_entry_price=0.99, position_size_usd=999.0),
            _account(bot_status="halted_manual", market_24h_volume_usd=1.0),
        )
        assert isinstance(out, RejectedPolymarketOrder)
        assert out.reason == "BOT_HALTED"

    def test_thin_market_beats_position_level(self):
        out = evaluate_polymarket_order(
            _proposed(max_entry_price=0.99),  # would fail price range
            _account(market_24h_volume_usd=1.0),
        )
        assert isinstance(out, RejectedPolymarketOrder)
        assert out.reason == "POLYMARKET_THIN_MARKET"

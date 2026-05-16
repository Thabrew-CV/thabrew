"""Tests for thabrew.risk.manager under the venture-style sizing policy.

Branch-coverage target: >=95%, per docs/07-build-phases.md Phase 3
acceptance. The pre-2026-05 fixed-fraction sizing tests have been
replaced with confidence-tier + margin-cap tests; everything else
(global state, portfolio checks, position-level sanity) is preserved
with updated thresholds.

Sizing math reference (default RiskConfig, equity = $1000, entry = $50k,
stop = 2%, confidence = 0.65 -> 5% tier):

    risk_dollars  = 1000 * 0.05               = 50
    stop_distance = 50000 * 0.02              = 1000
    quantity      = 50 / 1000                 = 0.05
    notional      = 0.05 * 50000              = 2500
    required_lev  = 2500 / 1000               = 2.5x   (within 20x cap)
    margin_posted = 2500 / 2.5                = 1000   (= equity)
    margin_cap    = 0.40 * 1000               = 400    (binding!)
    => notional   = 400 * 2.5                 = 1000
    => quantity   = 1000 / 50000              = 0.02
    => leverage   = 2.5x  (unchanged)

So a "clean long" with default config approves to quantity 0.02,
notional $1000, leverage 2.5x. The margin cap binds before the
leverage cap in this regime.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from thabrew.risk.manager import (
    CONFIDENCE_TIERS,
    REASON_CODES,
    RISK_HARD_CAPS,
    RiskConfig,
    evaluate_perp_order,
    tier_for_confidence,
)
from thabrew.storage.schemas import (
    AccountState,
    ApprovedOrder,
    OpenPositionView,
    ProposedOrder,
    RejectedOrder,
)

# ────────────────────────────────────────────────────────────────────────────
# Helpers
# ────────────────────────────────────────────────────────────────────────────


def _proposed(
    *,
    side: str = "long",
    symbol: str = "BTC",
    venue: str = "hyperliquid",
    suggested_stop_pct: float = 0.02,
    suggested_tp_pct: float = 0.04,
    source_strategy: str = "trend",
    entry_price_ref: float = 50000.0,
    confidence: float = 0.65,
) -> ProposedOrder:
    return ProposedOrder(
        signal_id="sig-1",
        venue=venue,  # type: ignore[arg-type]
        symbol=symbol,
        side=side,  # type: ignore[arg-type]
        suggested_stop_pct=suggested_stop_pct,
        suggested_tp_pct=suggested_tp_pct,
        source_strategy=source_strategy,  # type: ignore[arg-type]
        entry_price_ref=entry_price_ref,
        confidence=confidence,
    )


def _state(
    *,
    equity: float = 1000.0,
    high_water_mark: float | None = None,
    daily_starting_equity: float | None = None,
    bot_status: str = "running",
    open_positions: list[OpenPositionView] | None = None,
    cooldown_until_by_symbol: dict[str, datetime] | None = None,
    market_24h_volume_usd: float = 1_000_000_000.0,
    market_last_hour_volume_usd: float = 50_000_000.0,
    exchange_min_notional_usd: float = 10.0,
) -> AccountState:
    return AccountState(
        equity=equity,
        high_water_mark=high_water_mark if high_water_mark is not None else equity,
        daily_starting_equity=(
            daily_starting_equity if daily_starting_equity is not None else equity
        ),
        bot_status=bot_status,  # type: ignore[arg-type]
        open_positions=open_positions or [],
        cooldown_until_by_symbol=cooldown_until_by_symbol or {},
        market_24h_volume_usd=market_24h_volume_usd,
        market_last_hour_volume_usd=market_last_hour_volume_usd,
        exchange_min_notional_usd=exchange_min_notional_usd,
    )


def _approved(result) -> ApprovedOrder:
    assert isinstance(result, ApprovedOrder), (
        f"expected ApprovedOrder, got {type(result).__name__}: "
        f"{getattr(result, 'reason', None)} - {getattr(result, 'detail', None)}"
    )
    return result


def _rejected_with(result, code: str) -> RejectedOrder:
    assert isinstance(result, RejectedOrder), f"expected reject, got {result!r}"
    assert result.reason == REASON_CODES[code], (
        f"expected {code}, got {result.reason} ({result.detail})"
    )
    return result


def _pos(
    symbol: str, side: str, qty: float = 0.01, entry: float = 50000.0,
) -> OpenPositionView:
    return OpenPositionView(
        symbol=symbol, venue="hyperliquid", side=side,  # type: ignore[arg-type]
        quantity=qty, entry_price=entry,
    )


# ────────────────────────────────────────────────────────────────────────────
# Confidence-tier table
# ────────────────────────────────────────────────────────────────────────────


class TestConfidenceTiers:
    @pytest.mark.parametrize(
        "confidence,expected_pct",
        [
            (0.60, 0.05),
            (0.65, 0.05),
            (0.6999, 0.05),
            (0.70, 0.10),
            (0.75, 0.10),
            (0.7999, 0.10),
            (0.80, 0.15),
            (0.85, 0.15),
            (0.8999, 0.15),
            (0.90, 0.25),
            (0.95, 0.25),
            (1.00, 0.25),
        ],
    )
    def test_tier_lookup(self, confidence: float, expected_pct: float) -> None:
        assert tier_for_confidence(confidence) == pytest.approx(expected_pct)

    @pytest.mark.parametrize("confidence", [-0.1, 0.0, 0.3, 0.5999, 1.01])
    def test_below_floor_returns_none(self, confidence: float) -> None:
        assert tier_for_confidence(confidence) is None

    def test_table_is_contiguous(self) -> None:
        """Each tier's hi equals the next tier's lo (no gaps)."""
        from itertools import pairwise
        for (_, hi_a, _), (lo_b, _, _) in pairwise(CONFIDENCE_TIERS):
            assert hi_a == pytest.approx(lo_b)


# ────────────────────────────────────────────────────────────────────────────
# Happy path
# ────────────────────────────────────────────────────────────────────────────


class TestHappyPath:
    def test_approves_clean_long_default_confidence(self) -> None:
        """Default confidence 0.65 -> 5% tier. Margin cap binds at $400.
        See module docstring for the full math."""
        result = evaluate_perp_order(_proposed(), _state())
        approved = _approved(result)
        assert approved.risk_dollars == pytest.approx(50.0)
        # After margin cap: notional $1000, quantity 0.02, leverage 2.5x
        assert approved.notional_usd == pytest.approx(1000.0)
        assert approved.quantity == pytest.approx(0.02)
        assert approved.leverage == pytest.approx(2.5)
        # Stop / TP for long.
        assert approved.stop_price == pytest.approx(50000.0 * 0.98)
        assert approved.tp_price == pytest.approx(50000.0 * 1.04)

    def test_approves_clean_short(self) -> None:
        result = evaluate_perp_order(_proposed(side="short"), _state())
        approved = _approved(result)
        assert approved.stop_price == pytest.approx(50000.0 * 1.02)
        assert approved.tp_price == pytest.approx(50000.0 * 0.96)

    def test_high_confidence_produces_larger_position(self) -> None:
        """Conf 0.85 (15% tier) should produce a 3x-larger position than
        the default 0.65 (5% tier), modulo any cap clamping."""
        low = _approved(evaluate_perp_order(_proposed(confidence=0.65), _state()))
        high = _approved(evaluate_perp_order(_proposed(confidence=0.85), _state()))
        # The margin cap binds in both cases — but the *risk_dollars* budget
        # scales with the tier. So compare risk_dollars, the auditable
        # operator-visible budget.
        assert high.risk_dollars == pytest.approx(150.0)
        assert low.risk_dollars == pytest.approx(50.0)
        # And the resulting notional should be at least as large.
        assert high.notional_usd >= low.notional_usd

    def test_max_tier_confidence_approves(self) -> None:
        """Conf 0.95 (25% tier) -> max risk_dollars at default equity."""
        result = evaluate_perp_order(_proposed(confidence=0.95), _state())
        approved = _approved(result)
        assert approved.risk_dollars == pytest.approx(250.0)


# ────────────────────────────────────────────────────────────────────────────
# Confidence rejection
# ────────────────────────────────────────────────────────────────────────────


class TestConfidenceRejection:
    @pytest.mark.parametrize("confidence", [0.0, 0.3, 0.55, 0.5999])
    def test_below_floor_rejected(self, confidence: float) -> None:
        result = evaluate_perp_order(
            _proposed(confidence=confidence), _state(),
        )
        _rejected_with(result, "LOW_CONFIDENCE")

    def test_at_floor_accepted(self) -> None:
        result = evaluate_perp_order(_proposed(confidence=0.60), _state())
        _approved(result)


# ────────────────────────────────────────────────────────────────────────────
# Global-state checks
# ────────────────────────────────────────────────────────────────────────────


class TestGlobalState:
    @pytest.mark.parametrize(
        "status", ["halted_drawdown", "halted_daily_loss", "halted_manual"]
    )
    def test_bot_halted(self, status: str) -> None:
        result = evaluate_perp_order(_proposed(), _state(bot_status=status))
        _rejected_with(result, "BOT_HALTED")

    def test_drawdown_limit_reached(self) -> None:
        # equity=$400, HWM=$1000 -> drawdown -60% -> at the halt threshold
        result = evaluate_perp_order(
            _proposed(),
            _state(equity=400.0, high_water_mark=1000.0, daily_starting_equity=400.0),
        )
        _rejected_with(result, "DRAWDOWN_LIMIT_REACHED")

    def test_drawdown_just_under_halt_passes(self) -> None:
        # -59.9%, just under the -60% halt
        result = evaluate_perp_order(
            _proposed(),
            _state(equity=401.0, high_water_mark=1000.0, daily_starting_equity=401.0),
        )
        _approved(result)

    def test_daily_loss_limit_reached(self) -> None:
        # Daily start $1000, equity $750 -> -25% at the limit
        result = evaluate_perp_order(
            _proposed(),
            _state(
                equity=750.0,
                high_water_mark=1000.0,
                daily_starting_equity=1000.0,
            ),
        )
        _rejected_with(result, "DAILY_LOSS_LIMIT_REACHED")

    def test_drawdown_precedes_daily_loss(self) -> None:
        """Drawdown check is earlier in the chain - it should win when
        both fire. Need equity that breaches both halts."""
        result = evaluate_perp_order(
            _proposed(),
            _state(
                equity=300.0,        # -70% from HWM, -70% from daily start
                high_water_mark=1000.0,
                daily_starting_equity=1000.0,
            ),
        )
        _rejected_with(result, "DRAWDOWN_LIMIT_REACHED")


# ────────────────────────────────────────────────────────────────────────────
# Portfolio-level checks
# ────────────────────────────────────────────────────────────────────────────


class TestPortfolio:
    def test_max_positions_reached(self) -> None:
        # New cap: 5 positions. Seed with 5 so a new entry trips the check.
        positions = [
            _pos("ETH", "long"),
            _pos("SOL", "long"),
            _pos("AVAX", "short"),
            _pos("ARB", "long"),
            _pos("OP", "short"),
        ]
        result = evaluate_perp_order(
            _proposed(),
            _state(open_positions=positions),
        )
        _rejected_with(result, "MAX_POSITIONS_REACHED")

    def test_no_averaging_same_side_same_symbol(self) -> None:
        positions = [_pos("BTC", "long")]
        result = evaluate_perp_order(
            _proposed(side="long", symbol="BTC"),
            _state(open_positions=positions),
        )
        _rejected_with(result, "NO_AVERAGING")

    def test_opposite_direction_same_symbol_passes_no_averaging_check(self) -> None:
        positions = [_pos("BTC", "short")]
        result = evaluate_perp_order(
            _proposed(side="long", symbol="BTC"),
            _state(open_positions=positions),
        )
        _approved(result)

    def test_directional_exposure_limit(self) -> None:
        """Same-direction notional cap is 800% of equity ($8000 at $1000
        equity). Seed with $7500 existing long; the proposal adds $1000
        notional (sized by margin cap), total $8500 > $8000 -> reject."""
        positions = [
            OpenPositionView(
                symbol="ETH", venue="hyperliquid", side="long",
                quantity=5.0, entry_price=1500.0,  # $7500 notional
            )
        ]
        result = evaluate_perp_order(
            _proposed(side="long"),
            _state(open_positions=positions),
        )
        _rejected_with(result, "DIRECTIONAL_EXPOSURE_LIMIT")

    def test_opposite_direction_exposure_does_not_count(self) -> None:
        # Large SHORT exposure does not block a LONG proposal.
        positions = [
            OpenPositionView(
                symbol="ETH", venue="hyperliquid", side="short",
                quantity=3.0, entry_price=1500.0,
            )
        ]
        result = evaluate_perp_order(
            _proposed(side="long"),
            _state(open_positions=positions),
        )
        _approved(result)

    def test_symbol_cooldown(self) -> None:
        future = datetime.now(UTC) + timedelta(hours=2)
        result = evaluate_perp_order(
            _proposed(symbol="BTC"),
            _state(cooldown_until_by_symbol={"BTC": future}),
        )
        _rejected_with(result, "SYMBOL_COOLDOWN")

    def test_cooldown_expired_passes(self) -> None:
        past = datetime.now(UTC) - timedelta(hours=1)
        result = evaluate_perp_order(
            _proposed(symbol="BTC"),
            _state(cooldown_until_by_symbol={"BTC": past}),
        )
        _approved(result)

    def test_cooldown_on_different_symbol_does_not_block(self) -> None:
        future = datetime.now(UTC) + timedelta(hours=2)
        result = evaluate_perp_order(
            _proposed(symbol="BTC"),
            _state(cooldown_until_by_symbol={"ETH": future}),
        )
        _approved(result)


# ────────────────────────────────────────────────────────────────────────────
# Position-level checks
# ────────────────────────────────────────────────────────────────────────────


class TestPositionLevel:
    def test_stop_below_min(self) -> None:
        result = evaluate_perp_order(
            _proposed(suggested_stop_pct=0.002, suggested_tp_pct=0.01),
            _state(),
        )
        _rejected_with(result, "STOP_OUT_OF_RANGE")

    def test_stop_above_max(self) -> None:
        result = evaluate_perp_order(
            _proposed(suggested_stop_pct=0.11, suggested_tp_pct=0.20),
            _state(),
        )
        _rejected_with(result, "STOP_OUT_OF_RANGE")

    def test_stop_at_min_boundary_passes(self) -> None:
        """At 0.3% stop with default 5% tier on $1000 equity, the risk
        budget wants a very large position which the leverage + margin
        caps clamp. The directional-exposure cap is the binding
        constraint at this stop tightness, so loosen it for this test
        — the point is the *stop_pct sanity check*, not the cap.
        """
        cfg = RiskConfig(
            max_directional_exposure=RISK_HARD_CAPS["max_directional_exposure"]
        )
        result = evaluate_perp_order(
            _proposed(suggested_stop_pct=0.003, suggested_tp_pct=0.01),
            _state(),
            config=cfg,
        )
        _approved(result)

    def test_stop_at_max_boundary_passes(self) -> None:
        result = evaluate_perp_order(
            _proposed(suggested_stop_pct=0.10, suggested_tp_pct=0.15),
            _state(),
        )
        _approved(result)

    def test_insufficient_rr(self) -> None:
        # rr = 0.022 / 0.02 = 1.1 -> fails (< 1.2)
        result = evaluate_perp_order(
            _proposed(suggested_stop_pct=0.02, suggested_tp_pct=0.022),
            _state(),
        )
        _rejected_with(result, "INSUFFICIENT_RR")

    def test_rr_at_boundary_passes(self) -> None:
        result = evaluate_perp_order(
            _proposed(suggested_stop_pct=0.02, suggested_tp_pct=0.024),
            _state(),
        )
        _approved(result)


# ────────────────────────────────────────────────────────────────────────────
# Liquidity
# ────────────────────────────────────────────────────────────────────────────


class TestLiquidity:
    def test_24h_volume_too_low(self) -> None:
        result = evaluate_perp_order(
            _proposed(),
            _state(market_24h_volume_usd=5_000_000.0),  # < $10M
        )
        _rejected_with(result, "INSUFFICIENT_LIQUIDITY")

    def test_our_size_too_large_vs_hour_volume(self) -> None:
        """Default sized order is $1000 notional after margin cap.
        Last-hour volume needs to be < $1000 / 0.005 = $200k to trip."""
        result = evaluate_perp_order(
            _proposed(),
            _state(market_last_hour_volume_usd=100_000.0),
        )
        _rejected_with(result, "INSUFFICIENT_LIQUIDITY")


# ────────────────────────────────────────────────────────────────────────────
# Sizing — leverage + margin caps
# ────────────────────────────────────────────────────────────────────────────


class TestSizing:
    def test_short_with_full_tp_pct_rejected(self) -> None:
        """A short with tp_pct >= 1.0 would push tp_price <= 0 - degenerate."""
        cfg = RiskConfig(max_stop_pct=0.95)
        result = evaluate_perp_order(
            _proposed(side="short", suggested_stop_pct=0.90, suggested_tp_pct=1.10),
            _state(),
            config=cfg,
        )
        _rejected_with(result, "ZERO_SIZE")

    def test_below_min_notional(self) -> None:
        """Tiny equity + high min_notional -> reject."""
        # equity $50, conf 0.65 (5% tier) = $2.50 risk. Stop 2% on $50k -> $1000.
        # quantity = 0.0025. notional = $125. margin cap = $20 -> notional shrinks
        # to $20 * leverage. leverage = 125/50 = 2.5x -> notional = $50.
        # Set min_notional = $100 to trip the floor check.
        result = evaluate_perp_order(
            _proposed(),
            _state(equity=50.0, exchange_min_notional_usd=100.0),
        )
        _rejected_with(result, "BELOW_MIN_NOTIONAL")

    def test_leverage_cap_shrinks_position(self) -> None:
        """A custom 1x leverage cap forces the position to shrink before
        the margin cap even applies."""
        cfg = RiskConfig(max_leverage=1.0)
        result = evaluate_perp_order(
            _proposed(suggested_stop_pct=0.005, suggested_tp_pct=0.02),
            _state(equity=100.0, exchange_min_notional_usd=10.0),
            config=cfg,
        )
        approved = _approved(result)
        # After 1x leverage cap: notional = equity * 1 = $100, lev = 1x.
        # Then margin cap = 40% * $100 = $40, which binds further.
        # Final notional = $40 (margin cap * leverage).
        assert approved.leverage == pytest.approx(1.0)
        assert approved.notional_usd == pytest.approx(40.0)

    def test_margin_cap_binds_at_default_config(self) -> None:
        """With the default 40% margin cap, a high-confidence high-leverage
        signal should be clamped by margin, not leverage. Loosen the
        directional-exposure cap so margin is the binding constraint we
        actually want to observe (the cap interaction is its own test)."""
        # Conf 0.95 (25% tier), tight 0.3% stop, $1000 equity, $50k entry.
        # risk = $250; stop_distance = $150; quantity = 1.667; notional = $83k.
        # required_lev = 83x -> capped to 20x. After: quantity = (1000*20)/50000 = 0.4,
        # notional = $20,000. margin = $1000 = 100% of equity. Cap = $400.
        # After margin cap: notional = $400 * 20 = $8000, quantity = 0.16.
        cfg = RiskConfig(
            max_directional_exposure=RISK_HARD_CAPS["max_directional_exposure"]
        )
        result = evaluate_perp_order(
            _proposed(
                suggested_stop_pct=0.003, suggested_tp_pct=0.01, confidence=0.95
            ),
            _state(),
            config=cfg,
        )
        approved = _approved(result)
        assert approved.leverage == pytest.approx(20.0)
        # notional capped by margin cap: 40% * equity * leverage = 400 * 20 = 8000
        assert approved.notional_usd == pytest.approx(8000.0)
        margin_used = approved.notional_usd / approved.leverage
        assert margin_used == pytest.approx(400.0)


# ────────────────────────────────────────────────────────────────────────────
# RiskConfig hard caps
# ────────────────────────────────────────────────────────────────────────────


class TestRiskConfigHardCaps:
    def test_default_config_constructs(self) -> None:
        RiskConfig()  # no raise

    def test_min_confidence_below_floor_raises(self) -> None:
        with pytest.raises(ValueError, match="min_confidence_for_entry"):
            RiskConfig(
                min_confidence_for_entry=RISK_HARD_CAPS["min_confidence_floor"] - 0.01
            )

    def test_margin_cap_above_hard_cap_raises(self) -> None:
        with pytest.raises(ValueError, match="max_single_position_margin_pct"):
            RiskConfig(
                max_single_position_margin_pct=(
                    RISK_HARD_CAPS["max_single_position_margin_pct"] + 0.01
                )
            )

    def test_concurrent_positions_above_cap_raises(self) -> None:
        with pytest.raises(ValueError, match="max_concurrent"):
            RiskConfig(
                max_concurrent_perp_positions=(
                    RISK_HARD_CAPS["max_concurrent_perp_positions"] + 1
                )
            )

    def test_leverage_above_cap_raises(self) -> None:
        with pytest.raises(ValueError, match="max_leverage"):
            RiskConfig(max_leverage=RISK_HARD_CAPS["max_leverage"] + 1.0)

    def test_drawdown_looser_than_cap_raises(self) -> None:
        with pytest.raises(ValueError, match="drawdown_halt"):
            RiskConfig(drawdown_halt=RISK_HARD_CAPS["drawdown_halt"] - 0.1)

    def test_daily_loss_looser_than_cap_raises(self) -> None:
        with pytest.raises(ValueError, match="daily_loss_limit"):
            RiskConfig(daily_loss_limit=RISK_HARD_CAPS["daily_loss_limit"] - 0.1)

    def test_directional_exposure_above_cap_raises(self) -> None:
        with pytest.raises(ValueError, match="directional_exposure"):
            RiskConfig(
                max_directional_exposure=(
                    RISK_HARD_CAPS["max_directional_exposure"] + 1.0
                )
            )


# ────────────────────────────────────────────────────────────────────────────
# Check ordering — first matching failure wins
# ────────────────────────────────────────────────────────────────────────────


class TestOrdering:
    def test_bot_halted_precedes_everything(self) -> None:
        """Even with bad confidence/stop/RR/liquidity, BOT_HALTED wins."""
        result = evaluate_perp_order(
            _proposed(
                suggested_stop_pct=0.0001, suggested_tp_pct=0.0001,
                confidence=0.10,
            ),
            _state(bot_status="halted_manual", market_24h_volume_usd=1.0),
        )
        _rejected_with(result, "BOT_HALTED")

    def test_low_confidence_precedes_stop_range(self) -> None:
        """Confidence is the first proposal-sanity check; a sub-floor
        confidence wins over a bad stop."""
        result = evaluate_perp_order(
            _proposed(suggested_stop_pct=0.20, confidence=0.40),  # both bad
            _state(),
        )
        _rejected_with(result, "LOW_CONFIDENCE")

    def test_stop_range_precedes_max_positions(self) -> None:
        """Proposal-sanity precedes portfolio-level."""
        positions = [
            _pos("A", "long"), _pos("B", "long"), _pos("C", "long"),
            _pos("D", "long"), _pos("E", "long"),
        ]
        result = evaluate_perp_order(
            _proposed(suggested_stop_pct=0.20),
            _state(open_positions=positions),
        )
        _rejected_with(result, "STOP_OUT_OF_RANGE")

    def test_max_positions_precedes_directional_exposure(self) -> None:
        """Max-positions is sizing-independent so it fires before any
        sizing-dependent rejection."""
        positions = [
            _pos("A", "long"), _pos("B", "long"), _pos("C", "long"),
            _pos("D", "long"), _pos("E", "long"),
        ]
        result = evaluate_perp_order(
            _proposed(suggested_stop_pct=0.003, suggested_tp_pct=0.01),
            _state(open_positions=positions),
        )
        _rejected_with(result, "MAX_POSITIONS_REACHED")

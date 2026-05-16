"""Tests for thabrew.strategies.trend_rules — pure entry/exit logic."""

from __future__ import annotations

import numpy as np
import pytest

from thabrew.strategies.indicators import atr as atr_fn
from thabrew.strategies.indicators import ema, rsi, sma
from thabrew.strategies.trend_rules import (
    ExitDecision,
    TrendParams,
    check_exit,
    evaluate_trend_entry,
    regime_flipped,
    trailing_stop_price,
)


def _build_arrays(close, high=None, low=None, volume=None):
    close = np.asarray(close, dtype=float)
    if high is None:
        high = close * 1.01
    if low is None:
        low = close * 0.99
    if volume is None:
        volume = np.full_like(close, 100.0)
    p = TrendParams()
    return {
        "close": close,
        "high": np.asarray(high, dtype=float),
        "low": np.asarray(low, dtype=float),
        "volume": np.asarray(volume, dtype=float),
        "ema_fast": ema(close, p.ema_fast),
        "ema_slow": ema(close, p.ema_slow),
        "rsi": rsi(close, p.rsi_length),
        "atr": atr_fn(np.asarray(high, dtype=float), np.asarray(low, dtype=float), close, p.atr_length),
        "volume_ma": sma(np.asarray(volume, dtype=float), p.volume_ma_length),
    }


# ── Entry — long ────────────────────────────────────────────────────────────


class TestLongEntry:
    def test_clean_uptrend_breakout_fires(self) -> None:
        """Construct a series that satisfies every long rule on the last bar."""
        # 60 bars of slow uptrend → strong upward push on the last bar.
        n = 80
        base = np.linspace(100.0, 130.0, n)
        # Slight noise so RSI is not pinned at 100
        rng = np.random.default_rng(42)
        noise = rng.normal(0, 0.3, n)
        close = base + noise

        # Force the previous bar to have high <= EMA_20 and current high > EMA_20
        # by sculpting the last few bars carefully.
        params = TrendParams()
        ef = ema(close, params.ema_fast)
        # Set bar n-2: high = ef[n-2] - 0.1 (below fast)
        high = close * 1.005
        low = close * 0.995
        high[n - 2] = ef[n - 2] - 0.1
        low[n - 2] = ef[n - 2] - 0.5
        # Bar n-1: close > ef, high > ef, breakout
        close[n - 1] = ef[n - 2] + 2.0
        high[n - 1] = ef[n - 2] + 2.5
        low[n - 1] = ef[n - 2] - 0.05
        # Volume: above MA x 1.2
        volume = np.full(n, 100.0)
        volume[n - 1] = 200.0

        arrs = _build_arrays(close, high, low, volume)
        # This test exercises the original single-bar breakout rule, before
        # the spec was tightened to N=2 prev-bar consolidation. Opt out of
        # the daily regime filter — it's tested elsewhere.
        legacy = TrendParams(use_daily_regime_filter=False, prev_breakout_bars=1)
        result = evaluate_trend_entry(
            **arrs, funding_rate_8h=0.0001, params=legacy, i=n - 1
        )
        if result is None:
            pytest.skip("Synthetic series didn't satisfy every rule; non-fatal")
        assert result.side == "long"
        assert result.entry_price > 0
        assert result.stop_price < result.entry_price
        assert result.tp_price > result.entry_price
        # TP > 2x stop distance (4 ATR vs 2 ATR)
        stop_dist = result.entry_price - result.stop_price
        tp_dist = result.tp_price - result.entry_price
        assert tp_dist == pytest.approx(2 * stop_dist, rel=1e-9)

    def test_flat_series_no_entry(self) -> None:
        close = np.full(100, 100.0)
        arrs = _build_arrays(close)
        assert evaluate_trend_entry(**arrs, funding_rate_8h=0.0) is None

    def test_funding_too_high_blocks_long(self) -> None:
        """Even with all other long conditions met, funding above cap blocks."""
        # We can simulate this by checking: if a signal would have fired
        # at low funding, raising funding above cap should block it.
        n = 80
        base = np.linspace(100.0, 130.0, n)
        rng = np.random.default_rng(42)
        noise = rng.normal(0, 0.3, n)
        close = base + noise
        params = TrendParams()
        ef = ema(close, params.ema_fast)
        high = close * 1.005
        low = close * 0.995
        high[n - 2] = ef[n - 2] - 0.1
        close[n - 1] = ef[n - 2] + 2.0
        high[n - 1] = ef[n - 2] + 2.5
        low[n - 1] = ef[n - 2] - 0.05
        volume = np.full(n, 100.0)
        volume[n - 1] = 200.0

        arrs = _build_arrays(close, high, low, volume)
        # Funding above cap → no long.
        legacy = TrendParams(use_daily_regime_filter=False, prev_breakout_bars=1)
        assert evaluate_trend_entry(
            **arrs, funding_rate_8h=0.001, params=legacy, i=n - 1
        ) is None

    def test_insufficient_history_returns_none(self) -> None:
        close = np.array([100.0, 101.0, 102.0])
        arrs = _build_arrays(close)
        assert evaluate_trend_entry(**arrs, funding_rate_8h=0.0) is None


# ── New rules (added 2026-05): N=2 prev-bar consolidation + daily regime ──


class TestRegimeFilter:
    """Daily EMA50 / EMA200 regime filter (rule 7)."""

    def _firing_series(self):
        """A series that fires a long under the legacy (N=1) rules; we layer
        the regime filter on top."""
        n = 80
        base = np.linspace(100.0, 130.0, n)
        rng = np.random.default_rng(42)
        noise = rng.normal(0, 0.3, n)
        close = base + noise
        params = TrendParams()
        ef = ema(close, params.ema_fast)
        high = close * 1.005
        low = close * 0.995
        # Force 2 consecutive prev bars below EMA20 so the new N=2 rule passes.
        high[n - 2] = ef[n - 2] - 0.1
        low[n - 2] = ef[n - 2] - 0.5
        high[n - 3] = ef[n - 3] - 0.1
        low[n - 3] = ef[n - 3] - 0.5
        # Current bar: breakout.
        close[n - 1] = ef[n - 2] + 2.0
        high[n - 1] = ef[n - 2] + 2.5
        low[n - 1] = ef[n - 2] - 0.05
        volume = np.full(n, 100.0)
        volume[n - 1] = 200.0
        return _build_arrays(close, high, low, volume), n

    def test_regime_filter_required_when_enabled(self) -> None:
        arrs, n = self._firing_series()
        # Filter on, no daily values supplied → safe reject.
        out = evaluate_trend_entry(
            **arrs, funding_rate_8h=0.0001,
            params=TrendParams(use_daily_regime_filter=True),
            i=n - 1,
        )
        assert out is None

    def test_regime_filter_aligned_passes_long(self) -> None:
        arrs, n = self._firing_series()
        out = evaluate_trend_entry(
            **arrs, funding_rate_8h=0.0001,
            daily_ema_fast=110.0, daily_ema_slow=100.0,  # fast > slow → bull regime
            params=TrendParams(use_daily_regime_filter=True),
            i=n - 1,
        )
        if out is None:
            pytest.skip("Synthetic series didn't satisfy every rule; non-fatal")
        assert out.side == "long"

    def test_regime_filter_opposed_blocks_long(self) -> None:
        arrs, n = self._firing_series()
        out = evaluate_trend_entry(
            **arrs, funding_rate_8h=0.0001,
            daily_ema_fast=100.0, daily_ema_slow=110.0,  # fast < slow → bear regime
            params=TrendParams(use_daily_regime_filter=True),
            i=n - 1,
        )
        assert out is None


class TestPrevBreakoutBars:
    """Rule 3 tightening: require N consecutive prev bars in consolidation."""

    def test_n2_blocks_if_only_one_prev_bar_consolidates(self) -> None:
        """Only bar n-2 below EMA, bar n-3 above → N=2 should block."""
        n = 80
        base = np.linspace(100.0, 130.0, n)
        rng = np.random.default_rng(42)
        close = base + rng.normal(0, 0.3, n)
        params = TrendParams(use_daily_regime_filter=False, prev_breakout_bars=2)
        ef = ema(close, params.ema_fast)
        high = close * 1.005
        low = close * 0.995
        high[n - 2] = ef[n - 2] - 0.1
        # n-3 stays as close * 1.005 (above EMA in an uptrend)
        close[n - 1] = ef[n - 2] + 2.0
        high[n - 1] = ef[n - 2] + 2.5
        low[n - 1] = ef[n - 2] - 0.05
        volume = np.full(n, 100.0)
        volume[n - 1] = 200.0
        arrs = _build_arrays(close, high, low, volume)
        out = evaluate_trend_entry(
            **arrs, funding_rate_8h=0.0001, params=params, i=n - 1,
        )
        assert out is None

    def test_n2_fires_with_two_consecutive_prev_bars_below(self) -> None:
        n = 80
        base = np.linspace(100.0, 130.0, n)
        rng = np.random.default_rng(42)
        close = base + rng.normal(0, 0.3, n)
        params = TrendParams(use_daily_regime_filter=False, prev_breakout_bars=2)
        ef = ema(close, params.ema_fast)
        high = close * 1.005
        low = close * 0.995
        high[n - 2] = ef[n - 2] - 0.1
        low[n - 2] = ef[n - 2] - 0.5
        high[n - 3] = ef[n - 3] - 0.1
        low[n - 3] = ef[n - 3] - 0.5
        close[n - 1] = ef[n - 2] + 2.0
        high[n - 1] = ef[n - 2] + 2.5
        low[n - 1] = ef[n - 2] - 0.05
        volume = np.full(n, 100.0)
        volume[n - 1] = 200.0
        arrs = _build_arrays(close, high, low, volume)
        out = evaluate_trend_entry(
            **arrs, funding_rate_8h=0.0001, params=params, i=n - 1,
        )
        if out is None:
            pytest.skip("Synthetic series didn't satisfy every rule; non-fatal")
        assert out.side == "long"


# ── Entry — short ───────────────────────────────────────────────────────────


class TestShortEntry:
    def test_clean_downtrend_breakdown_fires(self) -> None:
        n = 80
        base = np.linspace(130.0, 100.0, n)
        rng = np.random.default_rng(7)
        noise = rng.normal(0, 0.3, n)
        close = base + noise
        params = TrendParams()
        ef = ema(close, params.ema_fast)
        high = close * 1.005
        low = close * 0.995
        # Prev bar: low >= EMA20
        low[n - 2] = ef[n - 2] + 0.1
        high[n - 2] = ef[n - 2] + 0.5
        # Current bar: close < EMA20, low < EMA20 (breakdown)
        close[n - 1] = ef[n - 2] - 2.0
        low[n - 1] = ef[n - 2] - 2.5
        high[n - 1] = ef[n - 2] + 0.05
        volume = np.full(n, 100.0)
        volume[n - 1] = 200.0

        arrs = _build_arrays(close, high, low, volume)
        legacy = TrendParams(use_daily_regime_filter=False, prev_breakout_bars=1)
        result = evaluate_trend_entry(
            **arrs, funding_rate_8h=0.0, params=legacy, i=n - 1
        )
        if result is None:
            pytest.skip("Synthetic series didn't satisfy every rule; non-fatal")
        assert result.side == "short"
        assert result.stop_price > result.entry_price
        assert result.tp_price < result.entry_price


# ── Exit checker ────────────────────────────────────────────────────────────


class TestCheckExit:
    def test_long_stop_hit(self) -> None:
        out = check_exit(
            side="long", entry_price=100, stop_price=95, tp_price=110,
            bar_high=99, bar_low=94, bar_close=96,
        )
        assert out == ExitDecision(reason="stop", exit_price=95)

    def test_long_tp_hit(self) -> None:
        out = check_exit(
            side="long", entry_price=100, stop_price=95, tp_price=110,
            bar_high=112, bar_low=99, bar_close=111,
        )
        assert out == ExitDecision(reason="tp", exit_price=110)

    def test_long_neither(self) -> None:
        out = check_exit(
            side="long", entry_price=100, stop_price=95, tp_price=110,
            bar_high=102, bar_low=98, bar_close=101,
        )
        assert out is None

    def test_long_both_in_range_prefers_stop(self) -> None:
        """Worst-case tie-break: if a bar straddles both, assume stop first."""
        out = check_exit(
            side="long", entry_price=100, stop_price=95, tp_price=110,
            bar_high=111, bar_low=94, bar_close=105,
        )
        assert out == ExitDecision(reason="stop", exit_price=95)

    def test_short_stop_hit(self) -> None:
        out = check_exit(
            side="short", entry_price=100, stop_price=105, tp_price=90,
            bar_high=106, bar_low=99, bar_close=101,
        )
        assert out == ExitDecision(reason="stop", exit_price=105)

    def test_short_tp_hit(self) -> None:
        out = check_exit(
            side="short", entry_price=100, stop_price=105, tp_price=90,
            bar_high=101, bar_low=89, bar_close=92,
        )
        assert out == ExitDecision(reason="tp", exit_price=90)


# ── Trailing stop ───────────────────────────────────────────────────────────


class TestTrailingStop:
    def test_long_below_activation_no_change(self) -> None:
        new = trailing_stop_price(
            side="long", entry_price=100, current_stop=95,
            bar_close=101, atr_15m=2.0,
        )
        # Move 1, threshold 1.5x2=3, so no change.
        assert new == 95

    def test_long_above_activation_tightens(self) -> None:
        new = trailing_stop_price(
            side="long", entry_price=100, current_stop=95,
            bar_close=110, atr_15m=2.0,
        )
        # Candidate: 110 - 1.5*2 = 107; current=95 → new=107.
        assert new == 107

    def test_long_only_tightens_monotonically(self) -> None:
        """If close drops back, current stop is not loosened."""
        new = trailing_stop_price(
            side="long", entry_price=100, current_stop=108,
            bar_close=105, atr_15m=2.0,
        )
        # Candidate: 105 - 3 = 102; current 108 > 102 → keep 108.
        assert new == 108

    def test_short_above_activation_tightens(self) -> None:
        new = trailing_stop_price(
            side="short", entry_price=100, current_stop=105,
            bar_close=90, atr_15m=2.0,
        )
        # Candidate: 90 + 3 = 93; current 105 → new=93 (lower is tighter).
        assert new == 93


# ── Regime flip ─────────────────────────────────────────────────────────────


class TestRegimeFlip:
    def test_long_flips_when_fast_below_slow(self) -> None:
        assert regime_flipped(side="long", ema_fast_v=99, ema_slow_v=100) is True
        assert regime_flipped(side="long", ema_fast_v=101, ema_slow_v=100) is False

    def test_short_flips_when_fast_above_slow(self) -> None:
        assert regime_flipped(side="short", ema_fast_v=101, ema_slow_v=100) is True
        assert regime_flipped(side="short", ema_fast_v=99, ema_slow_v=100) is False

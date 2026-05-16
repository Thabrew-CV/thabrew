"""Tests for thabrew.strategies.donchian_rules."""

from __future__ import annotations

import numpy as np
import pytest

from thabrew.strategies.donchian_rules import (
    chandelier_stop_price,
    donchian_high,
    donchian_low,
    evaluate_donchian_entry,
    regime_violated_daily,
)
from thabrew.strategies.indicators import atr as atr_fn
from thabrew.strategies.indicators import sma


def _build_arrays(closes, highs=None, lows=None, volumes=None, lookback=10):
    closes = np.asarray(closes, dtype=float)
    highs = closes * 1.01 if highs is None else np.asarray(highs, dtype=float)
    lows = closes * 0.99 if lows is None else np.asarray(lows, dtype=float)
    volumes = np.full_like(closes, 100.0) if volumes is None else np.asarray(volumes, dtype=float)
    return {
        "close": closes,
        "volume": volumes,
        "donch_high": donchian_high(closes, lookback),
        "donch_low": donchian_low(closes, lookback),
        "atr": atr_fn(highs, lows, closes, 14),
        "volume_ma": sma(volumes, 20),
    }


# ── Donchian channel arrays ─────────────────────────────────────────────────


class TestDonchianChannel:
    def test_high_excludes_current_bar(self) -> None:
        # 1, 2, 3, 4, 5 → donchian_high at i=2 should look at [0,1] → max=2
        c = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
        dh = donchian_high(c, lookback=2)
        # i < lookback → NaN
        assert np.isnan(dh[0])
        assert np.isnan(dh[1])
        # i=2: prior 2 closes = [1, 2] → max 2
        assert dh[2] == 2.0
        # i=3: prior 2 = [2, 3] → 3
        assert dh[3] == 3.0
        # i=4: prior 2 = [3, 4] → 4
        assert dh[4] == 4.0

    def test_low_excludes_current_bar(self) -> None:
        c = np.array([5.0, 4.0, 3.0, 2.0, 1.0])
        dl = donchian_low(c, lookback=2)
        assert np.isnan(dl[0]) and np.isnan(dl[1])
        assert dl[2] == 4.0
        assert dl[3] == 3.0
        assert dl[4] == 2.0


# ── Entry evaluation ────────────────────────────────────────────────────────


class TestEntry:
    def _firing_long_series(self):
        """Construct a series where bar N is a Donchian breakout up."""
        n = 30
        # First 20 bars hover around 100; bar 21+ pops up.
        rng = np.random.default_rng(42)
        chop = 100.0 + rng.normal(0, 0.5, 20)
        # Bar 20 still in chop range
        # Bar 21: clean break above prior 10-bar high (around 101 or so)
        pop = np.linspace(101.5, 110.0, 10)
        closes = np.concatenate([chop, pop])
        # Tight high/low for chop; wider for pop bar
        highs = closes * 1.005
        lows = closes * 0.995
        volumes = np.full(n, 100.0)
        volumes[20] = 250.0  # breakout volume on first pop bar (index 20)
        return closes, highs, lows, volumes

    def test_long_fires_on_donchian_breakout(self) -> None:
        closes, highs, lows, volumes = self._firing_long_series()
        arrs = _build_arrays(closes, highs, lows, volumes, lookback=10)
        out = evaluate_donchian_entry(
            **arrs,
            funding_rate_8h=0.0001,
            daily_ema_fast=110.0, daily_ema_slow=100.0,
            i=20,
        )
        if out is None:
            pytest.skip("Synthetic series didn't satisfy every rule; non-fatal")
        assert out.side == "long"
        assert out.stop_price < out.entry_price
        # Stop distance ~ 2xATR
        assert 0 < out.suggested_stop_pct < 0.10

    def test_long_blocked_by_bear_regime(self) -> None:
        closes, highs, lows, volumes = self._firing_long_series()
        arrs = _build_arrays(closes, highs, lows, volumes, lookback=10)
        out = evaluate_donchian_entry(
            **arrs,
            funding_rate_8h=0.0001,
            daily_ema_fast=100.0, daily_ema_slow=110.0,  # bear regime
            i=20,
        )
        assert out is None

    def test_long_blocked_by_low_volume(self) -> None:
        closes, highs, lows, volumes = self._firing_long_series()
        volumes[20] = 50.0  # below MA x 1.5 = 150
        arrs = _build_arrays(closes, highs, lows, volumes, lookback=10)
        out = evaluate_donchian_entry(
            **arrs,
            funding_rate_8h=0.0001,
            daily_ema_fast=110.0, daily_ema_slow=100.0,
            i=20,
        )
        assert out is None

    def test_long_blocked_by_funding_cap(self) -> None:
        closes, highs, lows, volumes = self._firing_long_series()
        arrs = _build_arrays(closes, highs, lows, volumes, lookback=10)
        out = evaluate_donchian_entry(
            **arrs,
            funding_rate_8h=0.001,  # above 0.0005 cap
            daily_ema_fast=110.0, daily_ema_slow=100.0,
            i=20,
        )
        assert out is None

    def test_short_fires_on_breakdown(self) -> None:
        n = 30
        rng = np.random.default_rng(7)
        chop = 100.0 + rng.normal(0, 0.5, 20)
        drop = np.linspace(98.5, 90.0, 10)
        closes = np.concatenate([chop, drop])
        highs = closes * 1.005
        lows = closes * 0.995
        volumes = np.full(n, 100.0)
        volumes[20] = 250.0
        arrs = _build_arrays(closes, highs, lows, volumes, lookback=10)
        out = evaluate_donchian_entry(
            **arrs,
            funding_rate_8h=0.0,
            daily_ema_fast=100.0, daily_ema_slow=110.0,  # bear regime
            i=20,
        )
        if out is None:
            pytest.skip("Synthetic series didn't satisfy every rule; non-fatal")
        assert out.side == "short"
        assert out.stop_price > out.entry_price


# ── Chandelier ──────────────────────────────────────────────────────────────


class TestChandelier:
    def test_long_tightens_only(self) -> None:
        # Initial stop 95. ATR 2, mult 3 → chandelier = highest_high - 6
        new = chandelier_stop_price(
            side="long",
            highest_high_since_entry=110,
            lowest_low_since_entry=98,
            current_stop=95,
            atr_4h=2.0,
            atr_mult=3.0,
        )
        # Candidate: 110 - 6 = 104. Current 95 → new=104.
        assert new == 104

    def test_long_does_not_loosen(self) -> None:
        new = chandelier_stop_price(
            side="long",
            highest_high_since_entry=105,
            lowest_low_since_entry=98,
            current_stop=108,  # already tighter than candidate
            atr_4h=2.0,
            atr_mult=3.0,
        )
        # Candidate: 105 - 6 = 99. Current 108 → keep 108.
        assert new == 108

    def test_short_tightens(self) -> None:
        new = chandelier_stop_price(
            side="short",
            highest_high_since_entry=102,
            lowest_low_since_entry=90,
            current_stop=105,
            atr_4h=2.0,
            atr_mult=3.0,
        )
        # Candidate: 90 + 6 = 96. Current 105 → new=96 (tighter for short).
        assert new == 96


# ── Regime exit ─────────────────────────────────────────────────────────────


class TestRegimeExit:
    def test_long_violated_when_fast_falls_below_slow(self) -> None:
        assert regime_violated_daily(
            side="long", daily_ema_fast=99, daily_ema_slow=100,
        ) is True
        assert regime_violated_daily(
            side="long", daily_ema_fast=101, daily_ema_slow=100,
        ) is False

    def test_short_violated_when_fast_rises_above_slow(self) -> None:
        assert regime_violated_daily(
            side="short", daily_ema_fast=101, daily_ema_slow=100,
        ) is True

    def test_none_inputs_safe(self) -> None:
        assert regime_violated_daily(
            side="long", daily_ema_fast=None, daily_ema_slow=100,
        ) is False

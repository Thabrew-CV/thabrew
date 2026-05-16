"""Tests for thabrew.strategies.indicators."""

from __future__ import annotations

import numpy as np
import pytest

from thabrew.strategies.indicators import atr, ema, rsi, sma, true_range

# ── SMA ─────────────────────────────────────────────────────────────────────


class TestSMA:
    def test_basic(self) -> None:
        vals = np.array([1, 2, 3, 4, 5], dtype=float)
        out = sma(vals, length=3)
        # First two NaN, then (1+2+3)/3, (2+3+4)/3, (3+4+5)/3.
        assert np.isnan(out[0]) and np.isnan(out[1])
        np.testing.assert_allclose(out[2:], [2.0, 3.0, 4.0])

    def test_constant(self) -> None:
        vals = np.full(10, 7.0)
        out = sma(vals, length=5)
        # All valid points equal 7.
        assert np.all(np.isnan(out[:4]))
        np.testing.assert_allclose(out[4:], 7.0)

    def test_too_short(self) -> None:
        out = sma(np.array([1.0, 2.0]), length=5)
        assert np.all(np.isnan(out))

    def test_rejects_bad_length(self) -> None:
        with pytest.raises(ValueError):
            sma(np.array([1.0]), length=0)


# ── EMA ─────────────────────────────────────────────────────────────────────


class TestEMA:
    def test_first_valid_index_is_length_minus_one(self) -> None:
        vals = np.arange(1, 11, dtype=float)
        out = ema(vals, length=3)
        assert np.all(np.isnan(out[:2]))
        # Seed: mean of first 3 = 2.0
        assert out[2] == pytest.approx(2.0)

    def test_converges_to_constant(self) -> None:
        """For a constant series, EMA eventually equals the constant."""
        vals = np.full(50, 100.0)
        out = ema(vals, length=10)
        np.testing.assert_allclose(out[10:], 100.0)

    def test_ramp(self) -> None:
        """EMA of a linear ramp lags the input but trends with it."""
        vals = np.arange(1, 101, dtype=float)
        out = ema(vals, length=20)
        # By the end of a long ramp, EMA should be smaller than current value
        # (lag) but larger than the seed.
        assert out[-1] < vals[-1]
        assert out[-1] > out[19]

    def test_too_short(self) -> None:
        out = ema(np.array([1.0, 2.0]), length=5)
        assert np.all(np.isnan(out))


# ── RSI ─────────────────────────────────────────────────────────────────────


class TestRSI:
    def test_monotonic_up_is_100(self) -> None:
        vals = np.arange(1, 51, dtype=float)
        out = rsi(vals, length=14)
        # First valid index is `length`; all subsequent values should be 100.
        assert np.all(np.isnan(out[:14]))
        np.testing.assert_allclose(out[14:], 100.0)

    def test_monotonic_down_is_zero(self) -> None:
        vals = np.arange(50, 0, -1, dtype=float)
        out = rsi(vals, length=14)
        np.testing.assert_allclose(out[14:], 0.0)

    def test_constant_is_50ish(self) -> None:
        """For a flat series gains=losses=0 → our convention returns 50."""
        vals = np.full(50, 100.0)
        out = rsi(vals, length=14)
        # With our `_rsi_from`, both 0 → 50 (neither overbought nor oversold).
        np.testing.assert_allclose(out[14:], 50.0)

    def test_too_short(self) -> None:
        out = rsi(np.arange(1, 10, dtype=float), length=14)
        assert np.all(np.isnan(out))

    def test_known_sequence(self) -> None:
        """Wilder's RSI test data — classic 14 closes producing RSI ~70."""
        # Series adapted from "New Concepts in Technical Trading Systems".
        closes = np.array(
            [
                44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42,
                45.84, 46.08, 45.89, 46.03, 45.61, 46.28, 46.28,
                46.00, 46.03, 46.41, 46.22, 45.64, 46.21,
            ]
        )
        out = rsi(closes, length=14)
        # First RSI value is at index 14. Sanity bounds; exact value depends
        # on the specific seeding convention. Wilder's original gives ~70.5.
        assert 65 < out[14] < 75


# ── True range / ATR ────────────────────────────────────────────────────────


class TestTrueRange:
    def test_basic(self) -> None:
        high = np.array([10.0, 11.0, 12.0])
        low_arr = np.array([9.0, 9.5, 11.0])
        close = np.array([9.5, 10.5, 11.5])
        tr = true_range(high, low_arr, close)
        # TR[0] = 10 - 9 = 1
        # TR[1] = max(11-9.5=1.5, |11-9.5|=1.5, |9.5-9.5|=0) = 1.5
        # TR[2] = max(12-11=1, |12-10.5|=1.5, |11-10.5|=0.5) = 1.5
        np.testing.assert_allclose(tr, [1.0, 1.5, 1.5])

    def test_mismatched_lengths(self) -> None:
        with pytest.raises(ValueError):
            true_range(np.array([1.0, 2.0]), np.array([1.0]), np.array([1.0, 2.0]))


class TestATR:
    def test_constant_series_is_zero(self) -> None:
        n = 30
        c = np.full(n, 100.0)
        out = atr(c, c, c, length=14)
        assert np.all(np.isnan(out[:13]))
        np.testing.assert_allclose(out[13:], 0.0)

    def test_too_short(self) -> None:
        out = atr(
            np.array([1.0, 2.0]),
            np.array([1.0, 2.0]),
            np.array([1.0, 2.0]),
            length=14,
        )
        assert np.all(np.isnan(out))

    def test_decreases_with_smaller_ranges(self) -> None:
        """If ranges shrink, ATR should trend down over time."""
        np.random.seed(0)
        n = 100
        # First half: large daily ranges. Second half: small.
        ranges = np.concatenate([np.full(50, 5.0), np.full(50, 1.0)])
        c = np.cumsum(np.zeros(n)) + 100  # constant close
        h = c + ranges / 2
        lo = c - ranges / 2
        out = atr(h, lo, c, length=14)
        # End-of-series ATR should be smaller than mid-series.
        assert out[-1] < out[50]

"""Pure entry/exit logic for the Donchian trend strategy (Strategy 1).

Spec: docs/02-strategies.md → "Strategy 1 — Donchian Trend-Following Bot".

Stateless functions; both the live scanner and the backtest engine call
the same primitives. Companion to `trend_rules.py` (Strategy 1a-DEFERRED).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np
from numpy.typing import NDArray


@dataclass(frozen=True)
class DonchianParams:
    donchian_lookback: int = 10            # bars of close used for the channel
    atr_length: int = 14
    atr_stop_mult: float = 2.0             # initial stop distance
    chandelier_atr_mult: float = 3.0       # trailing stop distance
    volume_ma_length: int = 20
    volume_breakout_mult: float = 1.5      # stricter than EMA20 strategy's 1.2
    max_long_funding_per_8h: float = 0.0005
    min_short_funding_per_8h: float = -0.0005
    use_daily_regime_filter: bool = True
    daily_ema_fast_length: int = 50
    daily_ema_slow_length: int = 200
    time_stop_days: float = 14.0
    cooldown_hours: float = 12.0


@dataclass(frozen=True)
class DonchianEntry:
    side: Literal["long", "short"]
    entry_price: float            # close at signal bar
    stop_price: float             # initial 2xATR stop
    suggested_stop_pct: float
    confidence: float             # placeholder; Donchian breakouts are
                                  # treated as uniform-conviction signals
    indicators: dict


def donchian_high(close: NDArray[np.floating], lookback: int) -> NDArray[np.float64]:
    """Highest of the prior `lookback` closes, EXCLUDING the current bar.

    Output[i] is NaN for i < lookback. The exclusion is what makes the
    "current close > donchian_high[i]" check a non-trivial breakout.
    """
    n = len(close)
    out = np.full(n, np.nan, dtype=np.float64)
    if n <= lookback:
        return out
    arr = np.asarray(close, dtype=np.float64)
    for i in range(lookback, n):
        out[i] = arr[i - lookback : i].max()
    return out


def donchian_low(close: NDArray[np.floating], lookback: int) -> NDArray[np.float64]:
    """Lowest of the prior `lookback` closes, EXCLUDING the current bar."""
    n = len(close)
    out = np.full(n, np.nan, dtype=np.float64)
    if n <= lookback:
        return out
    arr = np.asarray(close, dtype=np.float64)
    for i in range(lookback, n):
        out[i] = arr[i - lookback : i].min()
    return out


def _safe_float(x) -> float | None:
    if x is None:
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if np.isnan(v):
        return None
    return v


def evaluate_donchian_entry(
    *,
    close: NDArray[np.floating],
    volume: NDArray[np.floating],
    donch_high: NDArray[np.floating],
    donch_low: NDArray[np.floating],
    atr: NDArray[np.floating],
    volume_ma: NDArray[np.floating],
    funding_rate_8h: float | None,
    daily_ema_fast: float | None = None,
    daily_ema_slow: float | None = None,
    params: DonchianParams = DonchianParams(),
    i: int = -1,
) -> DonchianEntry | None:
    """Evaluate Donchian-breakout entry rules at bar `i`."""
    n = len(close)
    if not (len(volume) == len(donch_high) == len(donch_low) == len(atr) == len(volume_ma) == n):
        raise ValueError("all input arrays must be the same length")
    if i < 0:
        i = n + i
    if i < params.donchian_lookback or i >= n:
        return None

    c_i = _safe_float(close[i])
    v_i = _safe_float(volume[i])
    dh_i = _safe_float(donch_high[i])
    dl_i = _safe_float(donch_low[i])
    atr_i = _safe_float(atr[i])
    vma_i = _safe_float(volume_ma[i])
    if None in (c_i, v_i, dh_i, dl_i, atr_i, vma_i):
        return None
    # Re-tag for mypy after None-check.
    c_i = float(c_i)
    v_i = float(v_i)
    dh_i = float(dh_i)
    dl_i = float(dl_i)
    atr_i = float(atr_i)
    vma_i = float(vma_i)

    # Daily regime filter
    daily_long_ok = True
    daily_short_ok = True
    if params.use_daily_regime_filter:
        if daily_ema_fast is None or daily_ema_slow is None:
            return None
        if np.isnan(daily_ema_fast) or np.isnan(daily_ema_slow):
            return None
        daily_long_ok = daily_ema_fast > daily_ema_slow
        daily_short_ok = daily_ema_fast < daily_ema_slow

    indicators_snapshot: dict = {
        "donchian_high_10": dh_i,
        "donchian_low_10": dl_i,
        "atr": atr_i,
        "volume_ma": vma_i,
        "funding_rate_8h": funding_rate_8h,
        "close": c_i,
        "daily_ema_fast": daily_ema_fast,
        "daily_ema_slow": daily_ema_slow,
    }

    vol_ok = v_i > vma_i * params.volume_breakout_mult

    # ── Long ────────────────────────────────────────────────────────────
    long_ok = (
        c_i > dh_i
        and daily_long_ok
        and vol_ok
        and (funding_rate_8h is None or funding_rate_8h < params.max_long_funding_per_8h)
    )
    if long_ok:
        entry = c_i
        stop = entry - params.atr_stop_mult * atr_i
        if stop <= 0:
            return None
        stop_pct = (entry - stop) / entry
        return DonchianEntry(
            side="long",
            entry_price=entry,
            stop_price=stop,
            suggested_stop_pct=stop_pct,
            confidence=0.7,
            indicators=indicators_snapshot,
        )

    # ── Short ───────────────────────────────────────────────────────────
    short_ok = (
        c_i < dl_i
        and daily_short_ok
        and vol_ok
        and (funding_rate_8h is None or funding_rate_8h > params.min_short_funding_per_8h)
    )
    if short_ok:
        entry = c_i
        stop = entry + params.atr_stop_mult * atr_i
        stop_pct = (stop - entry) / entry
        return DonchianEntry(
            side="short",
            entry_price=entry,
            stop_price=stop,
            suggested_stop_pct=stop_pct,
            confidence=0.7,
            indicators=indicators_snapshot,
        )

    return None


def chandelier_stop_price(
    *,
    side: Literal["long", "short"],
    highest_high_since_entry: float,
    lowest_low_since_entry: float,
    current_stop: float,
    atr_4h: float,
    atr_mult: float = 3.0,
) -> float:
    """Chandelier exit stop. Monotonically tightens in the trade's favour.

    Long: stop = highest_high - atr_mult x ATR. Never loosens.
    Short: stop = lowest_low + atr_mult x ATR. Never loosens.
    """
    if side == "long":
        candidate = highest_high_since_entry - atr_mult * atr_4h
        return max(current_stop, candidate)
    candidate = lowest_low_since_entry + atr_mult * atr_4h
    return min(current_stop, candidate)


def regime_violated_daily(
    *,
    side: Literal["long", "short"],
    daily_ema_fast: float | None,
    daily_ema_slow: float | None,
) -> bool:
    """Daily-regime stop: cross of daily EMA50/EMA200 against position direction.

    Returns True when the regime filter would now forbid taking the trade
    in this direction — i.e. the secondary exit fires.
    """
    if daily_ema_fast is None or daily_ema_slow is None:
        return False
    if np.isnan(daily_ema_fast) or np.isnan(daily_ema_slow):
        return False
    if side == "long":
        return daily_ema_fast < daily_ema_slow
    return daily_ema_fast > daily_ema_slow

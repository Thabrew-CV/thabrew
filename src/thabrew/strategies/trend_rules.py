"""Pure entry/exit logic for the trend strategy.

These functions are deliberately stateless and free of IO — both
`trend_scanner.py` (live) and `backtest.py` import the same functions.
Spec lives in docs/02-strategies.md → Strategy 1.

Inputs are typically numpy arrays of 4h OHLCV plus pre-computed indicator
arrays. Outputs are plain Python values so the caller can decide whether
to materialise a `TrendSignal` or just record a backtest trade.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np
from numpy.typing import NDArray

# Strategy parameters (docs/02-strategies.md). Treated as constants here;
# Phase 2 backtest can pass an overridden `TrendParams` to tune.


@dataclass(frozen=True)
class TrendParams:
    ema_fast: int = 20
    ema_slow: int = 50
    rsi_length: int = 14
    rsi_long_min: float = 50.0
    rsi_long_max: float = 75.0
    rsi_short_min: float = 25.0
    rsi_short_max: float = 50.0
    atr_length: int = 14
    atr_stop_mult: float = 2.0
    atr_tp_mult: float = 4.0
    volume_ma_length: int = 20
    volume_breakout_mult: float = 1.2
    # Funding caps — per-period rate. HL pays hourly; Bybit/CCXT typically
    # report 8h rate. The spec quotes "< 0.05% per 8h"; for HL we'll convert
    # at the call site if needed.
    max_long_funding_per_8h: float = 0.0005
    min_short_funding_per_8h: float = -0.0005
    # Tighter breakout filter (docs/02-strategies.md rule 3, updated 2026-05):
    # require this many consecutive prior bars to have high <= EMA_20 (or
    # low >= EMA_20 for shorts) before counting the current bar as a fresh
    # breakout. Set to 1 to recover the original single-bar rule.
    prev_breakout_bars: int = 2
    # Daily regime filter (docs/02-strategies.md rule 7, added 2026-05):
    # require daily EMA_50 vs EMA_200 alignment with the trade direction.
    # When True, caller must supply daily EMA values to evaluate_trend_entry;
    # otherwise the entry is safe-rejected.
    use_daily_regime_filter: bool = True
    daily_ema_fast_length: int = 50
    daily_ema_slow_length: int = 200


@dataclass(frozen=True)
class TrendEntry:
    """Result of evaluating entry rules at a given bar."""

    side: Literal["long", "short"]
    entry_price: float
    stop_price: float
    tp_price: float
    suggested_stop_pct: float
    suggested_tp_pct: float
    confidence: float
    indicators: dict


def _safe_float(x: float | np.floating) -> float | None:
    if x is None or np.isnan(x):
        return None
    return float(x)


def evaluate_trend_entry(
    *,
    close: NDArray[np.floating],
    high: NDArray[np.floating],
    low: NDArray[np.floating],
    volume: NDArray[np.floating],
    ema_fast: NDArray[np.floating],
    ema_slow: NDArray[np.floating],
    rsi: NDArray[np.floating],
    atr: NDArray[np.floating],
    volume_ma: NDArray[np.floating],
    funding_rate_8h: float | None,
    daily_ema_fast: float | None = None,
    daily_ema_slow: float | None = None,
    params: TrendParams = TrendParams(),
    i: int = -1,
) -> TrendEntry | None:
    """Evaluate entry rules at bar index `i` (default: most recent bar).

    Returns `TrendEntry` if a long or short signal fires, else None. The
    candle at index `i` must be considered closed; we never look at bar
    `i+1` (that would be lookahead bias in the backtest).

    `daily_ema_fast` and `daily_ema_slow` are scalar values of the daily
    EMA50 and EMA200 *as of bar i's timestamp*. When `params.use_daily_regime_filter`
    is True, both must be supplied; otherwise the entry is safe-rejected.
    """
    n = len(close)
    if not (
        len(high) == len(low) == len(volume)
        == len(ema_fast) == len(ema_slow)
        == len(rsi) == len(atr) == len(volume_ma) == n
    ):
        raise ValueError("all input arrays must be the same length")
    if i < 0:
        i = n + i
    # Need at least `prev_breakout_bars` bars of history + current bar.
    if i < params.prev_breakout_bars or i >= n:
        return None

    # Daily regime filter — short-circuit safely if required data is missing.
    daily_long_ok = True
    daily_short_ok = True
    if params.use_daily_regime_filter:
        if daily_ema_fast is None or daily_ema_slow is None:
            return None
        if np.isnan(daily_ema_fast) or np.isnan(daily_ema_slow):
            return None
        daily_long_ok = daily_ema_fast > daily_ema_slow
        daily_short_ok = daily_ema_fast < daily_ema_slow

    # Indicator values at bar i. Any NaN → not enough history yet.
    c_i = _safe_float(close[i])
    h_i = _safe_float(high[i])
    l_i = _safe_float(low[i])
    v_i = _safe_float(volume[i])
    ef_i = _safe_float(ema_fast[i])
    es_i = _safe_float(ema_slow[i])
    rsi_i = _safe_float(rsi[i])
    atr_i = _safe_float(atr[i])
    vma_i = _safe_float(volume_ma[i])
    h_prev = _safe_float(high[i - 1])
    l_prev = _safe_float(low[i - 1])

    if None in (c_i, h_i, l_i, v_i, ef_i, es_i, rsi_i, atr_i, vma_i, h_prev, l_prev):
        return None
    # After the None check above, every var is float — re-tag for mypy.
    c_i = float(c_i)
    h_i = float(h_i)
    l_i = float(l_i)
    v_i = float(v_i)
    ef_i = float(ef_i)
    es_i = float(es_i)
    rsi_i = float(rsi_i)
    atr_i = float(atr_i)
    vma_i = float(vma_i)
    h_prev = float(h_prev)
    l_prev = float(l_prev)

    indicators_snapshot: dict = {
        "ema_fast": ef_i,
        "ema_slow": es_i,
        "rsi": rsi_i,
        "atr": atr_i,
        "volume_ma": vma_i,
        "funding_rate_8h": funding_rate_8h,
        "close": c_i,
        "daily_ema_fast": daily_ema_fast,
        "daily_ema_slow": daily_ema_slow,
    }

    # Tight breakout filter: previous N bars all had high <= each bar's own
    # EMA_20 (long) or low >= each bar's own EMA_20 (short).
    prev_long_consol = True
    prev_short_consol = True
    for k in range(1, params.prev_breakout_bars + 1):
        h_k = _safe_float(high[i - k])
        l_k = _safe_float(low[i - k])
        ef_k = _safe_float(ema_fast[i - k])
        if h_k is None or l_k is None or ef_k is None:
            return None
        if h_k > ef_k:
            prev_long_consol = False
        if l_k < ef_k:
            prev_short_consol = False
        if not prev_long_consol and not prev_short_consol:
            break

    # ── Long entry ──────────────────────────────────────────────────────────
    long_ok = (
        ef_i > es_i
        and c_i > ef_i
        and prev_long_consol
        and h_i > ef_i
        and params.rsi_long_min < rsi_i < params.rsi_long_max
        and (funding_rate_8h is None or funding_rate_8h < params.max_long_funding_per_8h)
        and v_i > vma_i * params.volume_breakout_mult
        and daily_long_ok
    )
    if long_ok:
        entry = c_i
        stop = entry - params.atr_stop_mult * atr_i
        tp = entry + params.atr_tp_mult * atr_i
        if stop <= 0:
            return None  # degenerate; skip rather than emit nonsense
        stop_pct = (entry - stop) / entry
        tp_pct = (tp - entry) / entry
        return TrendEntry(
            side="long",
            entry_price=entry,
            stop_price=stop,
            tp_price=tp,
            suggested_stop_pct=stop_pct,
            suggested_tp_pct=tp_pct,
            confidence=_entry_confidence(rsi_i, ef_i, es_i, side="long"),
            indicators=indicators_snapshot,
        )

    # ── Short entry ─────────────────────────────────────────────────────────
    short_ok = (
        ef_i < es_i
        and c_i < ef_i
        and prev_short_consol
        and l_i < ef_i
        and params.rsi_short_min < rsi_i < params.rsi_short_max
        and (funding_rate_8h is None or funding_rate_8h > params.min_short_funding_per_8h)
        and v_i > vma_i * params.volume_breakout_mult
        and daily_short_ok
    )
    if short_ok:
        entry = c_i
        stop = entry + params.atr_stop_mult * atr_i
        tp = entry - params.atr_tp_mult * atr_i
        if tp <= 0:
            return None
        stop_pct = (stop - entry) / entry
        tp_pct = (entry - tp) / entry
        return TrendEntry(
            side="short",
            entry_price=entry,
            stop_price=stop,
            tp_price=tp,
            suggested_stop_pct=stop_pct,
            suggested_tp_pct=tp_pct,
            confidence=_entry_confidence(rsi_i, ef_i, es_i, side="short"),
            indicators=indicators_snapshot,
        )

    return None


def _entry_confidence(rsi_v: float, ema_fast_v: float, ema_slow_v: float, side: str) -> float:
    """A simple, monotonic confidence in [0.5, 0.95]. Tunable later.

    Inputs:
      - For long: higher confidence when RSI is closer to 65 and the EMA
        spread (`ema_fast - ema_slow`) is wider in the long direction.
      - For short: mirror.
    """
    spread_pct = (ema_fast_v - ema_slow_v) / max(abs(ema_slow_v), 1e-9)
    if side == "long":
        rsi_center = 65.0
        rsi_score = max(0.0, 1.0 - abs(rsi_v - rsi_center) / 25.0)
        trend_score = min(1.0, max(0.0, spread_pct * 50))
    else:
        rsi_center = 35.0
        rsi_score = max(0.0, 1.0 - abs(rsi_v - rsi_center) / 25.0)
        trend_score = min(1.0, max(0.0, -spread_pct * 50))
    raw = 0.5 + 0.45 * (0.5 * rsi_score + 0.5 * trend_score)
    return float(max(0.5, min(0.95, raw)))


# ── Exit-condition checker ──────────────────────────────────────────────────


@dataclass(frozen=True)
class ExitDecision:
    reason: Literal[
        "stop", "tp", "trailing_stop", "time_stop", "regime_stop"
    ]
    exit_price: float


def check_exit(
    *,
    side: Literal["long", "short"],
    entry_price: float,
    stop_price: float,
    tp_price: float,
    bar_high: float,
    bar_low: float,
    bar_close: float,
) -> ExitDecision | None:
    """Evaluate stop/TP touches against a single bar's high/low.

    Conservative tie-break: if a bar's range straddles both stop and TP we
    assume stop fires first (worst case for the trader). This matches the
    "no looking inside the bar" backtest convention.
    """
    if side == "long":
        if bar_low <= stop_price:
            return ExitDecision(reason="stop", exit_price=stop_price)
        if bar_high >= tp_price:
            return ExitDecision(reason="tp", exit_price=tp_price)
    else:  # short
        if bar_high >= stop_price:
            return ExitDecision(reason="stop", exit_price=stop_price)
        if bar_low <= tp_price:
            return ExitDecision(reason="tp", exit_price=tp_price)
    return None


def trailing_stop_price(
    *,
    side: Literal["long", "short"],
    entry_price: float,
    current_stop: float,
    bar_close: float,
    atr_15m: float,
    atr_mult: float = 1.5,
    activate_at_atr_mult: float = 1.5,
) -> float:
    """Compute updated stop price for the trailing-stop logic.

    Rule (docs/02-strategies.md): once price has moved `activate_at_atr_mult x
    ATR` in our favour, replace the fixed stop with a trailing stop at
    `atr_mult x ATR` distance, monotonically tightening.

    Returns the new stop price (may equal the old stop if no improvement).
    """
    move = bar_close - entry_price if side == "long" else entry_price - bar_close
    if move < activate_at_atr_mult * atr_15m:
        return current_stop
    if side == "long":
        candidate = bar_close - atr_mult * atr_15m
        return max(current_stop, candidate)
    else:
        candidate = bar_close + atr_mult * atr_15m
        return min(current_stop, candidate)


def regime_flipped(
    *,
    side: Literal["long", "short"],
    ema_fast_v: float,
    ema_slow_v: float,
) -> bool:
    """Regime stop: EMA_fast crossing back through EMA_slow against us."""
    if side == "long":
        return ema_fast_v < ema_slow_v
    return ema_fast_v > ema_slow_v

"""Faithful backtest simulator for the trend strategy.

Granularity per docs/02-strategies.md:
- Entry decisions on **4h close**, filled at the next 4h bar's **open** ±
  slippage (no lookahead).
- Exits walked on **15m close**: stop/TP touch checked against bar high/low
  (worst-case tie-break), trailing stop updated using 15m ATR, time stop at
  48h, regime stop on 4h close (re-checked when 15m bar aligns with 4h close).
- 0.05% slippage applied at both entry and exit by default.

Risk constraints (docs/03-rules.md): max 3 concurrent perp positions, max 10x
leverage (position is shrunk if not), 1% equity risk per trade, 6h per-symbol
cooldown after close.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Literal

import numpy as np
import pandas as pd

from thabrew.strategies.indicators import atr as atr_fn
from thabrew.strategies.indicators import ema, rsi, sma
from thabrew.strategies.trend_rules import (
    TrendParams,
    check_exit,
    evaluate_trend_entry,
    regime_flipped,
    trailing_stop_price,
)

# ────────────────────────────────────────────────────────────────────────────
# Parameters and result types
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class BacktestParams:
    initial_equity: float = 1000.0
    risk_per_trade: float = 0.01
    max_concurrent_positions: int = 3
    max_leverage: float = 10.0
    cooldown_hours: float = 6.0
    slippage_pct: float = 0.0005
    time_stop_hours: float = 48.0
    trailing_atr_mult: float = 1.5
    trailing_activate_atr_mult: float = 1.5
    trend_params: TrendParams = field(default_factory=TrendParams)


@dataclass
class BacktestTrade:
    symbol: str
    venue: str
    side: Literal["long", "short"]
    entry_time: datetime
    entry_price: float        # incl. slippage
    exit_time: datetime
    exit_price: float         # incl. slippage
    quantity: float           # base units
    notional_at_entry: float  # quote (USD) — quantity x entry_price
    leverage: float
    pnl: float                # quote (USD), net of nothing (no fees modelled yet beyond slippage)
    pnl_pct_of_equity: float
    exit_reason: Literal[
        "stop", "tp", "trailing_stop", "time_stop", "regime_stop"
    ]
    confidence: float
    indicators_at_entry: dict


@dataclass
class BacktestResult:
    trades: list[BacktestTrade]
    equity_curve: pd.Series   # tz-aware index, float values
    params: BacktestParams
    start: datetime
    end: datetime


# ────────────────────────────────────────────────────────────────────────────
# Internal state
# ────────────────────────────────────────────────────────────────────────────


@dataclass
class _OpenPosition:
    symbol: str
    side: Literal["long", "short"]
    entry_time: datetime
    entry_price: float
    quantity: float
    leverage: float
    stop_price: float          # current stop (may have been trailed)
    initial_stop_price: float  # snapshot at fill time
    tp_price: float
    confidence: float
    indicators_at_entry: dict
    stop_has_been_trailed: bool = False


@dataclass
class _SymbolData:
    symbol: str
    df_4h: pd.DataFrame
    df_15m: pd.DataFrame
    ema_fast: np.ndarray
    ema_slow: np.ndarray
    rsi_arr: np.ndarray
    atr_4h: np.ndarray
    vol_ma: np.ndarray
    atr_15m: np.ndarray
    funding_lookup: pd.Series | None  # indexed by timestamp, interpolated lookup
    # Daily regime data (rule 7). When None the engine has forced
    # `use_daily_regime_filter=False` on the effective trend_params.
    daily_index: pd.DatetimeIndex | None
    daily_ema_fast: np.ndarray | None
    daily_ema_slow: np.ndarray | None


# Event kinds. Sort key tuple: (timestamp, kind_order, symbol).
# `kind_order` ensures, when both event types share a timestamp (the 4h
# boundary), the 15m exit check fires before the 4h entry evaluation.
_KIND_15M_CLOSE = 0
_KIND_4H_CLOSE = 1


# ────────────────────────────────────────────────────────────────────────────
# Public entry point
# ────────────────────────────────────────────────────────────────────────────


def run_backtest(
    *,
    candles_4h: dict[str, pd.DataFrame],
    candles_15m: dict[str, pd.DataFrame],
    venue: str,
    funding: dict[str, pd.Series] | None = None,
    candles_1d: dict[str, pd.DataFrame] | None = None,
    params: BacktestParams | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
) -> BacktestResult:
    """Run the trend strategy across a set of symbols.

    Args:
      candles_4h: per-symbol DataFrames with columns open/high/low/close/volume,
        tz-aware DatetimeIndex (UTC), monotonic ascending.
      candles_15m: same shape but at 15-minute resolution.
      venue: venue label propagated onto each trade.
      funding: per-symbol Series of 8h-equivalent funding rates indexed by
        timestamp. If None, the funding gate in entry rules is skipped.
      candles_1d: per-symbol daily candles for the rule-7 regime filter.
        If None and `params.trend_params.use_daily_regime_filter` is True,
        the engine forces the filter off for this run (with a warning) so
        the simulation can proceed; pass daily candles to keep the filter
        active.
      params: backtest parameters.
      start / end: optional inclusive window. If None, span the full data.
    """
    p = params or BacktestParams()
    # If the regime filter is requested but no daily candles are supplied,
    # disable the filter on the effective params (safer than silently
    # rejecting every signal).
    effective_trend_params = p.trend_params
    if effective_trend_params.use_daily_regime_filter and not candles_1d:
        effective_trend_params = replace(
            effective_trend_params, use_daily_regime_filter=False
        )
        p = replace(p, trend_params=effective_trend_params)

    symbols = sorted(set(candles_4h) & set(candles_15m))
    if not symbols:
        return BacktestResult(
            trades=[],
            equity_curve=pd.Series(dtype=float),
            params=p,
            start=start or datetime.now(UTC),
            end=end or datetime.now(UTC),
        )

    # Pre-compute indicators per symbol, restricted to the optional window.
    # Daily EMAs (when supplied) are computed on the FULL daily series — no
    # window slicing — so the regime filter at the first 4h bar of the
    # window can still see backwards-extending history. We then index into
    # the daily arrays using the daily timestamp index.
    data: dict[str, _SymbolData] = {}
    for sym in symbols:
        df4 = _slice_window(candles_4h[sym], start, end)
        df15 = _slice_window(candles_15m[sym], start, end)
        if len(df4) < max(p.trend_params.ema_slow, p.trend_params.volume_ma_length) + 2:
            continue
        if len(df15) < p.trend_params.atr_length + 2:
            continue

        daily_index = None
        daily_ema_fast_arr = None
        daily_ema_slow_arr = None
        if candles_1d and sym in candles_1d:
            df1d = candles_1d[sym]
            if len(df1d) >= p.trend_params.daily_ema_slow_length + 2:
                daily_index = df1d.index
                daily_ema_fast_arr = ema(
                    df1d["close"].to_numpy(), p.trend_params.daily_ema_fast_length
                )
                daily_ema_slow_arr = ema(
                    df1d["close"].to_numpy(), p.trend_params.daily_ema_slow_length
                )

        data[sym] = _SymbolData(
            symbol=sym,
            df_4h=df4,
            df_15m=df15,
            ema_fast=ema(df4["close"].to_numpy(), p.trend_params.ema_fast),
            ema_slow=ema(df4["close"].to_numpy(), p.trend_params.ema_slow),
            rsi_arr=rsi(df4["close"].to_numpy(), p.trend_params.rsi_length),
            atr_4h=atr_fn(
                df4["high"].to_numpy(),
                df4["low"].to_numpy(),
                df4["close"].to_numpy(),
                p.trend_params.atr_length,
            ),
            vol_ma=sma(df4["volume"].to_numpy(), p.trend_params.volume_ma_length),
            atr_15m=atr_fn(
                df15["high"].to_numpy(),
                df15["low"].to_numpy(),
                df15["close"].to_numpy(),
                p.trend_params.atr_length,
            ),
            funding_lookup=(
                funding[sym] if funding and sym in funding else None
            ),
            daily_index=daily_index,
            daily_ema_fast=daily_ema_fast_arr,
            daily_ema_slow=daily_ema_slow_arr,
        )
    if not data:
        return BacktestResult(
            trades=[], equity_curve=pd.Series(dtype=float), params=p,
            start=start or datetime.now(UTC),
            end=end or datetime.now(UTC),
        )

    return _simulate(data=data, venue=venue, params=p, start=start, end=end)


# ────────────────────────────────────────────────────────────────────────────
# Simulation core
# ────────────────────────────────────────────────────────────────────────────


def _simulate(
    *,
    data: dict[str, _SymbolData],
    venue: str,
    params: BacktestParams,
    start: datetime | None,
    end: datetime | None,
) -> BacktestResult:
    # Build event heap. Each event: (timestamp_ns, kind, symbol, index).
    events: list[tuple[int, int, str, int]] = []
    for sym, sd in data.items():
        for idx, ts in enumerate(sd.df_4h.index):
            events.append((ts.value, _KIND_4H_CLOSE, sym, idx))
        for idx, ts in enumerate(sd.df_15m.index):
            events.append((ts.value, _KIND_15M_CLOSE, sym, idx))
    heapq.heapify(events)

    equity = params.initial_equity
    trades: list[BacktestTrade] = []
    open_positions: dict[str, _OpenPosition] = {}
    cooldown_until: dict[str, datetime] = {}
    equity_curve_index: list[pd.Timestamp] = []
    equity_curve_values: list[float] = []
    # Pending entries scheduled to fill at the NEXT 4h bar's open. Keyed by
    # symbol; cleared when the next 4h bar arrives or when the position is
    # opened (whichever comes first).
    pending_entries: dict[str, _PendingEntry] = {}

    first_ts: pd.Timestamp | None = None
    last_ts: pd.Timestamp | None = None

    while events:
        ts_ns, kind, sym, idx = heapq.heappop(events)
        ts = pd.Timestamp(ts_ns, tz="UTC")
        sd = data[sym]

        if first_ts is None:
            first_ts = ts
        last_ts = ts

        # ── 15m close: walk open positions for exits ────────────────────────
        if kind == _KIND_15M_CLOSE:
            pos = open_positions.get(sym)
            if pos is None:
                continue

            bar = sd.df_15m.iloc[idx]
            bar_high = float(bar["high"])
            bar_low = float(bar["low"])
            bar_close = float(bar["close"])
            atr_v = float(sd.atr_15m[idx]) if not np.isnan(sd.atr_15m[idx]) else None

            # 1. Stop / TP touched in this bar?
            exit_decision = check_exit(
                side=pos.side,
                entry_price=pos.entry_price,
                stop_price=pos.stop_price,
                tp_price=pos.tp_price,
                bar_high=bar_high,
                bar_low=bar_low,
                bar_close=bar_close,
            )
            if exit_decision is not None:
                # Re-label "stop" as "trailing_stop" if the stop has been
                # tightened from its initial level.
                exit_reason = exit_decision.reason
                if exit_reason == "stop" and pos.stop_has_been_trailed:
                    exit_reason = "trailing_stop"
                _close_position(
                    trades=trades,
                    pos=pos,
                    exit_time=ts.to_pydatetime(),
                    raw_exit_price=exit_decision.exit_price,
                    exit_reason=exit_reason,
                    slippage_pct=params.slippage_pct,
                    initial_equity=params.initial_equity,
                    venue=venue,
                )
                equity += trades[-1].pnl
                cooldown_until[sym] = ts.to_pydatetime() + timedelta(hours=params.cooldown_hours)
                del open_positions[sym]
                equity_curve_index.append(ts)
                equity_curve_values.append(equity)
                continue

            # 2. Trailing stop tightening.
            if atr_v is not None and atr_v > 0:
                new_stop = trailing_stop_price(
                    side=pos.side,
                    entry_price=pos.entry_price,
                    current_stop=pos.stop_price,
                    bar_close=bar_close,
                    atr_15m=atr_v,
                    atr_mult=params.trailing_atr_mult,
                    activate_at_atr_mult=params.trailing_activate_atr_mult,
                )
                if new_stop != pos.stop_price:
                    pos.stop_has_been_trailed = True
                pos.stop_price = new_stop

            # 3. Time stop: if 48h elapsed and unrealised pnl < 0, close at bar close.
            held = ts.to_pydatetime() - pos.entry_time
            if held >= timedelta(hours=params.time_stop_hours):
                unrealised = _unrealised_pnl(pos, bar_close)
                if unrealised < 0:
                    _close_position(
                        trades=trades,
                        pos=pos,
                        exit_time=ts.to_pydatetime(),
                        raw_exit_price=bar_close,
                        exit_reason="time_stop",
                        slippage_pct=params.slippage_pct,
                        initial_equity=params.initial_equity,
                        venue=venue,
                    )
                    equity += trades[-1].pnl
                    cooldown_until[sym] = ts.to_pydatetime() + timedelta(hours=params.cooldown_hours)
                    del open_positions[sym]
                    equity_curve_index.append(ts)
                    equity_curve_values.append(equity)
                    continue

            # 4. Regime stop: only checked when this 15m bar coincides with
            # a 4h boundary, so we can read EMAs at the matching 4h index.
            if _is_4h_boundary(ts):
                idx_4h = sd.df_4h.index.get_indexer([ts], method="pad")[0]
                if (
                    idx_4h >= 0
                    and not np.isnan(sd.ema_fast[idx_4h])
                    and not np.isnan(sd.ema_slow[idx_4h])
                    and regime_flipped(
                        side=pos.side,
                        ema_fast_v=float(sd.ema_fast[idx_4h]),
                        ema_slow_v=float(sd.ema_slow[idx_4h]),
                    )
                ):
                        _close_position(
                            trades=trades,
                            pos=pos,
                            exit_time=ts.to_pydatetime(),
                            raw_exit_price=bar_close,
                            exit_reason="regime_stop",
                            slippage_pct=params.slippage_pct,
                            initial_equity=params.initial_equity,
                            venue=venue,
                        )
                        equity += trades[-1].pnl
                        cooldown_until[sym] = ts.to_pydatetime() + timedelta(hours=params.cooldown_hours)
                        del open_positions[sym]
                        equity_curve_index.append(ts)
                        equity_curve_values.append(equity)
                        continue
            continue  # end 15m handler

        # ── 4h close: fill any pending entry on this symbol, then evaluate
        #             a fresh entry if room ─────────────────────────────────
        # Step A: fill pending entry that was scheduled at the prior bar.
        pe = pending_entries.pop(sym, None)
        if pe is not None and pe.fill_at_ts <= ts and sym not in open_positions:
            bar = sd.df_4h.iloc[idx]
            open_price = float(bar["open"])
            # Concurrency + cooldown re-checked at fill time.
            if (
                len(open_positions) < params.max_concurrent_positions
                and ts.to_pydatetime() >= cooldown_until.get(sym, datetime.min.replace(tzinfo=UTC))
            ):
                pos = _build_position_from_entry(
                    sym=sym,
                    pe=pe,
                    fill_open_price=open_price,
                    equity_at_fill=equity,
                    params=params,
                    entry_ts=ts.to_pydatetime(),
                )
                if pos is not None:
                    open_positions[sym] = pos

        # Step B: evaluate entry on this bar's close. Schedule for next 4h open.
        if sym not in open_positions and idx >= 1 and idx < len(sd.df_4h) - 1:
            if ts.to_pydatetime() < cooldown_until.get(sym, datetime.min.replace(tzinfo=UTC)):
                continue
            if len(open_positions) >= params.max_concurrent_positions:
                continue

            funding_v = _funding_at(sd, ts)
            daily_ef, daily_es = _daily_emas_at(sd, ts)
            entry = evaluate_trend_entry(
                close=sd.df_4h["close"].to_numpy(),
                high=sd.df_4h["high"].to_numpy(),
                low=sd.df_4h["low"].to_numpy(),
                volume=sd.df_4h["volume"].to_numpy(),
                ema_fast=sd.ema_fast,
                ema_slow=sd.ema_slow,
                rsi=sd.rsi_arr,
                atr=sd.atr_4h,
                volume_ma=sd.vol_ma,
                funding_rate_8h=funding_v,
                daily_ema_fast=daily_ef,
                daily_ema_slow=daily_es,
                params=params.trend_params,
                i=idx,
            )
            if entry is not None:
                next_ts = sd.df_4h.index[idx + 1]
                pending_entries[sym] = _PendingEntry(
                    fill_at_ts=next_ts,
                    side=entry.side,
                    suggested_stop_pct=entry.suggested_stop_pct,
                    suggested_tp_pct=entry.suggested_tp_pct,
                    confidence=entry.confidence,
                    indicators=entry.indicators,
                )

    if first_ts is None or last_ts is None:
        first_ts = pd.Timestamp(start or datetime.now(UTC))
        last_ts = pd.Timestamp(end or datetime.now(UTC))

    # Ensure equity curve has at least the start and end points.
    if not equity_curve_index or equity_curve_index[0] != first_ts:
        equity_curve_index.insert(0, first_ts)
        equity_curve_values.insert(0, params.initial_equity)
    if equity_curve_index[-1] != last_ts:
        equity_curve_index.append(last_ts)
        equity_curve_values.append(equity)

    eq_curve = pd.Series(
        equity_curve_values, index=pd.DatetimeIndex(equity_curve_index, tz="UTC")
    )
    return BacktestResult(
        trades=trades,
        equity_curve=eq_curve,
        params=params,
        start=first_ts.to_pydatetime(),
        end=last_ts.to_pydatetime(),
    )


# ────────────────────────────────────────────────────────────────────────────
# Helpers
# ────────────────────────────────────────────────────────────────────────────


@dataclass
class _PendingEntry:
    fill_at_ts: pd.Timestamp
    side: Literal["long", "short"]
    suggested_stop_pct: float
    suggested_tp_pct: float
    confidence: float
    indicators: dict


def _to_utc_ts(dt: datetime) -> pd.Timestamp:
    ts = pd.Timestamp(dt)
    if ts.tzinfo is None:
        return ts.tz_localize("UTC")
    return ts.tz_convert("UTC")


def _slice_window(
    df: pd.DataFrame, start: datetime | None, end: datetime | None
) -> pd.DataFrame:
    if start is None and end is None:
        return df
    mask = pd.Series(True, index=df.index)
    if start is not None:
        mask &= df.index >= _to_utc_ts(start)
    if end is not None:
        mask &= df.index <= _to_utc_ts(end)
    return df.loc[mask]


def _funding_at(sd: _SymbolData, ts: pd.Timestamp) -> float | None:
    if sd.funding_lookup is None or sd.funding_lookup.empty:
        return None
    # Find the most recent funding rate at or before `ts`.
    idx = sd.funding_lookup.index.get_indexer([ts], method="pad")[0]
    if idx < 0:
        return None
    return float(sd.funding_lookup.iloc[idx])


def _daily_emas_at(
    sd: _SymbolData, ts: pd.Timestamp
) -> tuple[float | None, float | None]:
    """Look up the most recent daily EMA values at or before timestamp `ts`.

    Returns (None, None) when daily data isn't available for the symbol or
    when `ts` precedes the seeded portion of the daily EMAs.
    """
    if (
        sd.daily_index is None
        or sd.daily_ema_fast is None
        or sd.daily_ema_slow is None
        or len(sd.daily_index) == 0
    ):
        return None, None
    idx = sd.daily_index.get_indexer([ts], method="pad")[0]
    if idx < 0:
        return None, None
    ef = float(sd.daily_ema_fast[idx]) if not np.isnan(sd.daily_ema_fast[idx]) else None
    es = float(sd.daily_ema_slow[idx]) if not np.isnan(sd.daily_ema_slow[idx]) else None
    if ef is None or es is None:
        return None, None
    return ef, es


def _is_4h_boundary(ts: pd.Timestamp) -> bool:
    return ts.minute == 0 and ts.hour % 4 == 0


def _build_position_from_entry(
    *,
    sym: str,
    pe: _PendingEntry,
    fill_open_price: float,
    equity_at_fill: float,
    params: BacktestParams,
    entry_ts: datetime,
) -> _OpenPosition | None:
    """Apply slippage, size the position per docs/03-risk-rules.md sizing
    rules, and construct the position state."""
    slip = 1 + params.slippage_pct if pe.side == "long" else 1 - params.slippage_pct
    entry_price = fill_open_price * slip
    if entry_price <= 0:
        return None

    if pe.side == "long":
        stop_price = entry_price * (1 - pe.suggested_stop_pct)
        tp_price = entry_price * (1 + pe.suggested_tp_pct)
    else:
        stop_price = entry_price * (1 + pe.suggested_stop_pct)
        tp_price = entry_price * (1 - pe.suggested_tp_pct)

    stop_distance = abs(entry_price - stop_price)
    if stop_distance == 0:
        return None
    risk_dollars = equity_at_fill * params.risk_per_trade
    quantity = risk_dollars / stop_distance
    notional = quantity * entry_price
    required_lev = notional / equity_at_fill
    if required_lev > params.max_leverage:
        # Shrink the position rather than raising leverage.
        quantity = (equity_at_fill * params.max_leverage) / entry_price
        notional = quantity * entry_price
        required_lev = params.max_leverage
    if quantity <= 0 or notional <= 0:
        return None

    return _OpenPosition(
        symbol=sym,
        side=pe.side,
        entry_time=entry_ts,
        entry_price=entry_price,
        quantity=quantity,
        leverage=required_lev,
        stop_price=stop_price,
        initial_stop_price=stop_price,
        tp_price=tp_price,
        confidence=pe.confidence,
        indicators_at_entry=pe.indicators,
    )


def _unrealised_pnl(pos: _OpenPosition, mark_price: float) -> float:
    if pos.side == "long":
        return (mark_price - pos.entry_price) * pos.quantity
    return (pos.entry_price - mark_price) * pos.quantity


def _close_position(
    *,
    trades: list[BacktestTrade],
    pos: _OpenPosition,
    exit_time: datetime,
    raw_exit_price: float,
    exit_reason: Literal["stop", "tp", "trailing_stop", "time_stop", "regime_stop"],
    slippage_pct: float,
    initial_equity: float,
    venue: str,
) -> None:
    slip = 1 - slippage_pct if pos.side == "long" else 1 + slippage_pct
    exit_price = raw_exit_price * slip
    if pos.side == "long":
        pnl = (exit_price - pos.entry_price) * pos.quantity
    else:
        pnl = (pos.entry_price - exit_price) * pos.quantity
    trades.append(
        BacktestTrade(
            symbol=pos.symbol,
            venue=venue,
            side=pos.side,
            entry_time=pos.entry_time,
            entry_price=pos.entry_price,
            exit_time=exit_time,
            exit_price=exit_price,
            quantity=pos.quantity,
            notional_at_entry=pos.quantity * pos.entry_price,
            leverage=pos.leverage,
            pnl=pnl,
            pnl_pct_of_equity=pnl / initial_equity if initial_equity > 0 else 0.0,
            exit_reason=exit_reason,
            confidence=pos.confidence,
            indicators_at_entry=pos.indicators_at_entry,
        )
    )

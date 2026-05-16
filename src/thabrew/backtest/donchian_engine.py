"""Donchian-trend backtest simulator (Strategy 1, Variant D).

Spec: docs/02-strategies.md → "Strategy 1 — Donchian Trend-Following Bot".

Parallels `engine.py` (which simulates Strategy 1a-DEFERRED). Key
differences:
  - Entry: Donchian breakout on 4h close (with daily regime + volume + funding gates).
  - Initial stop: 2xATR (same).
  - **No take-profit.** Trends run; chandelier handles upside.
  - **Chandelier trailing stop:** highest_high_since_entry - 3xATR_4h.
    Updated on each 4h close (not 15m — Donchian's slower cadence).
  - Regime stop: daily EMA50 cross.
  - Time stop: 14 days.

The 15m loop is kept for stop-touch resolution within each 4h interval
so we have realistic execution prices, but trailing/regime/time stops
all update on 4h closes only.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal

import numpy as np
import pandas as pd

from thabrew.backtest.engine import (
    BacktestResult,
    BacktestTrade,
    _close_position,
    _to_utc_ts,
    _unrealised_pnl,
)
from thabrew.backtest.engine import (
    _slice_window as _engine_slice_window,
)
from thabrew.strategies.donchian_rules import (
    DonchianParams,
    chandelier_stop_price,
    donchian_high,
    donchian_low,
    evaluate_donchian_entry,
    regime_violated_daily,
)
from thabrew.strategies.indicators import atr as atr_fn
from thabrew.strategies.indicators import ema, sma

# ────────────────────────────────────────────────────────────────────────────
# Parameters
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class DonchianBacktestParams:
    initial_equity: float = 1000.0
    risk_per_trade: float = 0.01
    max_concurrent_positions: int = 3
    max_leverage: float = 10.0
    slippage_pct: float = 0.0005
    donchian_params: DonchianParams = field(default_factory=DonchianParams)


# ────────────────────────────────────────────────────────────────────────────
# Internal state
# ────────────────────────────────────────────────────────────────────────────


@dataclass
class _DonchianOpenPosition:
    symbol: str
    side: Literal["long", "short"]
    entry_time: datetime
    entry_price: float
    quantity: float
    leverage: float
    initial_stop_price: float
    stop_price: float
    highest_high_since_entry: float
    lowest_low_since_entry: float
    confidence: float
    indicators_at_entry: dict


@dataclass
class _PendingEntry:
    fill_at_ts: pd.Timestamp
    side: Literal["long", "short"]
    suggested_stop_pct: float
    confidence: float
    indicators: dict


@dataclass
class _SymbolData:
    symbol: str
    df_4h: pd.DataFrame
    df_15m: pd.DataFrame
    donch_high: np.ndarray
    donch_low: np.ndarray
    atr_4h: np.ndarray
    vol_ma: np.ndarray
    funding_lookup: pd.Series | None
    daily_index: pd.DatetimeIndex | None
    daily_ema_fast: np.ndarray | None
    daily_ema_slow: np.ndarray | None


_KIND_15M_CLOSE = 0
_KIND_4H_CLOSE = 1


# ────────────────────────────────────────────────────────────────────────────
# Public entry point
# ────────────────────────────────────────────────────────────────────────────


def run_donchian_backtest(
    *,
    candles_4h: dict[str, pd.DataFrame],
    candles_15m: dict[str, pd.DataFrame],
    candles_1d: dict[str, pd.DataFrame] | None = None,
    venue: str,
    funding: dict[str, pd.Series] | None = None,
    params: DonchianBacktestParams | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
) -> BacktestResult:
    p = params or DonchianBacktestParams()
    symbols = sorted(set(candles_4h) & set(candles_15m))
    if not symbols:
        return BacktestResult(
            trades=[], equity_curve=pd.Series(dtype=float),
            params=p,  # type: ignore[arg-type]
            start=start or datetime.now(UTC),
            end=end or datetime.now(UTC),
        )

    dp = p.donchian_params
    data: dict[str, _SymbolData] = {}
    for sym in symbols:
        df4 = _engine_slice_window(candles_4h[sym], start, end)
        df15 = _engine_slice_window(candles_15m[sym], start, end)
        if len(df4) < dp.donchian_lookback + dp.atr_length + 2:
            continue
        if len(df15) < dp.atr_length + 2:
            continue

        daily_index = None
        daily_ema_fast_arr = None
        daily_ema_slow_arr = None
        if candles_1d and sym in candles_1d:
            df1d = candles_1d[sym]
            if len(df1d) >= dp.daily_ema_slow_length + 2:
                daily_index = df1d.index
                daily_ema_fast_arr = ema(df1d["close"].to_numpy(), dp.daily_ema_fast_length)
                daily_ema_slow_arr = ema(df1d["close"].to_numpy(), dp.daily_ema_slow_length)

        data[sym] = _SymbolData(
            symbol=sym,
            df_4h=df4,
            df_15m=df15,
            donch_high=donchian_high(df4["close"].to_numpy(), dp.donchian_lookback),
            donch_low=donchian_low(df4["close"].to_numpy(), dp.donchian_lookback),
            atr_4h=atr_fn(
                df4["high"].to_numpy(), df4["low"].to_numpy(),
                df4["close"].to_numpy(), dp.atr_length,
            ),
            vol_ma=sma(df4["volume"].to_numpy(), dp.volume_ma_length),
            funding_lookup=(funding[sym] if funding and sym in funding else None),
            daily_index=daily_index,
            daily_ema_fast=daily_ema_fast_arr,
            daily_ema_slow=daily_ema_slow_arr,
        )

    if not data:
        return BacktestResult(
            trades=[], equity_curve=pd.Series(dtype=float),
            params=p,  # type: ignore[arg-type]
            start=start or datetime.now(UTC),
            end=end or datetime.now(UTC),
        )

    return _simulate(data=data, venue=venue, params=p, start=start, end=end)


# ────────────────────────────────────────────────────────────────────────────
# Simulation
# ────────────────────────────────────────────────────────────────────────────


def _simulate(
    *,
    data: dict[str, _SymbolData],
    venue: str,
    params: DonchianBacktestParams,
    start: datetime | None,
    end: datetime | None,
) -> BacktestResult:
    dp = params.donchian_params
    time_stop_hours = dp.time_stop_days * 24.0
    cooldown_hours = dp.cooldown_hours

    events: list[tuple[int, int, str, int]] = []
    for sym, sd in data.items():
        for idx, ts in enumerate(sd.df_4h.index):
            events.append((ts.value, _KIND_4H_CLOSE, sym, idx))
        for idx, ts in enumerate(sd.df_15m.index):
            events.append((ts.value, _KIND_15M_CLOSE, sym, idx))
    heapq.heapify(events)

    equity = params.initial_equity
    trades: list[BacktestTrade] = []
    open_positions: dict[str, _DonchianOpenPosition] = {}
    cooldown_until: dict[str, datetime] = {}
    equity_curve_index: list[pd.Timestamp] = []
    equity_curve_values: list[float] = []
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

        # ── 15m close: just check if current stop was breached ─────────
        if kind == _KIND_15M_CLOSE:
            pos = open_positions.get(sym)
            if pos is None:
                continue
            bar = sd.df_15m.iloc[idx]
            bar_high = float(bar["high"])
            bar_low = float(bar["low"])

            # Stop touch?
            if pos.side == "long":
                if bar_low <= pos.stop_price:
                    reason: Literal[
                        "stop", "tp", "trailing_stop", "time_stop", "regime_stop"
                    ] = (
                        "trailing_stop"
                        if pos.stop_price > pos.initial_stop_price
                        else "stop"
                    )
                    _close_position_donchian(
                        trades=trades, pos=pos, exit_time=ts.to_pydatetime(),
                        raw_exit_price=pos.stop_price, exit_reason=reason,
                        slippage_pct=params.slippage_pct,
                        initial_equity=params.initial_equity, venue=venue,
                    )
                    equity += trades[-1].pnl
                    cooldown_until[sym] = ts.to_pydatetime() + timedelta(hours=cooldown_hours)
                    del open_positions[sym]
                    equity_curve_index.append(ts)
                    equity_curve_values.append(equity)
                    continue
            else:  # short
                if bar_high >= pos.stop_price:
                    reason = (
                        "trailing_stop"
                        if pos.stop_price < pos.initial_stop_price
                        else "stop"
                    )
                    _close_position_donchian(
                        trades=trades, pos=pos, exit_time=ts.to_pydatetime(),
                        raw_exit_price=pos.stop_price, exit_reason=reason,
                        slippage_pct=params.slippage_pct,
                        initial_equity=params.initial_equity, venue=venue,
                    )
                    equity += trades[-1].pnl
                    cooldown_until[sym] = ts.to_pydatetime() + timedelta(hours=cooldown_hours)
                    del open_positions[sym]
                    equity_curve_index.append(ts)
                    equity_curve_values.append(equity)
                    continue
            continue  # end 15m

        # ── 4h close ─────────────────────────────────────────────────────
        # A) Fill any pending entry queued at the prior 4h.
        pe = pending_entries.pop(sym, None)
        if pe is not None and pe.fill_at_ts <= ts and sym not in open_positions:
            bar = sd.df_4h.iloc[idx]
            open_price = float(bar["open"])
            if (
                len(open_positions) < params.max_concurrent_positions
                and ts.to_pydatetime() >= cooldown_until.get(sym, datetime.min.replace(tzinfo=UTC))
            ):
                new_pos = _build_donchian_position(
                    sym=sym, pe=pe, fill_open_price=open_price,
                    equity_at_fill=equity, params=params, entry_ts=ts.to_pydatetime(),
                    bar_high=float(bar["high"]), bar_low=float(bar["low"]),
                )
                if new_pos is not None:
                    open_positions[sym] = new_pos

        # B) Update existing position state on this 4h bar (chandelier,
        #    regime exit, time stop). Skip if a position just opened — its
        #    high/low have been seeded with the entry bar's high/low.
        pos = open_positions.get(sym)
        if pos is not None:
            bar = sd.df_4h.iloc[idx]
            bar_high = float(bar["high"])
            bar_low = float(bar["low"])
            bar_close = float(bar["close"])
            atr_v = (
                float(sd.atr_4h[idx])
                if idx < len(sd.atr_4h) and not np.isnan(sd.atr_4h[idx])
                else None
            )

            # Update peak/trough since entry.
            if bar_high > pos.highest_high_since_entry:
                pos.highest_high_since_entry = bar_high
            if bar_low < pos.lowest_low_since_entry:
                pos.lowest_low_since_entry = bar_low

            # Chandelier update.
            if atr_v is not None and atr_v > 0:
                pos.stop_price = chandelier_stop_price(
                    side=pos.side,
                    highest_high_since_entry=pos.highest_high_since_entry,
                    lowest_low_since_entry=pos.lowest_low_since_entry,
                    current_stop=pos.stop_price,
                    atr_4h=atr_v,
                    atr_mult=dp.chandelier_atr_mult,
                )

            # Regime stop.
            daily_ef, daily_es = _daily_emas_at(sd, ts)
            if regime_violated_daily(
                side=pos.side, daily_ema_fast=daily_ef, daily_ema_slow=daily_es,
            ):
                _close_position_donchian(
                    trades=trades, pos=pos, exit_time=ts.to_pydatetime(),
                    raw_exit_price=bar_close, exit_reason="regime_stop",
                    slippage_pct=params.slippage_pct,
                    initial_equity=params.initial_equity, venue=venue,
                )
                equity += trades[-1].pnl
                cooldown_until[sym] = ts.to_pydatetime() + timedelta(hours=cooldown_hours)
                del open_positions[sym]
                equity_curve_index.append(ts)
                equity_curve_values.append(equity)
                continue

            # Time stop (14 days from entry).
            held = ts.to_pydatetime() - pos.entry_time
            if held >= timedelta(hours=time_stop_hours):
                _close_position_donchian(
                    trades=trades, pos=pos, exit_time=ts.to_pydatetime(),
                    raw_exit_price=bar_close, exit_reason="time_stop",
                    slippage_pct=params.slippage_pct,
                    initial_equity=params.initial_equity, venue=venue,
                )
                equity += trades[-1].pnl
                cooldown_until[sym] = ts.to_pydatetime() + timedelta(hours=cooldown_hours)
                del open_positions[sym]
                equity_curve_index.append(ts)
                equity_curve_values.append(equity)
                continue

        # C) Evaluate a fresh entry. Schedule fill at NEXT 4h open.
        if sym not in open_positions and idx >= dp.donchian_lookback and idx < len(sd.df_4h) - 1:
            if ts.to_pydatetime() < cooldown_until.get(sym, datetime.min.replace(tzinfo=UTC)):
                continue
            if len(open_positions) >= params.max_concurrent_positions:
                continue
            funding_v = _funding_at(sd, ts)
            daily_ef, daily_es = _daily_emas_at(sd, ts)
            entry = evaluate_donchian_entry(
                close=sd.df_4h["close"].to_numpy(),
                volume=sd.df_4h["volume"].to_numpy(),
                donch_high=sd.donch_high,
                donch_low=sd.donch_low,
                atr=sd.atr_4h,
                volume_ma=sd.vol_ma,
                funding_rate_8h=funding_v,
                daily_ema_fast=daily_ef,
                daily_ema_slow=daily_es,
                params=dp,
                i=idx,
            )
            if entry is not None:
                next_ts = sd.df_4h.index[idx + 1]
                pending_entries[sym] = _PendingEntry(
                    fill_at_ts=next_ts,
                    side=entry.side,
                    suggested_stop_pct=entry.suggested_stop_pct,
                    confidence=entry.confidence,
                    indicators=entry.indicators,
                )

    if first_ts is None or last_ts is None:
        first_ts = pd.Timestamp(start or datetime.now(UTC))
        last_ts = pd.Timestamp(end or datetime.now(UTC))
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
        params=params,  # type: ignore[arg-type]
        start=first_ts.to_pydatetime(),
        end=last_ts.to_pydatetime(),
    )


# ────────────────────────────────────────────────────────────────────────────
# Helpers
# ────────────────────────────────────────────────────────────────────────────


def _funding_at(sd: _SymbolData, ts: pd.Timestamp) -> float | None:
    if sd.funding_lookup is None or sd.funding_lookup.empty:
        return None
    idx = sd.funding_lookup.index.get_indexer([ts], method="pad")[0]
    if idx < 0:
        return None
    return float(sd.funding_lookup.iloc[idx])


def _daily_emas_at(sd: _SymbolData, ts: pd.Timestamp) -> tuple[float | None, float | None]:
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


def _build_donchian_position(
    *,
    sym: str,
    pe: _PendingEntry,
    fill_open_price: float,
    equity_at_fill: float,
    params: DonchianBacktestParams,
    entry_ts: datetime,
    bar_high: float,
    bar_low: float,
) -> _DonchianOpenPosition | None:
    slip = 1 + params.slippage_pct if pe.side == "long" else 1 - params.slippage_pct
    entry_price = fill_open_price * slip
    if entry_price <= 0:
        return None

    if pe.side == "long":
        stop_price = entry_price * (1 - pe.suggested_stop_pct)
    else:
        stop_price = entry_price * (1 + pe.suggested_stop_pct)

    stop_distance = abs(entry_price - stop_price)
    if stop_distance == 0:
        return None
    risk_dollars = equity_at_fill * params.risk_per_trade
    quantity = risk_dollars / stop_distance
    notional = quantity * entry_price
    required_lev = notional / equity_at_fill
    if required_lev > params.max_leverage:
        quantity = (equity_at_fill * params.max_leverage) / entry_price
        notional = quantity * entry_price
        required_lev = params.max_leverage
    if quantity <= 0 or notional <= 0:
        return None

    return _DonchianOpenPosition(
        symbol=sym,
        side=pe.side,
        entry_time=entry_ts,
        entry_price=entry_price,
        quantity=quantity,
        leverage=required_lev,
        initial_stop_price=stop_price,
        stop_price=stop_price,
        highest_high_since_entry=max(entry_price, bar_high),
        lowest_low_since_entry=min(entry_price, bar_low),
        confidence=pe.confidence,
        indicators_at_entry=pe.indicators,
    )


def _close_position_donchian(
    *,
    trades: list[BacktestTrade],
    pos: _DonchianOpenPosition,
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


# Avoid unused-import lint for engine helpers we kept in scope to ease maintenance.
_ = _close_position
_ = _unrealised_pnl
_ = _to_utc_ts

"""Tests for backtest.engine on synthetic data.

Series construction:
- `_build_breakout_df_4h(post_breakout_drift)` builds a 76-bar 4h OHLCV
  series that has been hand-verified to fire a long entry at index 75
  (RSI ~68, stop ~2.6%, TP ~5.2%). The `post_breakout_drift` callable
  generates the closes for bars 76+; pass different functions to test
  stop-hit vs TP-hit vs no-exit.
- `_15m_replicating_4h(df_4h)` creates a 16x-finer 15m series where
  each 4h bar is replicated identically. This makes the simulator's
  15m exit checks fire reliably without requiring intra-bar realism.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd

from thabrew.backtest.engine import BacktestParams, run_backtest
from thabrew.backtest.metrics import compute_summary

# ────────────────────────────────────────────────────────────────────────────
# Synthetic data helpers
# ────────────────────────────────────────────────────────────────────────────


def _ts_range(start: datetime, n: int, step: timedelta) -> pd.DatetimeIndex:
    return pd.DatetimeIndex([start + i * step for i in range(n)], tz="UTC")


def _build_breakout_df_4h(
    *,
    start: datetime,
    post_breakout: np.ndarray,
) -> pd.DataFrame:
    """4h OHLCV with a hand-verified long entry at index 75.

    `post_breakout` is appended after the breakout bar; bars 76+.
    """
    n_rise = 60
    rise = np.linspace(100.0, 145.0, n_rise)
    consol = np.array([143, 141, 139, 137, 135, 134, 134.5, 135, 134, 135, 134.5, 135, 134.5, 135, 134.5])
    breakout = np.array([142.5])
    closes = np.concatenate([rise, consol, breakout, post_breakout])
    n = len(closes)

    high = closes * 1.003
    low = closes * 0.997
    idx_brk = n_rise + len(consol)  # 75
    # Tight ranges during consolidation so prev high stays below EMA_20.
    for i in range(n_rise, idx_brk):
        high[i] = closes[i] + 0.4
        low[i] = closes[i] - 0.4
    # Breakout bar wide range.
    high[idx_brk] = 144.0
    low[idx_brk] = 137.0

    opens = np.concatenate([[closes[0]], closes[:-1]])
    volume = np.full(n, 100.0)
    volume[idx_brk] = 250.0

    idx = _ts_range(start, n, timedelta(hours=4))
    return pd.DataFrame(
        {"open": opens, "high": high, "low": low, "close": closes, "volume": volume},
        index=idx,
    )


def _15m_replicating_4h(df_4h: pd.DataFrame) -> pd.DataFrame:
    """16 identical 15m bars per 4h bar. Each replicates 4h OHLC exactly."""
    rows: list[list[float]] = []
    idx: list[pd.Timestamp] = []
    for ts, row in df_4h.iterrows():
        for k in range(16):
            ts_k = ts + pd.Timedelta(minutes=15 * k)
            rows.append([
                float(row["open"]),
                float(row["high"]),
                float(row["low"]),
                float(row["close"]),
                float(row["volume"]) / 16.0,
            ])
            idx.append(ts_k)
    return pd.DataFrame(
        rows,
        columns=["open", "high", "low", "close", "volume"],
        index=pd.DatetimeIndex(idx, tz="UTC"),
    )


# ────────────────────────────────────────────────────────────────────────────
# Tests
# ────────────────────────────────────────────────────────────────────────────


def test_flat_market_produces_no_trades() -> None:
    n = 200
    closes = np.full(n, 100.0)
    start = datetime(2023, 1, 1, tzinfo=UTC)
    idx = _ts_range(start, n, timedelta(hours=4))
    df_4h = pd.DataFrame(
        {
            "open": closes, "high": closes * 1.001, "low": closes * 0.999,
            "close": closes, "volume": np.full(n, 100.0),
        },
        index=idx,
    )
    df_15m = _15m_replicating_4h(df_4h)
    result = run_backtest(
        candles_4h={"BTC": df_4h},
        candles_15m={"BTC": df_15m},
        venue="hyperliquid",
    )
    assert result.trades == []
    assert result.equity_curve.iloc[-1] == result.params.initial_equity


def test_long_entry_fires_and_TP_hit() -> None:
    """Post-breakout, strong continuation to hit TP at +5.23%."""
    # Entry at ~142.5, TP at ~149.95. Drift to 152 over 40 bars.
    post = np.linspace(142.5, 152.0, 40)
    start = datetime(2023, 1, 1, tzinfo=UTC)
    df_4h = _build_breakout_df_4h(start=start, post_breakout=post)
    df_15m = _15m_replicating_4h(df_4h)

    result = run_backtest(
        candles_4h={"BTC": df_4h}, candles_15m={"BTC": df_15m},
        venue="hyperliquid",
    )
    assert len(result.trades) >= 1, "expected at least one trade"
    first = result.trades[0]
    assert first.side == "long"
    assert first.exit_reason in ("tp", "trailing_stop")
    assert first.pnl > 0


def test_long_entry_fires_and_stop_hit() -> None:
    """Post-breakout, crash through stop."""
    # Entry at ~142.5, stop at ~138.77. Drop to 130 quickly.
    post = np.linspace(142.5, 130.0, 40)
    start = datetime(2023, 1, 1, tzinfo=UTC)
    df_4h = _build_breakout_df_4h(start=start, post_breakout=post)
    df_15m = _15m_replicating_4h(df_4h)

    result = run_backtest(
        candles_4h={"BTC": df_4h}, candles_15m={"BTC": df_15m},
        venue="hyperliquid",
    )
    assert len(result.trades) >= 1
    first = result.trades[0]
    assert first.side == "long"
    assert first.exit_reason in ("stop", "regime_stop", "trailing_stop", "time_stop")
    assert first.pnl <= 0


def test_position_size_respects_max_leverage_cap() -> None:
    """If the 1%-risk-per-trade size needs > max_leverage, position shrinks."""
    post = np.full(40, 142.5)
    start = datetime(2023, 1, 1, tzinfo=UTC)
    df_4h = _build_breakout_df_4h(start=start, post_breakout=post)
    df_15m = _15m_replicating_4h(df_4h)

    result = run_backtest(
        candles_4h={"BTC": df_4h}, candles_15m={"BTC": df_15m},
        venue="hyperliquid",
        params=BacktestParams(initial_equity=1000.0, max_leverage=3.0),
    )
    assert len(result.trades) >= 1
    for t in result.trades:
        assert t.leverage <= 3.0 + 1e-6


def test_concurrent_position_cap_global() -> None:
    """5 symbols all signal at once; only `max_concurrent_positions` open."""
    post = np.full(40, 142.5)
    start = datetime(2023, 1, 1, tzinfo=UTC)
    df_4h = _build_breakout_df_4h(start=start, post_breakout=post)
    df_15m = _15m_replicating_4h(df_4h)

    syms = ["AAA", "BBB", "CCC", "DDD", "EEE"]
    candles_4h = {s: df_4h.copy() for s in syms}
    candles_15m = {s: df_15m.copy() for s in syms}

    result = run_backtest(
        candles_4h=candles_4h, candles_15m=candles_15m,
        venue="hyperliquid",
        params=BacktestParams(initial_equity=1000.0, max_concurrent_positions=2),
    )
    assert len(result.trades) >= 1

    # Reconstruct peak concurrency from the trade ledger.
    events: list[tuple[datetime, int]] = []
    for t in result.trades:
        events.append((t.entry_time, +1))
        events.append((t.exit_time, -1))
    events.sort()
    cur = peak = 0
    for _ts, delta in events:
        cur += delta
        peak = max(peak, cur)
    assert peak <= 2


def test_cooldown_blocks_immediate_reentry() -> None:
    """After a position closes, no re-entry on the same symbol for cooldown_hours."""
    # Build a series where an entry fires, exits (stop), and the conditions
    # might re-fire shortly after. Cooldown should block the second entry.
    # Entry at 142.5, drop to 130 → stop hit. Then a rally back to 145.
    post_first = np.linspace(142.5, 132.0, 6)
    rally_back = np.linspace(132.0, 138.0, 10)
    second_consol = np.full(10, 137.0)
    second_breakout = np.array([144.0])
    post_second = np.full(20, 144.0)
    post = np.concatenate([post_first, rally_back, second_consol, second_breakout, post_second])

    start = datetime(2023, 1, 1, tzinfo=UTC)
    df_4h = _build_breakout_df_4h(start=start, post_breakout=post)
    df_15m = _15m_replicating_4h(df_4h)

    result = run_backtest(
        candles_4h={"BTC": df_4h}, candles_15m={"BTC": df_15m},
        venue="hyperliquid",
        params=BacktestParams(cooldown_hours=24.0),
    )
    # Verify gap between successive trades on same symbol >= cooldown.
    if len(result.trades) >= 2:
        for prev, nxt in zip(result.trades, result.trades[1:], strict=True):
            if prev.symbol == nxt.symbol:
                gap = nxt.entry_time - prev.exit_time
                assert gap >= timedelta(hours=24), (
                    f"cooldown violated: gap={gap} between {prev.exit_time} and {nxt.entry_time}"
                )


def test_summary_on_no_trades() -> None:
    n = 100
    closes = np.full(n, 100.0)
    start = datetime(2023, 1, 1, tzinfo=UTC)
    idx = _ts_range(start, n, timedelta(hours=4))
    df_4h = pd.DataFrame(
        {
            "open": closes, "high": closes * 1.001, "low": closes * 0.999,
            "close": closes, "volume": np.full(n, 100.0),
        },
        index=idx,
    )
    df_15m = _15m_replicating_4h(df_4h)
    result = run_backtest(
        candles_4h={"BTC": df_4h}, candles_15m={"BTC": df_15m}, venue="hyperliquid",
    )
    summary = compute_summary(result)
    assert summary["n_trades"] == 0
    assert summary["total_return_pct"] == 0.0
    assert summary["max_drawdown_pct"] == 0.0


def test_summary_with_trades_is_self_consistent() -> None:
    """Final equity from summary should match initial + sum(pnls)."""
    post = np.linspace(142.5, 152.0, 40)
    start = datetime(2023, 1, 1, tzinfo=UTC)
    df_4h = _build_breakout_df_4h(start=start, post_breakout=post)
    df_15m = _15m_replicating_4h(df_4h)

    result = run_backtest(
        candles_4h={"BTC": df_4h}, candles_15m={"BTC": df_15m},
        venue="hyperliquid",
    )
    summary = compute_summary(result)
    total_pnl = sum(t.pnl for t in result.trades)
    expected_final = result.params.initial_equity + total_pnl
    assert abs(summary["final_equity"] - expected_final) < 1e-6

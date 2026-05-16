"""Smoke test for walk_forward."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd

from thabrew.backtest.engine import BacktestParams
from thabrew.backtest.walk_forward import _iter_windows, run_walk_forward


def test_iter_windows_basic() -> None:
    """6mo IS + 1mo OOS, rolling by IS length."""
    start = datetime(2023, 1, 1, tzinfo=UTC)
    end = datetime(2024, 12, 31, tzinfo=UTC)
    wins = list(_iter_windows(
        overall_start=start, overall_end=end, is_months=6, oos_months=1,
    ))
    assert len(wins) >= 2  # at least a couple of rolling windows fit
    # Each window's OOS starts after IS ends.
    for is_start, is_end, oos_end in wins:
        assert is_end > is_start
        assert oos_end > is_end


def test_run_walk_forward_smoke() -> None:
    """End-to-end smoke: build a long synthetic series spanning several
    windows; assert we get back a stitched result."""
    n = 400  # 400 4h bars ≈ 67 days
    start = datetime(2024, 1, 1, tzinfo=UTC)
    rng = np.random.default_rng(0)
    drift = np.linspace(100.0, 130.0, n) + rng.normal(0, 0.3, n)
    high = drift * 1.005
    low = drift * 0.995
    opens = np.concatenate([[drift[0]], drift[:-1]])
    volume = np.full(n, 100.0)

    idx_4h = pd.DatetimeIndex(
        [start + timedelta(hours=4 * i) for i in range(n)], tz="UTC"
    )
    df_4h = pd.DataFrame(
        {"open": opens, "high": high, "low": low, "close": drift, "volume": volume},
        index=idx_4h,
    )
    rows: list[list[float]] = []
    idx_15m: list[pd.Timestamp] = []
    for ts, row in df_4h.iterrows():
        for k in range(16):
            idx_15m.append(ts + pd.Timedelta(minutes=15 * k))
            rows.append([row["open"], row["high"], row["low"], row["close"], row["volume"] / 16])
    df_15m = pd.DataFrame(rows, columns=["open", "high", "low", "close", "volume"],
                          index=pd.DatetimeIndex(idx_15m, tz="UTC"))

    # Use shorter IS/OOS so 67 days of data fits at least one window
    # (1 month IS + 1 week OOS).
    result = run_walk_forward(
        candles_4h={"BTC": df_4h},
        candles_15m={"BTC": df_15m},
        venue="hyperliquid",
        params=BacktestParams(),
        overall_start=start,
        overall_end=start + timedelta(days=60),
        is_months=1,
        oos_months=1,
    )
    assert len(result.windows) >= 1
    # Combined summary must be self-consistent.
    assert "n_trades" in result.combined_summary
    assert "max_drawdown_pct" in result.combined_summary

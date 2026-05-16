"""Walk-forward analysis: 6mo in-sample / 1mo out-of-sample, rolling.

For Phase 2 we don't actually re-optimise parameters between windows (the
spec uses fixed TrendParams from docs/02-strategies.md). What walk-forward
gives us here is a **concatenated out-of-sample equity curve**, which is
a much more honest assessment than a single backtest — it segments the
period into successive OOS windows and stitches the results.

Future work (Phase 8+): grid-search parameters on each 6mo IS window and
apply the winning set to the following 1mo OOS window before stitching.
That is what the spec's "walk-forward" usually implies and what we'd
want once parameter tuning is on the table.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

import pandas as pd

from thabrew.backtest.engine import (
    BacktestParams,
    BacktestResult,
    BacktestTrade,
    run_backtest,
)
from thabrew.backtest.metrics import compute_summary


@dataclass
class WalkForwardWindow:
    is_start: datetime    # in-sample start
    is_end: datetime      # in-sample end == oos_start
    oos_end: datetime
    result: BacktestResult
    summary: dict


@dataclass
class WalkForwardResult:
    windows: list[WalkForwardWindow]
    combined_trades: list[BacktestTrade]
    combined_equity_curve: pd.Series
    combined_summary: dict


def _iter_windows(
    *,
    overall_start: datetime,
    overall_end: datetime,
    is_months: int,
    oos_months: int,
):
    """Generate (is_start, is_end, oos_end) triples."""
    cur = overall_start
    while True:
        is_start = cur
        # 30-day approximation of "months" — calendar-correct enough for a
        # 6mo IS / 1mo OOS scheme.
        is_end = is_start + timedelta(days=30 * is_months)
        oos_end = is_end + timedelta(days=30 * oos_months)
        if oos_end > overall_end:
            return
        yield is_start, is_end, oos_end
        cur = is_end  # roll forward by IS length so OOS windows don't overlap


def run_walk_forward(
    *,
    candles_4h: dict[str, pd.DataFrame],
    candles_15m: dict[str, pd.DataFrame],
    venue: str,
    funding: dict[str, pd.Series] | None = None,
    params: BacktestParams | None = None,
    overall_start: datetime,
    overall_end: datetime,
    is_months: int = 6,
    oos_months: int = 1,
) -> WalkForwardResult:
    """Run sequential out-of-sample backtests, stitching equity curves.

    The simulator is run on each OOS window with the default parameters
    (no IS-side optimisation yet). The IS portion of each window is loaded
    so indicators have ramp-up history when the OOS portion begins.
    """
    p = params or BacktestParams()
    windows: list[WalkForwardWindow] = []
    combined_trades: list[BacktestTrade] = []
    eq_segments: list[pd.Series] = []

    running_equity = p.initial_equity

    for is_start, is_end, oos_end in _iter_windows(
        overall_start=overall_start,
        overall_end=overall_end,
        is_months=is_months,
        oos_months=oos_months,
    ):
        # Run the backtest on the FULL (IS+OOS) window so indicators are
        # warmed up; then keep only trades whose entry_time is within OOS.
        sub_params = BacktestParams(
            initial_equity=running_equity,
            risk_per_trade=p.risk_per_trade,
            max_concurrent_positions=p.max_concurrent_positions,
            max_leverage=p.max_leverage,
            cooldown_hours=p.cooldown_hours,
            slippage_pct=p.slippage_pct,
            time_stop_hours=p.time_stop_hours,
            trailing_atr_mult=p.trailing_atr_mult,
            trailing_activate_atr_mult=p.trailing_activate_atr_mult,
            trend_params=p.trend_params,
        )
        full = run_backtest(
            candles_4h=candles_4h,
            candles_15m=candles_15m,
            venue=venue,
            funding=funding,
            params=sub_params,
            start=is_start,
            end=oos_end,
        )
        # OOS trades: entries within [is_end, oos_end].
        from thabrew.backtest.engine import _to_utc_ts
        is_end_aw = _to_utc_ts(is_end)
        oos_end_aw = _to_utc_ts(oos_end)
        oos_trades = [
            t for t in full.trades
            if is_end_aw <= pd.Timestamp(t.entry_time) <= oos_end_aw
        ]
        # Compute equity curve for the OOS slice by walking the trade ledger.
        oos_equity_points = [(is_end_aw, running_equity)]
        cur_eq = running_equity
        for t in sorted(oos_trades, key=lambda x: x.exit_time):
            cur_eq += t.pnl
            oos_equity_points.append((_to_utc_ts(t.exit_time), cur_eq))
        oos_equity_points.append((oos_end_aw, cur_eq))
        eq_series = pd.Series(
            [v for _, v in oos_equity_points],
            index=pd.DatetimeIndex([t for t, _ in oos_equity_points], tz="UTC"),
        )
        running_equity = cur_eq
        eq_segments.append(eq_series)

        oos_result = BacktestResult(
            trades=oos_trades,
            equity_curve=eq_series,
            params=sub_params,
            start=is_end,
            end=oos_end,
        )
        win_summary = compute_summary(oos_result)
        windows.append(WalkForwardWindow(
            is_start=is_start, is_end=is_end, oos_end=oos_end,
            result=oos_result, summary=win_summary,
        ))
        combined_trades.extend(oos_trades)

    combined_equity_curve = (
        pd.concat(eq_segments) if eq_segments else pd.Series(dtype=float)
    )
    combined_equity_curve = combined_equity_curve[~combined_equity_curve.index.duplicated(keep="last")]
    combined_equity_curve = combined_equity_curve.sort_index()

    combined_result = BacktestResult(
        trades=combined_trades,
        equity_curve=combined_equity_curve,
        params=p,
        start=overall_start,
        end=overall_end,
    )
    combined_summary = compute_summary(combined_result)

    return WalkForwardResult(
        windows=windows,
        combined_trades=combined_trades,
        combined_equity_curve=combined_equity_curve,
        combined_summary=combined_summary,
    )

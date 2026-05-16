"""Summary statistics from a BacktestResult.

Returns a flat dict so it can be JSON-serialised, logged via structlog,
or rendered in a report.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from thabrew.backtest.engine import BacktestResult

# Annualisation factor for a strategy that takes positions sized to ~1% risk
# and exits within hours-to-days. We compute Sharpe on the equity curve
# resampled to daily returns, so the factor is sqrt(365).
_ANNUAL_TRADING_DAYS = 365.0


def compute_summary(result: BacktestResult) -> dict[str, float | int]:
    trades = result.trades
    eq = result.equity_curve
    out: dict[str, float | int] = {
        "n_trades": len(trades),
        "initial_equity": result.params.initial_equity,
        "final_equity": float(eq.iloc[-1]) if len(eq) else result.params.initial_equity,
    }

    if not trades:
        out.update(
            {
                "total_return_pct": 0.0,
                "win_rate": 0.0,
                "avg_win_pnl": 0.0,
                "avg_loss_pnl": 0.0,
                "win_loss_ratio": 0.0,
                "profit_factor": 0.0,
                "max_drawdown_pct": 0.0,
                "sharpe_annualised": 0.0,
            }
        )
        return out

    pnls = np.array([t.pnl for t in trades])
    wins = pnls[pnls > 0]
    losses = pnls[pnls < 0]

    out["total_return_pct"] = (out["final_equity"] / out["initial_equity"] - 1.0) * 100
    out["win_rate"] = float(len(wins) / len(pnls))
    out["avg_win_pnl"] = float(wins.mean()) if len(wins) else 0.0
    out["avg_loss_pnl"] = float(losses.mean()) if len(losses) else 0.0
    out["win_loss_ratio"] = (
        float(abs(wins.mean() / losses.mean()))
        if len(wins) and len(losses) and losses.mean() != 0
        else 0.0
    )
    gross_win = float(wins.sum()) if len(wins) else 0.0
    gross_loss = float(abs(losses.sum())) if len(losses) else 0.0
    out["profit_factor"] = gross_win / gross_loss if gross_loss > 0 else math.inf

    out["max_drawdown_pct"] = max_drawdown_pct(eq)
    out["sharpe_annualised"] = sharpe_annualised(eq)

    # Per-exit-reason counts. Useful diagnostic.
    reason_counts: dict[str, int] = {}
    for t in trades:
        reason_counts[t.exit_reason] = reason_counts.get(t.exit_reason, 0) + 1
    for reason, n in reason_counts.items():
        out[f"exits_{reason}"] = n

    # Trade-duration distribution in hours. Bucketed for the report.
    durations_h = np.array(
        [(t.exit_time - t.entry_time).total_seconds() / 3600.0 for t in trades]
    )
    if len(durations_h):
        out["duration_h_p25"] = float(np.percentile(durations_h, 25))
        out["duration_h_p50"] = float(np.percentile(durations_h, 50))
        out["duration_h_p75"] = float(np.percentile(durations_h, 75))
        out["duration_h_max"] = float(durations_h.max())
        out["duration_h_mean"] = float(durations_h.mean())
        # Bucket counts. Buckets chosen to span both strategies' regimes.
        buckets = [
            ("<=4h", durations_h <= 4),
            ("4-12h", (durations_h > 4) & (durations_h <= 12)),
            ("12-24h", (durations_h > 12) & (durations_h <= 24)),
            ("1-3d", (durations_h > 24) & (durations_h <= 72)),
            ("3-7d", (durations_h > 72) & (durations_h <= 168)),
            (">7d", durations_h > 168),
        ]
        for name, mask in buckets:
            out[f"dur_{name}"] = int(mask.sum())
    return out


def max_drawdown_pct(equity_curve: pd.Series) -> float:
    """Maximum drawdown from running peak, as a percentage of the peak.

    Returned as a positive number (e.g. 25.0 means a 25% drawdown).
    """
    if len(equity_curve) == 0:
        return 0.0
    running_max = equity_curve.cummax()
    dd = (equity_curve - running_max) / running_max
    return float(-dd.min() * 100)


def sharpe_annualised(equity_curve: pd.Series) -> float:
    """Sharpe on daily-resampled returns, annualised by sqrt(365).

    Assumes risk-free rate = 0 (acceptable for a perp-only strategy where
    the relevant comparator is BTC, not T-bills).
    """
    if len(equity_curve) < 2:
        return 0.0
    daily = equity_curve.resample("1D").last().ffill()
    if len(daily) < 2:
        return 0.0
    returns = daily.pct_change().dropna()
    if returns.std() == 0 or len(returns) < 2:
        return 0.0
    return float(returns.mean() / returns.std() * math.sqrt(_ANNUAL_TRADING_DAYS))

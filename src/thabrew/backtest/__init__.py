"""Backtest engine for the trend strategy.

`engine.run_backtest()` is the pure simulator — given pre-loaded pandas
DataFrames of 4h + 15m OHLCV per symbol, it produces a trade ledger and
equity curve. Loader and metrics are split into their own modules so that
unit tests can exercise the engine on synthetic data without touching SQLite.
"""

from thabrew.backtest.engine import (
    BacktestParams,
    BacktestResult,
    BacktestTrade,
    run_backtest,
)
from thabrew.backtest.metrics import compute_summary

__all__ = [
    "BacktestParams",
    "BacktestResult",
    "BacktestTrade",
    "compute_summary",
    "run_backtest",
]

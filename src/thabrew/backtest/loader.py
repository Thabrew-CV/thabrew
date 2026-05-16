"""Load candles + funding from SQLite into pandas DataFrames.

Pure DB-reading. No simulation logic.

NOTE: Bybit (and other exchanges) occasionally publish flash-spike bars
with junk high/low values — we've seen highs of $199,999.98 for AAVE
(real ~$330), SOL, and others. These corrupt any backtest that latches
onto bar high/low (chandelier exits, TP touch detection). The loader
applies a conservative outlier filter at read time: any bar where
`high > 2 x max(open, close)` or `low < min(open, close) / 2` has its
range clamped to the open/close window. The close itself is trusted.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import datetime

import pandas as pd
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from thabrew.storage.models import Candle, FundingRate, UniverseSnapshot

_log = logging.getLogger(__name__)


# Outlier-bar filter thresholds. A bar with high/close ratio above this is
# treated as a bad tick; same for low/close ratio below 1/threshold.
_OUTLIER_RATIO_HIGH = 2.0


def _filter_outlier_bars(df: pd.DataFrame, symbol: str, timeframe: str) -> pd.DataFrame:
    """Clamp obvious-junk high/low values to the open-close range.

    Specifically:
      - If high > 2 x max(open, close), replace high with max(open, close).
      - If low  < min(open, close) / 2, replace low with min(open, close).

    The close column is trusted (it's the volume-weighted settlement) and
    everything downstream that doesn't touch high/low is unaffected.
    """
    if df.empty:
        return df
    oc_max = df[["open", "close"]].max(axis=1)
    oc_min = df[["open", "close"]].min(axis=1)
    bad_high = df["high"] > oc_max * _OUTLIER_RATIO_HIGH
    bad_low = df["low"] < oc_min / _OUTLIER_RATIO_HIGH
    n_bad = int(bad_high.sum() + bad_low.sum())
    if n_bad == 0:
        return df
    df = df.copy()
    df.loc[bad_high, "high"] = oc_max[bad_high]
    df.loc[bad_low, "low"] = oc_min[bad_low]
    _log.warning(
        "clamped_outlier_bars symbol=%s timeframe=%s bad_high=%d bad_low=%d",
        symbol, timeframe, int(bad_high.sum()), int(bad_low.sum()),
    )
    return df


async def load_universe(
    session: AsyncSession,
    venue: str,
    *,
    top_n: int | None = None,
) -> list[str]:
    """Return the symbol list from the most recent universe snapshot for `venue`."""
    latest_at_q = select(UniverseSnapshot.snapshot_at).where(
        UniverseSnapshot.venue == venue
    ).order_by(UniverseSnapshot.snapshot_at.desc()).limit(1)
    latest_at = (await session.execute(latest_at_q)).scalar_one_or_none()
    if latest_at is None:
        return []
    q = select(UniverseSnapshot.symbol, UniverseSnapshot.rank).where(
        UniverseSnapshot.venue == venue,
        UniverseSnapshot.snapshot_at == latest_at,
    ).order_by(UniverseSnapshot.rank)
    rows = (await session.execute(q)).all()
    syms = [r[0] for r in rows]
    if top_n is not None:
        syms = syms[:top_n]
    return syms


async def load_candles(
    session: AsyncSession,
    venue: str,
    symbols: Iterable[str],
    timeframe: str,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
) -> dict[str, pd.DataFrame]:
    """Load OHLCV per symbol from the `candles` table.

    Returns a dict keyed by symbol, each value a tz-aware UTC DataFrame
    with columns open/high/low/close/volume, indexed by timestamp ascending.
    """
    out: dict[str, pd.DataFrame] = {}
    for sym in symbols:
        q = select(
            Candle.timestamp, Candle.open, Candle.high, Candle.low,
            Candle.close, Candle.volume,
        ).where(
            Candle.venue == venue,
            Candle.symbol == sym,
            Candle.timeframe == timeframe,
        )
        if start is not None:
            q = q.where(Candle.timestamp >= start)
        if end is not None:
            q = q.where(Candle.timestamp <= end)
        q = q.order_by(Candle.timestamp.asc())
        rows = (await session.execute(q)).all()
        if not rows:
            continue
        df = pd.DataFrame(
            rows,
            columns=["timestamp", "open", "high", "low", "close", "volume"],
        )
        df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
        df = df.set_index("timestamp").sort_index()
        df = df.astype(
            {"open": "float64", "high": "float64", "low": "float64",
             "close": "float64", "volume": "float64"}
        )
        out[sym] = _filter_outlier_bars(df, sym, timeframe)
    return out


async def load_funding(
    session: AsyncSession,
    venue: str,
    symbols: Iterable[str],
    *,
    start: datetime | None = None,
    end: datetime | None = None,
) -> dict[str, pd.Series]:
    """Load funding rates per symbol from `funding_rates`.

    Returns a Series per symbol indexed by timestamp; values are the raw
    per-period rates as stored (HL hourly, Bybit 8h). The trend rules
    expect an 8h-equivalent rate; HL rates can be summed across 8 hours
    at the call site or compared to a scaled threshold.
    """
    out: dict[str, pd.Series] = {}
    for sym in symbols:
        q = select(FundingRate.timestamp, FundingRate.rate).where(
            FundingRate.venue == venue, FundingRate.symbol == sym,
        )
        if start is not None:
            q = q.where(FundingRate.timestamp >= start)
        if end is not None:
            q = q.where(FundingRate.timestamp <= end)
        q = q.order_by(FundingRate.timestamp.asc())
        rows = (await session.execute(q)).all()
        if not rows:
            continue
        idx = pd.to_datetime([r[0] for r in rows], utc=True)
        vals = [float(r[1]) for r in rows]
        out[sym] = pd.Series(vals, index=idx, name="rate")
    return out

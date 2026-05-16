"""Live trend scanner — Phase 5+ wrapper around `trend_rules`.

Reads the latest candles from the DB, computes indicators, evaluates the
entry rule at the most recent bar, emits a `TrendSignal` for every symbol
that fires. Does not place orders — strategies are signal producers only.

In Phase 5+ this is called every 15 minutes by the main loop; risk
manager + execution layer consume the emitted signals.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
from sqlalchemy.ext.asyncio import AsyncSession

from thabrew.backtest.loader import load_candles, load_funding, load_universe
from thabrew.storage.schemas import TrendSignal
from thabrew.strategies.indicators import atr as atr_fn
from thabrew.strategies.indicators import ema, rsi, sma
from thabrew.strategies.trend_rules import TrendParams, evaluate_trend_entry


async def scan_trend(
    session: AsyncSession,
    *,
    venue: str,
    top_n: int = 20,
    params: TrendParams | None = None,
    history_bars: int = 200,
    use_funding: bool = True,
    now: datetime | None = None,
) -> list[TrendSignal]:
    """Evaluate trend-entry rules at the most recent 4h close for each
    symbol in the universe. Returns one `TrendSignal` per symbol that fires.

    `history_bars` controls how many recent 4h bars are loaded (must exceed
    the slowest indicator's seed window — default 200 is generous).
    """
    p = params or TrendParams()
    symbols = await load_universe(session, venue, top_n=top_n)
    if not symbols:
        return []

    end = now or datetime.now(UTC)
    # 4h bars x 200 = 33 days back, generously.
    start = end - timedelta(hours=4 * history_bars)
    candles_4h = await load_candles(
        session, venue, symbols, "4h", start=start, end=end
    )
    funding = (
        await load_funding(session, venue, symbols, start=start, end=end)
        if use_funding else {}
    )

    signals: list[TrendSignal] = []
    for sym, df in candles_4h.items():
        if len(df) < max(p.ema_slow, p.volume_ma_length) + 2:
            continue
        close = df["close"].to_numpy()
        high = df["high"].to_numpy()
        low = df["low"].to_numpy()
        volume = df["volume"].to_numpy()
        ef = ema(close, p.ema_fast)
        es = ema(close, p.ema_slow)
        r = rsi(close, p.rsi_length)
        a = atr_fn(high, low, close, p.atr_length)
        vma = sma(volume, p.volume_ma_length)

        funding_v = _latest_funding(funding.get(sym), df.index[-1])

        entry = evaluate_trend_entry(
            close=close, high=high, low=low, volume=volume,
            ema_fast=ef, ema_slow=es, rsi=r, atr=a, volume_ma=vma,
            funding_rate_8h=funding_v, params=p, i=-1,
        )
        if entry is None:
            continue
        signals.append(
            TrendSignal(
                venue=venue,  # type: ignore[arg-type]
                symbol=sym,
                side=entry.side,
                confidence=entry.confidence,
                suggested_stop_pct=entry.suggested_stop_pct,
                suggested_tp_pct=entry.suggested_tp_pct,
                entry_price_ref=entry.entry_price,
                indicators=entry.indicators,
            )
        )
    return signals


def _latest_funding(series: pd.Series | None, ts) -> float | None:
    if series is None or series.empty:
        return None
    pos = series.index.get_indexer([ts], method="pad")[0]
    if pos < 0:
        return None
    val = float(series.iloc[pos])
    return val if not np.isnan(val) else None

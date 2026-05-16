"""Smoke test for trend_scanner: loads from DB, emits signals."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from thabrew.storage.models import Base, Candle, UniverseSnapshot
from thabrew.strategies.trend_rules import TrendParams
from thabrew.strategies.trend_scanner import scan_trend


@pytest.fixture
async def session_with_data(tmp_path: Path):
    db_path = tmp_path / "scan.db"
    url = f"sqlite+aiosqlite:///{db_path}"
    eng = create_async_engine(url, future=True)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(eng, expire_on_commit=False)

    # Build a 4h candle series for BTC that should produce a long signal at
    # the most recent bar, using the same recipe verified in trend_rules tests.
    start_ts = datetime(2026, 1, 1, tzinfo=UTC)
    n_rise = 60
    rise = np.linspace(100.0, 145.0, n_rise)
    consol = np.array([143, 141, 139, 137, 135, 134, 134.5, 135, 134, 135, 134.5, 135, 134.5, 135, 134.5])
    breakout = np.array([142.5])
    closes = np.concatenate([rise, consol, breakout])

    high = closes * 1.003
    low = closes * 0.997
    idx_brk = n_rise + len(consol)
    for i in range(n_rise, idx_brk):
        high[i] = closes[i] + 0.4
        low[i] = closes[i] - 0.4
    high[idx_brk] = 144.0
    low[idx_brk] = 137.0
    opens = np.concatenate([[closes[0]], closes[:-1]])
    volume = np.full(len(closes), 100.0)
    volume[idx_brk] = 250.0

    async with Session() as s:
        # Universe snapshot first
        snap_at = datetime(2026, 4, 1, tzinfo=UTC)
        s.add(UniverseSnapshot(
            snapshot_at=snap_at, venue="hyperliquid", symbol="BTC",
            rank=1, volume_24h_usd=1_000_000_000.0,
        ))
        # Candles
        for i, c in enumerate(closes):
            ts = start_ts + timedelta(hours=4 * i)
            s.add(Candle(
                venue="hyperliquid", symbol="BTC", timeframe="4h",
                timestamp=ts, open=float(opens[i]), high=float(high[i]),
                low=float(low[i]), close=float(c), volume=float(volume[i]),
            ))
        await s.commit()

    async with Session() as s:
        yield s

    await eng.dispose()


async def test_scan_trend_emits_signal_for_breakout(session_with_data) -> None:
    # `now` set just after the last candle so it's the most recent bar.
    now = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(hours=4 * 75 + 1)
    # Use legacy single-bar rule + no regime filter — this test exercises
    # the basic loader → indicators → entry flow on a hand-crafted series.
    params = TrendParams(use_daily_regime_filter=False, prev_breakout_bars=1)
    signals = await scan_trend(
        session_with_data, venue="hyperliquid", top_n=1,
        history_bars=200, use_funding=False, now=now,
        params=params,
    )
    assert len(signals) == 1
    sig = signals[0]
    assert sig.symbol == "BTC"
    assert sig.venue == "hyperliquid"
    assert sig.side == "long"
    assert 0.5 <= sig.confidence <= 0.95
    assert 0 < sig.suggested_stop_pct <= 0.10
    assert "ema_fast" in sig.indicators


async def test_scan_trend_empty_universe_returns_empty(tmp_path: Path) -> None:
    db_path = tmp_path / "empty.db"
    url = f"sqlite+aiosqlite:///{db_path}"
    eng = create_async_engine(url, future=True)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(eng, expire_on_commit=False)
    async with Session() as s:
        signals = await scan_trend(s, venue="hyperliquid", use_funding=False)
    assert signals == []
    await eng.dispose()

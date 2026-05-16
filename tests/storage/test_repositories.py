"""Tests for thabrew.storage.repositories — idempotent upsert helpers."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from thabrew.storage.models import Candle, FundingRate, UniverseSnapshot
from thabrew.storage.repositories import (
    get_candle_count,
    get_latest_candle,
    get_latest_universe_snapshot_at,
    upsert_candles,
    upsert_funding_rates,
    upsert_universe_snapshot,
)


def _candle(ts_ms: int, close: float = 100.0) -> Candle:
    return Candle(
        venue="hyperliquid",
        symbol="BTC",
        timeframe="1h",
        timestamp=datetime.fromtimestamp(ts_ms / 1000, tz=UTC),
        open=100.0,
        high=101.0,
        low=99.0,
        close=close,
        volume=10.0,
    )


async def test_upsert_candles_inserts_new(session: AsyncSession) -> None:
    rows = [_candle(1_700_000_000_000), _candle(1_700_003_600_000)]
    n = await upsert_candles(session, rows)
    await session.commit()
    assert n == 2
    assert await get_candle_count(session, "hyperliquid", "BTC", "1h") == 2


async def test_upsert_candles_idempotent(session: AsyncSession) -> None:
    rows = [_candle(1_700_000_000_000), _candle(1_700_003_600_000)]
    await upsert_candles(session, rows)
    await session.commit()
    # Second insert with same PKs should not duplicate.
    await upsert_candles(session, rows)
    await session.commit()
    assert await get_candle_count(session, "hyperliquid", "BTC", "1h") == 2


async def test_upsert_candles_does_not_overwrite_existing(session: AsyncSession) -> None:
    """ON CONFLICT DO NOTHING: pre-existing close price wins."""
    await upsert_candles(session, [_candle(1_700_000_000_000, close=100.0)])
    await session.commit()
    # Try to upsert with a different close — should be ignored.
    await upsert_candles(session, [_candle(1_700_000_000_000, close=999.0)])
    await session.commit()
    latest = await get_latest_candle(session, "hyperliquid", "BTC", "1h")
    assert latest is not None
    assert latest.close == 100.0


async def test_upsert_candles_empty_list_returns_zero(session: AsyncSession) -> None:
    n = await upsert_candles(session, [])
    assert n == 0


async def test_upsert_candles_large_batch_chunks(session: AsyncSession) -> None:
    rows = [_candle(1_700_000_000_000 + i * 3_600_000) for i in range(2_500)]
    n = await upsert_candles(session, rows)
    await session.commit()
    assert n == 2_500
    assert await get_candle_count(session, "hyperliquid", "BTC", "1h") == 2_500


async def test_get_latest_candle(session: AsyncSession) -> None:
    await upsert_candles(
        session,
        [_candle(1_700_000_000_000), _candle(1_700_003_600_000), _candle(1_700_007_200_000)],
    )
    await session.commit()
    latest = await get_latest_candle(session, "hyperliquid", "BTC", "1h")
    assert latest is not None
    assert latest.timestamp == datetime.fromtimestamp(
        1_700_007_200_000 / 1000, tz=UTC
    )


async def test_get_latest_candle_none_when_empty(session: AsyncSession) -> None:
    latest = await get_latest_candle(session, "hyperliquid", "BTC", "1h")
    assert latest is None


async def test_upsert_funding_rates_idempotent(session: AsyncSession) -> None:
    ts = datetime.fromtimestamp(1_700_000_000_000 / 1000, tz=UTC)
    rate = FundingRate(venue="hyperliquid", symbol="BTC", timestamp=ts, rate=0.0001)
    await upsert_funding_rates(session, [rate])
    await upsert_funding_rates(session, [rate])
    await session.commit()
    # No way to easily count via the helper — fall back to a direct query.
    from sqlalchemy import func, select

    n = (await session.execute(select(func.count()).select_from(FundingRate))).scalar_one()
    assert n == 1


async def test_universe_snapshot_round_trip_and_latest(session: AsyncSession) -> None:
    snap_at = datetime(2026, 5, 1, tzinfo=UTC)
    snaps = [
        UniverseSnapshot(
            snapshot_at=snap_at, venue="hyperliquid", symbol="BTC",
            rank=1, volume_24h_usd=1_500_000_000.0,
        ),
        UniverseSnapshot(
            snapshot_at=snap_at, venue="hyperliquid", symbol="ETH",
            rank=2, volume_24h_usd=900_000_000.0,
        ),
    ]
    await upsert_universe_snapshot(session, snaps)
    await session.commit()

    latest_at = await get_latest_universe_snapshot_at(session, "hyperliquid")
    assert latest_at == snap_at

    # Idempotent
    await upsert_universe_snapshot(session, snaps)
    await session.commit()
    latest_at = await get_latest_universe_snapshot_at(session, "hyperliquid")
    assert latest_at == snap_at

"""Repository helpers — idempotent writes for the data layer.

The data clients return ORM-shaped objects but don't persist them. These
helpers take a session + a list of objects and do `INSERT OR IGNORE`-style
upserts so backfill scripts can be re-run safely.

SQLite-specific for Phase 1; when Postgres lands in Phase 4+ we'll branch
on `session.bind.dialect.name` and use `pg_insert.on_conflict_do_nothing`.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from thabrew.storage.models import Candle, FundingRate, UniverseSnapshot

# Chunk batch inserts to keep individual statements small enough.
_BATCH_SIZE = 1000


def _chunk(items: list[dict], size: int = _BATCH_SIZE) -> Iterable[list[dict]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


async def upsert_candles(session: AsyncSession, candles: list[Candle]) -> int:
    """Insert candles, skipping rows whose PK already exists.

    Returns the number of rows attempted (not necessarily inserted — SQLite
    doesn't report skipped rows from `ON CONFLICT DO NOTHING`).
    """
    if not candles:
        return 0
    rows = [
        {
            "venue": c.venue,
            "symbol": c.symbol,
            "timeframe": c.timeframe,
            "timestamp": c.timestamp,
            "open": c.open,
            "high": c.high,
            "low": c.low,
            "close": c.close,
            "volume": c.volume,
        }
        for c in candles
    ]
    for batch in _chunk(rows):
        stmt = sqlite_insert(Candle).values(batch).on_conflict_do_nothing(
            index_elements=["venue", "symbol", "timeframe", "timestamp"],
        )
        await session.execute(stmt)
    return len(rows)


async def upsert_funding_rates(
    session: AsyncSession, rates: list[FundingRate]
) -> int:
    if not rates:
        return 0
    rows = [
        {
            "venue": r.venue,
            "symbol": r.symbol,
            "timestamp": r.timestamp,
            "rate": r.rate,
        }
        for r in rates
    ]
    for batch in _chunk(rows):
        stmt = sqlite_insert(FundingRate).values(batch).on_conflict_do_nothing(
            index_elements=["venue", "symbol", "timestamp"],
        )
        await session.execute(stmt)
    return len(rows)


async def upsert_universe_snapshot(
    session: AsyncSession, snapshots: list[UniverseSnapshot]
) -> int:
    if not snapshots:
        return 0
    rows = [
        {
            "snapshot_at": s.snapshot_at,
            "venue": s.venue,
            "symbol": s.symbol,
            "rank": s.rank,
            "volume_24h_usd": s.volume_24h_usd,
        }
        for s in snapshots
    ]
    for batch in _chunk(rows):
        stmt = sqlite_insert(UniverseSnapshot).values(batch).on_conflict_do_nothing(
            index_elements=["snapshot_at", "venue", "symbol"],
        )
        await session.execute(stmt)
    return len(rows)


async def get_latest_candle(
    session: AsyncSession, venue: str, symbol: str, timeframe: str
) -> Candle | None:
    """Most recent candle for (venue, symbol, timeframe), or None."""
    result = await session.execute(
        select(Candle)
        .where(
            Candle.venue == venue,
            Candle.symbol == symbol,
            Candle.timeframe == timeframe,
        )
        .order_by(Candle.timestamp.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_candle_count(
    session: AsyncSession, venue: str, symbol: str, timeframe: str
) -> int:
    """Count of candles for (venue, symbol, timeframe). Used in tests."""
    from sqlalchemy import func

    result = await session.execute(
        select(func.count())
        .select_from(Candle)
        .where(
            Candle.venue == venue,
            Candle.symbol == symbol,
            Candle.timeframe == timeframe,
        )
    )
    return int(result.scalar_one())


async def get_latest_universe_snapshot_at(
    session: AsyncSession, venue: str
) -> datetime | None:
    """Most recent snapshot_at for a venue, or None if no snapshots exist."""
    from sqlalchemy import func

    result = await session.execute(
        select(func.max(UniverseSnapshot.snapshot_at)).where(
            UniverseSnapshot.venue == venue
        )
    )
    val = result.scalar_one_or_none()
    return val

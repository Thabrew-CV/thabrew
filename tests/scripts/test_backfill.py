"""Smoke test for the backfill script.

We stub the Hyperliquid data client at the module level so no network is
hit. The test exercises the DB upsert + universe-snapshot path end-to-end.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import create_async_engine

from thabrew.scripts import backfill as backfill_module
from thabrew.storage import db as db_module
from thabrew.storage.models import Base, Candle, UniverseSnapshot


class _StubHLClient:
    venue = "hyperliquid"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def __aenter__(self) -> _StubHLClient:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def fetch_universe(self, top_n: int | None = None) -> list[dict[str, Any]]:
        rows = [
            {"symbol": "BTC", "volume_24h_usd": 1_500_000_000.0, "mark_price": 50000.0},
            {"symbol": "ETH", "volume_24h_usd": 900_000_000.0, "mark_price": 3000.0},
        ]
        return rows if top_n is None else rows[:top_n]

    async def fetch_candles(
        self, symbol: str, timeframe: str, start_ms: int, end_ms: int
    ) -> list[Candle]:
        # Return three OHLC-consistent candles, ascending.
        # High must be >= max(open, close); low must be <= min(open, close).
        return [
            Candle(
                venue="hyperliquid",
                symbol=symbol,
                timeframe=timeframe,
                timestamp=datetime.fromtimestamp((start_ms + i * 60_000) / 1000, tz=UTC),
                open=100.0 + i,
                high=103.0 + i,
                low=99.0 + i,
                close=100.5 + i,
                volume=10.0,
            )
            for i in range(3)
        ]


@pytest.fixture
async def temp_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Provision a real sqlite file + apply schema via metadata, set DATABASE_URL."""
    db_path = tmp_path / "backfill.db"
    url = f"sqlite+aiosqlite:///{db_path}"

    # Build schema without running Alembic — faster, and we already cover
    # Alembic in test_migration.py.
    eng = create_async_engine(url, future=True)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await eng.dispose()

    monkeypatch.setenv("DATABASE_URL", url)
    from thabrew.config.settings import get_settings
    get_settings.cache_clear()
    # Make sure no engine is hanging around from a prior test.
    await db_module.dispose_engine()
    yield url
    await db_module.dispose_engine()
    get_settings.cache_clear()


async def test_backfill_run_hyperliquid_with_stub(
    temp_db: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Patch the HL client class at the place backfill imports it from.
    monkeypatch.setattr(backfill_module, "HyperliquidReadClient", _StubHLClient)
    # Keep logs out of the cwd.
    monkeypatch.setenv("THABREW_LOG_DIR", str(tmp_path / "logs"))

    await backfill_module._run(
        venue="hyperliquid",
        days=1,
        top_n=2,
        timeframes=["1h"],
        symbol_override=None,
        bybit_min_volume_usd=0.0,
    )

    # Verify rows landed.
    eng = create_async_engine(temp_db, future=True)
    from sqlalchemy.ext.asyncio import async_sessionmaker

    Session = async_sessionmaker(eng, expire_on_commit=False)
    async with Session() as session:
        candle_count = (
            await session.execute(select(func.count()).select_from(Candle))
        ).scalar_one()
        universe_count = (
            await session.execute(select(func.count()).select_from(UniverseSnapshot))
        ).scalar_one()
    await eng.dispose()

    # 2 symbols x 3 candles each = 6
    assert candle_count == 6
    assert universe_count == 2


async def test_backfill_with_symbol_override_skips_universe(
    temp_db: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(backfill_module, "HyperliquidReadClient", _StubHLClient)
    monkeypatch.setenv("THABREW_LOG_DIR", str(tmp_path / "logs"))

    await backfill_module._run(
        venue="hyperliquid",
        days=1,
        top_n=30,
        timeframes=["4h"],
        symbol_override=("SOL",),
        bybit_min_volume_usd=0.0,
    )

    eng = create_async_engine(temp_db, future=True)
    from sqlalchemy.ext.asyncio import async_sessionmaker

    Session = async_sessionmaker(eng, expire_on_commit=False)
    async with Session() as session:
        candle_count = (
            await session.execute(select(func.count()).select_from(Candle))
        ).scalar_one()
        universe_count = (
            await session.execute(select(func.count()).select_from(UniverseSnapshot))
        ).scalar_one()
    await eng.dispose()

    assert candle_count == 3  # one symbol x 3 candles
    assert universe_count == 0  # no snapshot when overriding

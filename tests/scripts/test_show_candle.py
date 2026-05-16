"""Smoke test for the show_candle script."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from click.testing import CliRunner
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from thabrew.scripts import show_candle as show_candle_module
from thabrew.storage import db as db_module
from thabrew.storage.models import Base, Candle


@pytest.fixture
async def db_with_candle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "show.db"
    url = f"sqlite+aiosqlite:///{db_path}"

    eng = create_async_engine(url, future=True)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    Session = async_sessionmaker(eng, expire_on_commit=False)
    async with Session() as session:
        session.add(
            Candle(
                venue="hyperliquid",
                symbol="BTC",
                timeframe="4h",
                timestamp=datetime(2026, 5, 13, 12, tzinfo=UTC),
                open=50000.0,
                high=50500.0,
                low=49800.0,
                close=50300.0,
                volume=120.5,
            )
        )
        await session.commit()
    await eng.dispose()

    monkeypatch.setenv("DATABASE_URL", url)
    from thabrew.config.settings import get_settings
    get_settings.cache_clear()
    await db_module.dispose_engine()
    yield url
    await db_module.dispose_engine()
    get_settings.cache_clear()


def test_show_candle_prints_json(
    db_with_candle: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fixture already created the schema via metadata.create_all; tell main()
    # to skip the alembic upgrade head step.
    monkeypatch.setattr(show_candle_module, "init_db", lambda: None)
    runner = CliRunner()
    result = runner.invoke(
        show_candle_module.main,
        ["--venue", "hyperliquid", "--symbol", "BTC", "--timeframe", "4h"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["venue"] == "hyperliquid"
    assert payload["symbol"] == "BTC"
    assert payload["timeframe"] == "4h"
    assert payload["close"] == 50300.0
    assert payload["display"] == "BTC (Hyperliquid)"


def test_show_candle_missing_returns_nonzero(
    db_with_candle: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(show_candle_module, "init_db", lambda: None)
    runner = CliRunner()
    result = runner.invoke(
        show_candle_module.main,
        ["--venue", "hyperliquid", "--symbol", "ETH", "--timeframe", "4h"],
        catch_exceptions=False,
    )
    assert result.exit_code == 1
    assert "No candles stored" in result.output or "No candles stored" in result.stderr_bytes.decode()

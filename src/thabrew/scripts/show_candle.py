"""Print the most recent stored candle for (venue, symbol, timeframe).

Phase 1 acceptance:
    python -m thabrew.scripts.show_candle --venue hyperliquid --symbol BTC --timeframe 4h
"""

from __future__ import annotations

import asyncio
import json

import click

from thabrew.config import get_settings
from thabrew.data.symbols import (
    SUPPORTED_TIMEFRAMES,
    canonical_symbol,
    normalize_symbol,
)
from thabrew.storage.db import create_engine, dispose_engine, session_scope
from thabrew.storage.init import init_db
from thabrew.storage.repositories import get_latest_candle


async def _run(venue: str, symbol: str, timeframe: str) -> int:
    settings = get_settings()
    sym = normalize_symbol(venue, symbol)
    create_engine(settings.database_url)
    try:
        async with session_scope() as session:
            candle = await get_latest_candle(session, venue, sym, timeframe)
    finally:
        await dispose_engine()

    if candle is None:
        click.echo(
            f"No candles stored for {canonical_symbol(venue, sym)} @ {timeframe}.",
            err=True,
        )
        return 1

    payload = {
        "venue": candle.venue,
        "symbol": candle.symbol,
        "display": canonical_symbol(candle.venue, candle.symbol),
        "timeframe": candle.timeframe,
        "timestamp": candle.timestamp.isoformat(),
        "open": candle.open,
        "high": candle.high,
        "low": candle.low,
        "close": candle.close,
        "volume": candle.volume,
    }
    click.echo(json.dumps(payload, indent=2, sort_keys=True))
    return 0


@click.command()
@click.option(
    "--venue",
    type=click.Choice(["hyperliquid", "bybit"]),
    required=True,
)
@click.option(
    "--symbol",
    required=True,
    help="Venue-native symbol (e.g. BTC for Hyperliquid, BTCUSDT for Bybit).",
)
@click.option(
    "--timeframe",
    type=click.Choice(list(SUPPORTED_TIMEFRAMES)),
    default="4h",
    show_default=True,
)
def main(venue: str, symbol: str, timeframe: str) -> None:
    """Print the latest stored candle for VENUE/SYMBOL/TIMEFRAME as JSON."""
    # Run DB migrations BEFORE asyncio.run — Alembic's async env.py uses its
    # own asyncio.run() internally, which would otherwise nest event loops.
    init_db()
    code = asyncio.run(_run(venue=venue, symbol=symbol, timeframe=timeframe))
    raise SystemExit(code)


if __name__ == "__main__":
    main()

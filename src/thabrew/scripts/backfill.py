"""Backfill historical candles + universe snapshot.

Phase 1 acceptance:
    python -m thabrew.scripts.backfill --venue hyperliquid --days 730

What it does:
  1. Refresh the venue's universe snapshot (top-N by 24h USD volume).
  2. For each symbol in the snapshot, fetch candles for every requested
     timeframe over the last `--days` days and upsert into SQLite.

Idempotent — safe to re-run. ON CONFLICT DO NOTHING on the candles table
means existing rows are preserved.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import click

from thabrew.config import configure_logging, get_logger, get_settings
from thabrew.data.binance_client import BinanceReadClient
from thabrew.data.bybit_client import BybitReadClient
from thabrew.data.hyperliquid_client import HyperliquidReadClient
from thabrew.data.symbols import SUPPORTED_TIMEFRAMES
from thabrew.storage.db import create_engine, dispose_engine, session_scope
from thabrew.storage.init import init_db
from thabrew.storage.models import Candle, UniverseSnapshot
from thabrew.storage.repositories import (
    get_candle_count,
    upsert_candles,
    upsert_universe_snapshot,
)

# ── Integrity-check thresholds (docs/04-data-schema.md → Data sources & integrity)
_MAX_BAR_CLOSE_JUMP_PCT = 0.50       # |close - prev_close| / prev_close
_MAX_HIGH_RATIO = 1.5                # high / max(open, close)
_MAX_LOW_RATIO = 1.5                 # min(open, close) / low


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _filter_candles_for_integrity(
    candles: list[Candle], log
) -> tuple[list[Candle], dict[str, int]]:
    """Apply the four integrity checks from docs/04-data-schema.md.

    Returns (kept, rejection_counts). Operates on per-symbol/timeframe
    batches — the caller is expected to pass candles already sorted by
    timestamp ascending.
    """
    if not candles:
        return [], {}
    counts = {"ohlc_inconsistent": 0, "zero_volume": 0, "anomalous_wick": 0, "close_jump": 0}
    kept: list[Candle] = []
    prev_close: float | None = None
    for c in candles:
        # 1. OHLC self-consistency.
        if c.high < max(c.open, c.close) or c.low > min(c.open, c.close):
            counts["ohlc_inconsistent"] += 1
            continue
        # 2. Zero-volume in a liquid window (we treat any backfilled symbol
        # as liquid for the purposes of this check; refinement deferred).
        if c.volume <= 0:
            counts["zero_volume"] += 1
            continue
        # 3. Anomalous wick.
        oc_max = max(c.open, c.close)
        oc_min = min(c.open, c.close)
        if oc_max > 0 and c.high > _MAX_HIGH_RATIO * oc_max:
            counts["anomalous_wick"] += 1
            continue
        if oc_min > 0 and c.low < oc_min / _MAX_LOW_RATIO:
            counts["anomalous_wick"] += 1
            continue
        # 4. Close-jump gate.
        if (
            prev_close is not None
            and prev_close > 0
            and abs(c.close - prev_close) / prev_close > _MAX_BAR_CLOSE_JUMP_PCT
        ):
            counts["close_jump"] += 1
            # Don't update prev_close — we want the next bar measured
            # against the last *trusted* close.
            continue
        kept.append(c)
        prev_close = c.close
    n_rejected = sum(counts.values())
    if n_rejected > 0:
        log.warning(
            "integrity_filter_rejected",
            n_input=len(candles),
            n_kept=len(kept),
            **counts,
        )
    return kept, counts


async def _snapshot_universe_hyperliquid(
    client: HyperliquidReadClient, top_n: int
) -> list[UniverseSnapshot]:
    rows = await client.fetch_universe(top_n=top_n)
    snap_at = _now_utc().replace(microsecond=0)
    return [
        UniverseSnapshot(
            snapshot_at=snap_at,
            venue="hyperliquid",
            symbol=row["symbol"],
            rank=i + 1,
            volume_24h_usd=row["volume_24h_usd"],
        )
        for i, row in enumerate(rows)
    ]


async def _snapshot_universe_bybit(
    client: BybitReadClient, top_n: int, min_volume_usd: float
) -> list[UniverseSnapshot]:
    rows = await client.fetch_tickers_by_volume(min_volume_usd=min_volume_usd)
    rows = rows[:top_n]
    snap_at = _now_utc().replace(microsecond=0)
    return [
        UniverseSnapshot(
            snapshot_at=snap_at,
            venue="bybit",
            symbol=row["symbol"],
            rank=i + 1,
            volume_24h_usd=row["volume_24h_usd"],
        )
        for i, row in enumerate(rows)
    ]


async def _snapshot_universe_binance(
    client: BinanceReadClient, top_n: int, min_volume_usd: float
) -> list[UniverseSnapshot]:
    rows = await client.fetch_tickers_by_volume(min_volume_usd=min_volume_usd)
    rows = rows[:top_n]
    snap_at = _now_utc().replace(microsecond=0)
    return [
        UniverseSnapshot(
            snapshot_at=snap_at,
            venue="binance",
            symbol=row["symbol"],
            rank=i + 1,
            volume_24h_usd=row["volume_24h_usd"],
        )
        for i, row in enumerate(rows)
    ]


async def _backfill_for_symbol(
    client: HyperliquidReadClient | BybitReadClient | BinanceReadClient,
    symbol: str,
    timeframes: Sequence[str],
    start_ms: int,
    end_ms: int,
    log,
) -> dict[str, int]:
    """Fetch candles for one symbol across all timeframes; integrity-check; upsert."""
    results: dict[str, int] = {}
    for tf in timeframes:
        raw = await client.fetch_candles(symbol, tf, start_ms, end_ms)
        # Caller's data clients return ascending-by-timestamp.
        clean, rej = _filter_candles_for_integrity(raw, log)
        async with session_scope() as session:
            n = await upsert_candles(session, clean)
            after = await get_candle_count(session, client.venue, symbol, tf)
        results[tf] = n
        log.info(
            "candles_fetched",
            venue=client.venue,
            symbol=symbol,
            timeframe=tf,
            fetched_raw=len(raw),
            fetched_clean=n,
            rejected_total=sum(rej.values()),
            total_in_db=after,
            **{f"rej_{k}": v for k, v in rej.items() if v},
        )
    return results


async def _run(
    venue: str,
    days: int,
    top_n: int,
    timeframes: Sequence[str],
    symbol_override: Sequence[str] | None,
    bybit_min_volume_usd: float,
) -> None:
    # We validate against the broader set including 'binance' (backtest-only).
    if venue not in ("hyperliquid", "bybit", "binance"):
        raise click.ClickException(
            f"backfill not supported for venue {venue!r}; "
            "choose hyperliquid, bybit, or binance"
        )
    v = venue
    settings = get_settings()
    configure_logging("backfill", log_dir=settings.log_dir, level=settings.log_level)
    log = get_logger("thabrew.scripts.backfill")

    # Bybit is DEFERRED as a deployment venue (geofenced from operator's
    # jurisdiction). When BYBIT_API_KEY is unset we treat this as "venue
    # disabled" and exit cleanly — caller upstream may iterate over venues
    # and the absence of Bybit credentials should not be a hard error. See
    # docs/05-api-integrations.md → Bybit and docs/02-strategies.md → Strategy
    # 1 universe.
    if v == "bybit":
        api_key_secret = settings.bybit_api_key
        api_key = (
            api_key_secret.get_secret_value() if api_key_secret is not None else ""
        )
        if not api_key:
            log.info(
                "backfill_skipped_bybit_disabled",
                venue=v,
                reason="BYBIT_API_KEY unset — Bybit is currently DEFERRED, see "
                "docs/05-api-integrations.md",
            )
            return

    log.info(
        "backfill_starting",
        venue=v,
        days=days,
        top_n=top_n,
        timeframes=list(timeframes),
        symbol_override=list(symbol_override) if symbol_override else None,
    )

    end = _now_utc()
    start = end - timedelta(days=days)
    end_ms = int(end.timestamp() * 1000)
    start_ms = int(start.timestamp() * 1000)

    create_engine(settings.database_url)
    try:
        client: HyperliquidReadClient | BybitReadClient | BinanceReadClient
        if v == "hyperliquid":
            client = HyperliquidReadClient(testnet=settings.hyperliquid_testnet)
        elif v == "bybit":
            client = BybitReadClient(testnet=settings.bybit_testnet)
        elif v == "binance":
            client = BinanceReadClient()
        else:
            raise click.ClickException(f"backfill not supported for venue {v!r}")

        async with client:
            # Universe (skip if override given).
            if symbol_override:
                symbols = list(symbol_override)
                log.info("using_symbol_override", symbols=symbols)
            else:
                if v == "hyperliquid":
                    snaps = await _snapshot_universe_hyperliquid(client, top_n)  # type: ignore[arg-type]
                elif v == "bybit":
                    snaps = await _snapshot_universe_bybit(
                        client, top_n, bybit_min_volume_usd  # type: ignore[arg-type]
                    )
                else:  # binance
                    snaps = await _snapshot_universe_binance(
                        client, top_n, bybit_min_volume_usd  # type: ignore[arg-type]
                    )
                async with session_scope() as session:
                    await upsert_universe_snapshot(session, snaps)
                symbols = [s.symbol for s in snaps]
                log.info("universe_snapshot_saved", venue=v, n_symbols=len(symbols))

            # Candles.
            for sym in symbols:
                try:
                    await _backfill_for_symbol(
                        client, sym, timeframes, start_ms, end_ms, log
                    )
                except Exception as exc:
                    log.error(
                        "symbol_failed",
                        venue=v,
                        symbol=sym,
                        error=str(exc),
                        error_type=type(exc).__name__,
                    )
                    # Continue with the next symbol — partial backfill is
                    # better than zero, and rerun is safe (idempotent).

        log.info("backfill_complete", venue=v, n_symbols=len(symbols))
    finally:
        await dispose_engine()


@click.command()
@click.option(
    "--venue",
    type=click.Choice(["hyperliquid", "bybit", "binance"]),
    required=True,
    help="Which venue to backfill from.",
)
@click.option(
    "--days",
    type=int,
    default=730,
    show_default=True,
    help="History window in days.",
)
@click.option(
    "--top-n",
    type=int,
    default=30,
    show_default=True,
    help="How many top-volume symbols to back-fill.",
)
@click.option(
    "--timeframes",
    type=str,
    default="15m,4h",
    show_default=True,
    help=f"Comma-separated. Supported: {','.join(SUPPORTED_TIMEFRAMES)}.",
)
@click.option(
    "--symbol",
    "symbols",
    multiple=True,
    default=None,
    help="Specific symbol(s) — overrides --top-n universe selection.",
)
@click.option(
    "--bybit-min-volume-usd",
    type=float,
    default=50_000_000.0,
    show_default=True,
    help="Bybit universe filter: minimum 24h USD volume.",
)
def main(
    venue: str,
    days: int,
    top_n: int,
    timeframes: str,
    symbols: tuple[str, ...],
    bybit_min_volume_usd: float,
) -> None:
    """Backfill historical OHLCV + universe snapshot for VENUE."""
    tfs = [t.strip().lower() for t in timeframes.split(",") if t.strip()]
    for tf in tfs:
        if tf not in SUPPORTED_TIMEFRAMES:
            raise click.BadParameter(
                f"unsupported timeframe {tf!r}; pick from {SUPPORTED_TIMEFRAMES}"
            )
    # Run DB migrations BEFORE asyncio.run — Alembic's async env.py uses its
    # own asyncio.run() internally, which would otherwise nest event loops.
    init_db()
    asyncio.run(
        _run(
            venue=venue,
            days=days,
            top_n=top_n,
            timeframes=tfs,
            symbol_override=symbols if symbols else None,
            bybit_min_volume_usd=bybit_min_volume_usd,
        )
    )


if __name__ == "__main__":
    main()

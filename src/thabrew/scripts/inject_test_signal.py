"""Inject a synthetic trend signal into the paper-mode pipeline.

Used to exercise the Phase-5 plumbing while Strategy 1 is deferred. The
CLI constructs a `TrendSignal`, persists it, and drives it through the
risk manager → OrderManager → PaperClient end-to-end, exactly as the
real scanner would.

Usage::

    .venv/Scripts/python.exe -m thabrew.scripts.inject_test_signal \\
        --venue hyperliquid --symbol BTC --side long \\
        --entry 80000 --stop-pct 0.01 --tp-pct 0.02

This script does NOT touch any live exchange. It refuses to run if
`TRADING_MODE != paper` to avoid accidental wiring into the live tree.

**Universe snapshot refresh.** Before driving the signal through the
loop, the script fetches the current top-N universe from mainnet HL
and upserts a fresh `universe_snapshots` row for the tested symbol. This
ensures the risk manager's liquidity check sees representative mainnet
volumes, not a stale row that may have been seeded from testnet (see
`docs/05-api-integrations.md → Hyperliquid` endpoint policy).
"""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime

import click

from thabrew.config import configure_logging, get_logger, get_settings
from thabrew.data.hyperliquid_client import HyperliquidReadClient
from thabrew.execution.order_manager import OrderManager
from thabrew.execution.paper_client import PaperClient
from thabrew.runtime import TradeLoop, VenueDispatcher
from thabrew.runtime.trade_loop import make_trend_signal
from thabrew.storage.db import create_engine, dispose_engine, session_scope
from thabrew.storage.init import init_db
from thabrew.storage.models import UniverseSnapshot
from thabrew.storage.repositories import upsert_universe_snapshot

# Top-N universe refresh size — large enough that BTC/ETH/SOL/etc. all
# fit on a typical day. Cheap call.
_REFRESH_TOP_N = 30


async def _refresh_universe_for_symbol(
    read_client: HyperliquidReadClient,
    venue: str,
    symbol: str,
    log,
) -> float:
    """Fetch the current mainnet universe top-N and upsert a fresh
    snapshot row for `symbol`. Returns the symbol's 24h USD volume so the
    caller can print/assert on it. Raises ClickException if the symbol
    isn't in the top-N (caller can rerun with a larger refresh window or
    pick a different symbol)."""
    rows = await read_client.fetch_universe(top_n=_REFRESH_TOP_N)
    if not rows:
        raise click.ClickException(
            "Hyperliquid universe fetch returned no rows — info endpoint "
            "may be unreachable. Check your network."
        )
    snap_at = datetime.now(UTC).replace(microsecond=0)
    snaps = [
        UniverseSnapshot(
            snapshot_at=snap_at,
            venue=venue,
            symbol=row["symbol"],
            rank=i + 1,
            volume_24h_usd=row["volume_24h_usd"],
        )
        for i, row in enumerate(rows)
    ]
    async with session_scope() as session:
        await upsert_universe_snapshot(session, snaps)
    matched = next((r for r in rows if r["symbol"] == symbol), None)
    if matched is None:
        raise click.ClickException(
            f"symbol {symbol!r} not in top-{_REFRESH_TOP_N} on Hyperliquid; "
            "pick a higher-volume symbol or increase the refresh window."
        )
    vol = float(matched["volume_24h_usd"])
    log.info(
        "inject_test_signal_universe_refreshed venue=%s symbol=%s "
        "vol_24h_usd=%.0f rank=%d",
        venue, symbol, vol,
        next(i + 1 for i, r in enumerate(rows) if r["symbol"] == symbol),
    )
    return vol


async def _run(
    *,
    venue: str,
    symbol: str,
    side: str,
    entry: float,
    stop_pct: float,
    tp_pct: float,
    confidence: float,
) -> int:
    """Returns the intended process exit code."""
    settings = get_settings()
    configure_logging(
        "inject_test_signal", log_dir=settings.log_dir, level=settings.log_level,
    )
    log = get_logger("thabrew.scripts.inject_test_signal")

    if settings.trading_mode != "paper":
        raise click.ClickException(
            "TRADING_MODE must be 'paper' to inject a test signal. "
            f"Current TRADING_MODE={settings.trading_mode!r}. This script never "
            "touches the live exchange — to inject in paper mode, set "
            "TRADING_MODE=paper in .env."
        )

    create_engine(settings.database_url)
    try:
        # Read client always uses mainnet info (see HL read client docstring +
        # docs/05-api-integrations.md). The `testnet` kwarg is preserved for
        # backward compat but the endpoint stays mainnet.
        read_client = HyperliquidReadClient(testnet=settings.hyperliquid_testnet)

        # 1. Refresh the universe snapshot for the symbol so the risk
        # manager sees current mainnet liquidity, not a stale row.
        vol = await _refresh_universe_for_symbol(read_client, venue, symbol, log)
        click.echo(f"universe refreshed: {symbol} 24h_vol_usd=${vol:,.0f}")

        # 2. Build the paper venue + dispatcher + trade loop.
        paper_client = PaperClient(
            mid_provider=read_client,
            session_factory=session_scope,
            starting_equity_usd=settings.paper_starting_equity_usd,
            slippage_bps=settings.paper_slippage_bps,
        )
        await paper_client.rehydrate_from_db()

        order_manager = OrderManager(
            client=paper_client,
            session_factory=session_scope,
            paper=True,
        )
        dispatcher = VenueDispatcher(
            order_managers={venue: order_manager},
        )
        loop = TradeLoop(
            dispatcher=dispatcher,
            session_factory=session_scope,
            venues=[venue],
        )

        # 3. Drive a single signal through the pipeline.
        signal = make_trend_signal(
            venue=venue, symbol=symbol, side=side,
            entry_price=entry, stop_pct=stop_pct, tp_pct=tp_pct,
            confidence=confidence,
            indicators={"source": "inject_test_signal"},
        )
        log.info(
            "inject_test_signal_built signal_id=%s venue=%s symbol=%s side=%s "
            "entry=%.4f stop_pct=%.4f tp_pct=%.4f confidence=%.3f",
            signal.id, venue, symbol, side, entry, stop_pct, tp_pct, confidence,
        )
        outcome = await loop.process_signal(signal)
        log.info(
            "inject_test_signal_outcome signal=%s outcome=%s detail=%r",
            outcome.signal_id, outcome.outcome, outcome.detail,
        )

        # 4. Report.
        click.echo(f"outcome: {outcome.outcome}: {outcome.detail or 'placed'}")
        if outcome.outcome == "executed":
            # Print resulting paper state so the operator sees the fill.
            balance = await paper_client.get_balance()
            positions = paper_client.snapshot_positions()
            click.echo(
                f"paper equity: ${balance.equity:,.2f} "
                f"(start ${settings.paper_starting_equity_usd:,.2f}, "
                f"used_margin ${balance.used_margin:,.2f})"
            )
            for p in positions:
                click.echo(
                    f"paper position: {p.symbol} {p.side} qty={p.quantity:.6f} "
                    f"entry=${p.entry_price:,.2f} stop=${p.stop_price:,.2f} "
                    f"tp=${p.tp_price:,.2f}"
                )
            click.echo("OVERALL: PASS")
            return 0

        # Plumbing ran; risk manager / dispatcher rejected — informative
        # but not a PASS, since the operator's intent here is to validate
        # the full path including a paper fill.
        click.echo("OVERALL: FAIL")
        return 1
    finally:
        await dispose_engine()


@click.command()
@click.option("--venue", type=click.Choice(["hyperliquid"]), default="hyperliquid", show_default=True)
@click.option("--symbol", type=str, required=True)
@click.option("--side", type=click.Choice(["long", "short"]), required=True)
@click.option("--entry", type=float, required=True, help="Entry price reference (USD).")
@click.option("--stop-pct", type=float, default=0.01, show_default=True)
@click.option("--tp-pct", type=float, default=0.02, show_default=True)
@click.option(
    "--confidence",
    type=click.FloatRange(0.0, 1.0),
    default=0.65,
    show_default=True,
    help="LLM/strategy confidence in [0, 1]. Drives the sizing tier via "
    "docs/03-risk-rules.md. Values below 0.60 are rejected by the risk "
    "manager (LOW_CONFIDENCE).",
)
def main(
    venue: str, symbol: str, side: str, entry: float, stop_pct: float, tp_pct: float,
    confidence: float,
) -> None:
    """Inject a synthetic trend signal into the Phase-5 paper pipeline."""
    init_db()
    code = asyncio.run(
        _run(
            venue=venue, symbol=symbol, side=side,
            entry=entry, stop_pct=stop_pct, tp_pct=tp_pct,
            confidence=confidence,
        )
    )
    sys.exit(code)


if __name__ == "__main__":
    main()

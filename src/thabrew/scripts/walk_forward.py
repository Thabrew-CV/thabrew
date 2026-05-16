"""Walk-forward analysis CLI.

Usage:
    python -m thabrew.scripts.walk_forward --venue hyperliquid \
        --start 2023-01-01 --end 2024-12-31 --is-months 6 --oos-months 1
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import click

from thabrew.backtest.engine import BacktestParams
from thabrew.backtest.loader import load_candles, load_funding, load_universe
from thabrew.backtest.walk_forward import run_walk_forward
from thabrew.config import configure_logging, get_logger, get_settings
from thabrew.storage.db import create_engine, dispose_engine, session_scope
from thabrew.storage.init import init_db


async def _run(
    *, venue: str, start: datetime, end: datetime, top_n: int,
    is_months: int, oos_months: int, initial_equity: float,
    output_dir: Path, use_funding: bool,
) -> dict:
    settings = get_settings()
    configure_logging("walk_forward", log_dir=settings.log_dir, level=settings.log_level)
    log = get_logger("thabrew.scripts.walk_forward")

    create_engine(settings.database_url)
    try:
        async with session_scope() as session:
            symbols = await load_universe(session, venue, top_n=top_n)
            if not symbols:
                raise click.ClickException(
                    f"No universe snapshot for venue={venue}. Backfill first."
                )
            candles_4h = await load_candles(session, venue, symbols, "4h", start=start, end=end)
            candles_15m = await load_candles(session, venue, symbols, "15m", start=start, end=end)
            funding = (
                await load_funding(session, venue, symbols, start=start, end=end)
                if use_funding else None
            )

        common = set(candles_4h) & set(candles_15m)
        candles_4h = {s: candles_4h[s] for s in common}
        candles_15m = {s: candles_15m[s] for s in common}
        log.info("walk_forward_starting", n_symbols=len(common), is_months=is_months, oos_months=oos_months)

        result = run_walk_forward(
            candles_4h=candles_4h,
            candles_15m=candles_15m,
            venue=venue,
            funding=funding,
            params=BacktestParams(initial_equity=initial_equity),
            overall_start=start,
            overall_end=end,
            is_months=is_months,
            oos_months=oos_months,
        )
    finally:
        await dispose_engine()

    log.info(
        "walk_forward_complete",
        n_windows=len(result.windows),
        **{k: v for k, v in result.combined_summary.items() if isinstance(v, (int, float))},
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    ts_tag = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    per_window = output_dir / f"wf_windows_{venue}_{ts_tag}.json"
    combined_eq = output_dir / f"wf_equity_{venue}_{ts_tag}.csv"
    combined_sum = output_dir / f"wf_summary_{venue}_{ts_tag}.json"

    per_window.write_text(
        json.dumps(
            [
                {
                    "is_start": w.is_start.isoformat(),
                    "oos_start": w.is_end.isoformat(),
                    "oos_end": w.oos_end.isoformat(),
                    "summary": w.summary,
                }
                for w in result.windows
            ],
            indent=2, default=str,
        ),
        encoding="utf-8",
    )
    result.combined_equity_curve.to_csv(combined_eq, header=["equity"])
    combined_sum.write_text(
        json.dumps(result.combined_summary, indent=2, default=str),
        encoding="utf-8",
    )

    return {
        "n_windows": len(result.windows),
        "combined_summary": result.combined_summary,
        "windows_json": str(per_window),
        "equity_csv": str(combined_eq),
        "summary_json": str(combined_sum),
    }


@click.command()
@click.option("--venue", type=click.Choice(["hyperliquid", "bybit", "binance"]), required=True)
@click.option("--start", type=click.DateTime(formats=["%Y-%m-%d"]), required=True)
@click.option("--end", type=click.DateTime(formats=["%Y-%m-%d"]), required=True)
@click.option("--top-n", type=int, default=20, show_default=True)
@click.option("--is-months", type=int, default=6, show_default=True)
@click.option("--oos-months", type=int, default=1, show_default=True)
@click.option("--initial-equity", type=float, default=1000.0, show_default=True)
@click.option("--output-dir", type=click.Path(path_type=Path),
              default=Path("./backtest_results"), show_default=True)
@click.option("--use-funding/--no-use-funding", default=False, show_default=True)
def main(
    venue: str, start: datetime, end: datetime, top_n: int,
    is_months: int, oos_months: int, initial_equity: float,
    output_dir: Path, use_funding: bool,
) -> None:
    """Walk-forward analysis: rolling IS/OOS windows, OOS equity stitched."""
    init_db()
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    if end.tzinfo is None:
        end = end.replace(tzinfo=UTC)

    out = asyncio.run(
        _run(
            venue=venue, start=start, end=end, top_n=top_n,
            is_months=is_months, oos_months=oos_months,
            initial_equity=initial_equity, output_dir=output_dir,
            use_funding=use_funding,
        )
    )
    click.echo(json.dumps(out, indent=2, default=str))


if __name__ == "__main__":
    main()

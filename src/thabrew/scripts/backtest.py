"""Backtest CLI.

Usage:
    python -m thabrew.scripts.backtest --venue hyperliquid \
        --start 2023-01-01 --end 2024-12-31 --top-n 20

The CLI is a thin wrapper: it loads the universe + candles from the local
SQLite DB (so you must have run `backfill` first), runs the engine, and
prints a JSON summary + writes a trade ledger CSV.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import click
import pandas as pd

from thabrew.backtest.donchian_engine import (
    DonchianBacktestParams,
    run_donchian_backtest,
)
from thabrew.backtest.engine import BacktestParams, run_backtest
from thabrew.backtest.loader import load_candles, load_funding, load_universe
from thabrew.backtest.metrics import compute_summary
from thabrew.backtest.report import render_report
from thabrew.config import configure_logging, get_logger, get_settings
from thabrew.storage.db import create_engine, dispose_engine, session_scope
from thabrew.storage.init import init_db
from thabrew.strategies.donchian_rules import DonchianParams
from thabrew.strategies.trend_rules import TrendParams


async def _run(
    *,
    venue: str,
    start: datetime,
    end: datetime,
    top_n: int,
    output_dir: Path,
    initial_equity: float,
    use_funding: bool,
    trailing_activate_atr_mult: float = 1.5,
    trailing_atr_mult: float = 1.5,
    atr_tp_mult: float = 4.0,
    disable_trailing: bool = False,
    prev_breakout_bars: int = 2,
    use_regime_filter: bool = True,
    strategy: str = "trend",
    label: str = "",
) -> dict:
    settings = get_settings()
    configure_logging("backtest", log_dir=settings.log_dir, level=settings.log_level)
    log = get_logger("thabrew.scripts.backtest")

    create_engine(settings.database_url)
    try:
        async with session_scope() as session:
            symbols = await load_universe(session, venue, top_n=top_n)
            if not symbols:
                raise click.ClickException(
                    f"No universe snapshot found for venue={venue}. "
                    "Run `python -m thabrew.scripts.backfill --venue {venue}` first."
                )
            log.info("backtest_universe_loaded", venue=venue, n_symbols=len(symbols))

            candles_4h = await load_candles(
                session, venue, symbols, "4h", start=start, end=end
            )
            candles_15m = await load_candles(
                session, venue, symbols, "15m", start=start, end=end
            )
            # Daily candles for the regime filter (rule 7). Load the FULL
            # daily series — no window — so EMA200 is seeded by the time
            # the window's first 4h bar is evaluated.
            candles_1d = await load_candles(
                session, venue, symbols, "1d", start=None, end=end
            )
            funding = None
            if use_funding:
                funding = await load_funding(
                    session, venue, symbols, start=start, end=end
                )

        # Drop symbols missing either timeframe.
        common = set(candles_4h) & set(candles_15m)
        candles_4h = {s: candles_4h[s] for s in common}
        candles_15m = {s: candles_15m[s] for s in common}
        candles_1d = {s: candles_1d[s] for s in common if s in candles_1d}
        log.info(
            "backtest_candles_loaded",
            n_symbols=len(common),
            n_symbols_with_daily=len(candles_1d),
            sample_4h_rows={s: len(candles_4h[s]) for s in list(common)[:5]},
            sample_15m_rows={s: len(candles_15m[s]) for s in list(common)[:5]},
        )

        if strategy == "donchian":
            donchian_params = DonchianParams(
                use_daily_regime_filter=use_regime_filter,
            )
            d_params = DonchianBacktestParams(
                initial_equity=initial_equity,
                donchian_params=donchian_params,
            )
            log.info(
                "backtest_params",
                label=label or "default",
                strategy="donchian",
                use_daily_regime_filter=use_regime_filter,
                n_daily_series=len(candles_1d),
            )
            result = run_donchian_backtest(
                candles_4h=candles_4h,
                candles_15m=candles_15m,
                candles_1d=candles_1d if use_regime_filter else None,
                venue=venue,
                funding=funding,
                params=d_params,
                start=start,
                end=end,
            )
        else:
            # If disable_trailing is set, push the trailing activation threshold
            # so high it can never fire — effectively a hard fixed stop until TP.
            effective_activate = 1e9 if disable_trailing else trailing_activate_atr_mult
            trend_params = TrendParams(
                atr_tp_mult=atr_tp_mult,
                prev_breakout_bars=prev_breakout_bars,
                use_daily_regime_filter=use_regime_filter,
            )
            bt_params = BacktestParams(
                initial_equity=initial_equity,
                trailing_activate_atr_mult=effective_activate,
                trailing_atr_mult=trailing_atr_mult,
                trend_params=trend_params,
            )
            log.info(
                "backtest_params",
                label=label or "default",
                strategy="trend",
                trailing_activate_atr_mult=effective_activate,
                trailing_atr_mult=trailing_atr_mult,
                atr_tp_mult=atr_tp_mult,
                disable_trailing=disable_trailing,
                prev_breakout_bars=prev_breakout_bars,
                use_daily_regime_filter=use_regime_filter,
                n_daily_series=len(candles_1d),
            )
            result = run_backtest(
                candles_4h=candles_4h,
                candles_15m=candles_15m,
                candles_1d=candles_1d if use_regime_filter else None,
                venue=venue,
                funding=funding,
                params=bt_params,
                start=start,
                end=end,
            )
    finally:
        await dispose_engine()

    summary = compute_summary(result)
    log.info("backtest_complete", **{k: v for k, v in summary.items() if isinstance(v, (int, float))})

    # Write artefacts. Include the label in filenames for variant runs.
    output_dir.mkdir(parents=True, exist_ok=True)
    ts_tag = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    tag = f"{venue}_{label}_{ts_tag}" if label else f"{venue}_{ts_tag}"
    trades_path = output_dir / f"trades_{tag}.csv"
    equity_path = output_dir / f"equity_{tag}.csv"
    summary_path = output_dir / f"summary_{tag}.json"

    if result.trades:
        trades_df = pd.DataFrame(
            [
                {
                    "symbol": t.symbol, "venue": t.venue, "side": t.side,
                    "entry_time": t.entry_time, "entry_price": t.entry_price,
                    "exit_time": t.exit_time, "exit_price": t.exit_price,
                    "quantity": t.quantity, "leverage": t.leverage,
                    "notional_at_entry": t.notional_at_entry,
                    "pnl": t.pnl, "pnl_pct_of_equity": t.pnl_pct_of_equity,
                    "exit_reason": t.exit_reason, "confidence": t.confidence,
                }
                for t in result.trades
            ]
        )
        trades_df.to_csv(trades_path, index=False)
    result.equity_curve.to_csv(equity_path, header=["equity"])
    summary_path.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")

    # Compute BTC buy-and-hold benchmark over the window if BTC data exists.
    benchmark_pct: float | None = None
    btc_key = "BTC" if "BTC" in candles_4h else (
        "BTCUSDT" if "BTCUSDT" in candles_4h else None
    )
    if btc_key is not None:
        btc_df = candles_4h[btc_key]
        if len(btc_df) >= 2:
            first_close = float(btc_df["close"].iloc[0])
            last_close = float(btc_df["close"].iloc[-1])
            benchmark_pct = (last_close / first_close - 1.0) * 100

    title_label = f" [{label}]" if label else ""
    report_text = render_report(
        summary,
        title=f"Backtest{title_label}: {venue} {start.date()} to {end.date()}",
        benchmark_return_pct=benchmark_pct,
    )
    report_path = output_dir / f"report_{tag}.md"
    report_path.write_text(report_text, encoding="utf-8")

    return {
        "summary": summary,
        "n_trades": len(result.trades),
        "trades_csv": str(trades_path) if result.trades else None,
        "equity_csv": str(equity_path),
        "summary_json": str(summary_path),
        "report_md": str(report_path),
        "report_text": report_text,
    }


@click.command()
@click.option("--venue", type=click.Choice(["hyperliquid", "bybit", "binance"]), required=True,
              help="binance = backtest-data-only per docs/05-api-integrations.md.")
@click.option("--start", type=click.DateTime(formats=["%Y-%m-%d"]), required=True,
              help="Inclusive UTC start date.")
@click.option("--end", type=click.DateTime(formats=["%Y-%m-%d"]), required=True,
              help="Inclusive UTC end date.")
@click.option("--top-n", type=int, default=20, show_default=True,
              help="Use top-N symbols from the latest universe snapshot.")
@click.option("--initial-equity", type=float, default=1000.0, show_default=True)
@click.option("--output-dir", type=click.Path(path_type=Path),
              default=Path("./backtest_results"), show_default=True)
@click.option("--use-funding/--no-use-funding", default=False, show_default=True,
              help="Apply the funding-rate gate in entry rules (requires funding backfill).")
@click.option("--trailing-activate-atr", "trailing_activate_atr_mult",
              type=float, default=1.5, show_default=True,
              help="ATR multiple of favourable move before trailing stop activates.")
@click.option("--trailing-atr", "trailing_atr_mult",
              type=float, default=1.5, show_default=True,
              help="ATR multiple used as the trailing stop distance once active.")
@click.option("--atr-tp-mult", "atr_tp_mult",
              type=float, default=4.0, show_default=True,
              help="Take-profit distance in ATR multiples.")
@click.option("--disable-trailing/--enable-trailing", default=False, show_default=True,
              help="Disable the trailing stop entirely (initial stop + TP only).")
@click.option("--prev-breakout-bars", "prev_breakout_bars", type=int, default=2,
              show_default=True,
              help="Rule-3 tightening: N consecutive prev bars below EMA20 before breakout.")
@click.option("--regime-filter/--no-regime-filter", "use_regime_filter",
              default=True, show_default=True,
              help="Rule-7 daily EMA50/EMA200 regime filter.")
@click.option("--strategy", type=click.Choice(["trend", "donchian"]),
              default="trend", show_default=True,
              help="trend = EMA20-breakout (Strategy 1a-DEFERRED). "
                   "donchian = Donchian + chandelier (Strategy 1).")
@click.option("--label", type=str, default="",
              help="Label for artefact filenames (e.g. 'tuned', 'no-trailing').")
def main(
    venue: str, start: datetime, end: datetime, top_n: int,
    initial_equity: float, output_dir: Path, use_funding: bool,
    trailing_activate_atr_mult: float, trailing_atr_mult: float,
    atr_tp_mult: float, disable_trailing: bool,
    prev_breakout_bars: int, use_regime_filter: bool,
    strategy: str, label: str,
) -> None:
    """Run the trend strategy backtest on stored candles."""
    init_db()
    # Click parses naive datetimes; treat as UTC.
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    if end.tzinfo is None:
        end = end.replace(tzinfo=UTC)

    artefacts = asyncio.run(
        _run(
            venue=venue, start=start, end=end, top_n=top_n,
            output_dir=output_dir, initial_equity=initial_equity,
            use_funding=use_funding,
            trailing_activate_atr_mult=trailing_activate_atr_mult,
            trailing_atr_mult=trailing_atr_mult,
            atr_tp_mult=atr_tp_mult,
            disable_trailing=disable_trailing,
            prev_breakout_bars=prev_breakout_bars,
            use_regime_filter=use_regime_filter,
            strategy=strategy,
            label=label,
        )
    )
    # Print the readable report to stdout. We use sys.stdout.write with
    # explicit utf-8 because Windows' default cp1252 console can't render
    # the unicode characters in the report.
    import sys
    text = artefacts.pop("report_text")
    try:
        sys.stdout.write(text + "\n")
    except UnicodeEncodeError:
        sys.stdout.write(text.encode("ascii", "replace").decode("ascii") + "\n")
    click.echo("\nArtefacts:")
    click.echo(json.dumps(artefacts, indent=2, default=str))


if __name__ == "__main__":
    main()

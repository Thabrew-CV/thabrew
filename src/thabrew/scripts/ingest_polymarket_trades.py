"""Research Track B -- read-only Polymarket trade-history ingester.

Acquires the raw on-chain trade dataset the **frozen** Track B plan
(`docs/research/track-b-whale-persistence-prereg.md`) will later
analyse. This script does **acquisition only**: it deliberately does
NOT compute cohorts, win-rates, persistence, or any P1/P2 split --
running analysis here would defeat the pre-registration discipline
(Sec.0, Sec.7). The analysis harness is a separate, later step that
consumes this JSONL.

Zero auth, zero capital, zero trading. Output is appended JSONL under
`data/research/polymarket/` which is git-ignored (`.gitignore` `/data/`)
-- raw trade dumps never enter version control.

Run:

    .venv/Scripts/python.exe -m thabrew.scripts.ingest_polymarket_trades --once
    .venv/Scripts/python.exe -m thabrew.scripts.ingest_polymarket_trades \
        --market <slug-or-condition-id>
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import click

from thabrew.data.polymarket_data_api import PolymarketDataApiClient

_log = logging.getLogger(__name__)

_OUT_DIR = Path("data/research/polymarket")


async def _run(market: str | None, once: bool) -> None:
    _OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = _OUT_DIR / f"trades-{datetime.now(UTC):%Y%m%d}.jsonl"
    _log.info(
        "track_b_ingest_start market=%s out=%s (acquisition only -- no "
        "analysis here; analysis is the frozen Track B plan)",
        market or "<all>", out_path,
    )
    client = PolymarketDataApiClient()
    try:
        trades = await client.iter_trades(market=market)
        with out_path.open("a", encoding="utf-8") as fh:
            for t in trades:
                fh.write(
                    json.dumps(
                        {**t.model_dump(), "timestamp": t.timestamp.isoformat()},
                        separators=(",", ":"),
                    )
                    + "\n"
                )
        _log.info("track_b_ingest_done trades_written=%d", len(trades))
        if not once:
            _log.info(
                "track_b_ingest single-pass complete; scheduling/backfill "
                "loop is a later step once the source is validated live"
            )
    finally:
        await client.aclose()


@click.command()
@click.option("--market", type=str, default=None,
              help="Restrict to one market slug / condition id. Omit = all.")
@click.option("--once", is_flag=True, default=False,
              help="Single pull then exit (smoke / manual inspection).")
def main(market: str | None, once: bool) -> None:
    """Ingest Polymarket trade history (read-only; acquisition only)."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    asyncio.run(_run(market, once))


if __name__ == "__main__":
    main()

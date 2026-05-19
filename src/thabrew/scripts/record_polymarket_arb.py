"""Research Track A — read-only negative-spread opportunity recorder.

Implements the data-collection half of the **frozen** plan in
`docs/research/track-a-structural-arbitrage.md` (§5 detection, §6
pre-registered gate, §8 next step). It is a *measurement* tool: it
records, over a window, every negative-spread opportunity it could have
acted on, priced against the live L2 book **minus the full §3 friction
model**, so the §6 verdict can be computed later from real data rather
than narrative.

**Zero auth, zero capital, zero trading.** Gamma + CLOB public reads
only. Output is appended JSONL under ``data/research/polymarket/`` —
which is git-ignored (`.gitignore` `/data/`), so raw market dumps never
enter version control.

Run:

    .venv/Scripts/python.exe -m thabrew.scripts.record_polymarket_arb --once
    .venv/Scripts/python.exe -m thabrew.scripts.record_polymarket_arb \
        --window-hours 720 --interval-seconds 300

The friction constants below are the **pre-registered** §3 defaults.
Every run logs them up front; changing them is a Track A §10 amendment,
not a casual flag-flip.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import click

from thabrew.data.polymarket_clob import OrderBook, PolymarketClobReadClient
from thabrew.data.polymarket_gamma import GammaMarket, PolymarketGammaClient

_log = logging.getLogger(__name__)

# ── Pre-registered §3 friction model + §5 gate (Track A) ────────────────────
# NOTE: docs/08 cites 2% taker; the schedule has changed before — this is
# the conservative pre-registered prior, not a verified-live number.
FEE_PER_LEG = 0.02
GAS_AMORTISED_USD = 0.05            # merge+redeem on-chain, per pair, amortised
RESOLUTION_HAIRCUT = 0.02           # §3.6 — the "+$1 is not guaranteed" haircut
MIN_NET_EDGE = 0.015               # §5 / docs/02 Strategy 3 — ≥1.5% after frictions
MIN_ANNUALISED_EDGE = 0.20         # §3.5 opportunity-cost floor (20%/yr)
MIN_DEPTH_USD = 20.0               # §3.2 — fillable depth at the favourable ask
# Canonical risk gates — docs/03-risk-rules.md Part B (NOT stale docs/08).
MIN_VOLUME_24H_USD = 50_000.0
MIN_HOURS_TO_RESOLUTION = 1.0
MAX_DAYS_TO_RESOLUTION = 180.0

_OUT_DIR = Path("data/research/polymarket")


@dataclass(frozen=True)
class EdgeResult:
    has_edge: bool
    gross_edge: float
    net_edge: float
    annualised_edge: float
    yes_ask: float
    no_ask: float
    fillable_depth_usd: float
    reason: str


def market_is_eligible(
    m: GammaMarket,
    *,
    now: datetime,
    min_volume: float = MIN_VOLUME_24H_USD,
    min_hours: float = MIN_HOURS_TO_RESOLUTION,
    max_days: float = MAX_DAYS_TO_RESOLUTION,
) -> bool:
    """Canonical risk-rule pre-filter (docs/03 Part B). Pure + sync."""
    if m.closed or not m.active or not m.is_binary():
        return False
    if m.volume_24h_usd is None or m.volume_24h_usd < min_volume:
        return False
    if m.end_date is None:
        return False
    hours = (m.end_date - now).total_seconds() / 3600.0
    return not (hours < min_hours or hours > max_days * 24.0)


def negative_spread_edge(
    yes_book: OrderBook,
    no_book: OrderBook,
    *,
    hours_to_resolution: float,
    fee_per_leg: float = FEE_PER_LEG,
    gas_amortised: float = GAS_AMORTISED_USD,
    resolution_haircut: float = RESOLUTION_HAIRCUT,
    min_net_edge: float = MIN_NET_EDGE,
    min_annualised: float = MIN_ANNUALISED_EDGE,
    min_depth_usd: float = MIN_DEPTH_USD,
) -> EdgeResult:
    """The §2.1 + §3 math, pure + sync so it is fixture-unit-testable.

    A complementary pair pays exactly $1 at resolution; the cost is
    yes_ask + no_ask. Net edge subtracts both-leg fees, amortised gas,
    and the resolution-risk haircut, then is annualised over the
    capital-lock horizon (§3.5).
    """
    ya = yes_book.best_ask()
    na = no_book.best_ask()
    if ya is None or na is None:
        return EdgeResult(False, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, "no_two_sided_book")

    yes_ask, no_ask = ya.price, na.price
    cost_pair = yes_ask + no_ask
    gross_edge = 1.0 - cost_pair
    fees = (yes_ask + no_ask) * fee_per_leg
    net_edge = gross_edge - fees - gas_amortised - resolution_haircut

    days = max(hours_to_resolution, 1e-9) / 24.0
    annualised = (net_edge / cost_pair) * (365.0 / days) if cost_pair > 0 else 0.0

    fillable = min(
        yes_book.depth_usd_at_or_below(yes_ask),
        no_book.depth_usd_at_or_below(no_ask),
    )

    if net_edge < min_net_edge:
        reason = "net_edge_below_floor"
    elif annualised < min_annualised:
        reason = "annualised_below_floor"
    elif fillable < min_depth_usd:
        reason = "insufficient_depth"
    else:
        reason = "eligible"

    return EdgeResult(
        has_edge=(reason == "eligible"),
        gross_edge=round(gross_edge, 6),
        net_edge=round(net_edge, 6),
        annualised_edge=round(annualised, 6),
        yes_ask=yes_ask,
        no_ask=no_ask,
        fillable_depth_usd=round(fillable, 4),
        reason=reason,
    )


async def _run(
    window_hours: float,
    interval_seconds: float,
    once: bool,
    max_markets: int,
) -> None:
    _OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = _OUT_DIR / f"arb_snapshots-{datetime.now(UTC):%Y%m%d}.jsonl"

    _log.info(
        "track_a_recorder_start frozen_params fee_per_leg=%.4f gas=%.4f "
        "haircut=%.4f min_net_edge=%.4f min_annualised=%.4f min_depth=%.1f "
        "min_vol=%.0f window_hours=%.1f interval_s=%.0f out=%s",
        FEE_PER_LEG, GAS_AMORTISED_USD, RESOLUTION_HAIRCUT, MIN_NET_EDGE,
        MIN_ANNUALISED_EDGE, MIN_DEPTH_USD, MIN_VOLUME_24H_USD,
        window_hours, interval_seconds, out_path,
    )

    gamma = PolymarketGammaClient()
    clob = PolymarketClobReadClient()
    deadline = datetime.now(UTC) + timedelta(hours=window_hours)

    try:
        while True:
            tick_started = datetime.now(UTC)
            await _tick(gamma, clob, out_path, now=tick_started, max_markets=max_markets)
            if once or datetime.now(UTC) >= deadline:
                break
            await asyncio.sleep(interval_seconds)
    finally:
        await gamma.aclose()
        await clob.aclose()


async def _tick(
    gamma: PolymarketGammaClient,
    clob: PolymarketClobReadClient,
    out_path: Path,
    *,
    now: datetime,
    max_markets: int,
) -> None:
    markets = await gamma.fetch_active_markets()
    eligible = [m for m in markets if market_is_eligible(m, now=now)]
    if max_markets > 0:
        eligible = eligible[:max_markets]
    _log.info(
        "track_a_tick markets=%d eligible=%d (cap=%s)",
        len(markets), len(eligible), max_markets or "none",
    )

    opportunities = 0
    with out_path.open("a", encoding="utf-8") as fh:
        for m in eligible:
            yes_book = await clob.fetch_book(m.token_ids[0])
            no_book = await clob.fetch_book(m.token_ids[1])
            if yes_book is None or no_book is None:
                continue
            hours = (m.end_date - now).total_seconds() / 3600.0 if m.end_date else 0.0
            edge = negative_spread_edge(yes_book, no_book, hours_to_resolution=hours)
            # Record EVERY evaluated market (not just hits) so the §6
            # base-rate / sample-size math is honest, not cherry-picked.
            row = {
                "ts": now.isoformat(),
                "slug": m.slug,
                "question": m.question,
                "volume_24h_usd": m.volume_24h_usd,
                "hours_to_resolution": round(hours, 3),
                **asdict(edge),
            }
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
            if edge.has_edge:
                opportunities += 1
                _log.info(
                    "track_a_opportunity slug=%s net_edge=%.4f ann=%.3f depth=%.1f",
                    m.slug, edge.net_edge, edge.annualised_edge,
                    edge.fillable_depth_usd,
                )
    _log.info("track_a_tick_done opportunities=%d", opportunities)


@click.command()
@click.option("--window-hours", type=float, default=720.0, show_default=True,
              help="Total observation window W (Track A §6). Default 30 days.")
@click.option("--interval-seconds", type=float, default=300.0, show_default=True,
              help="Seconds between snapshot ticks.")
@click.option("--once", is_flag=True, default=False,
              help="Single tick then exit (smoke / manual inspection).")
@click.option("--max-markets", type=int, default=0, show_default=True,
              help="Cap eligible markets evaluated per tick (0 = no cap). "
                   "Use a small value for a fast smoke; leave 0 for the "
                   "real Track A window.")
def main(
    window_hours: float, interval_seconds: float, once: bool, max_markets: int
) -> None:
    """Record Track A negative-spread opportunities (read-only)."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    asyncio.run(_run(window_hours, interval_seconds, once, max_markets))


if __name__ == "__main__":
    main()

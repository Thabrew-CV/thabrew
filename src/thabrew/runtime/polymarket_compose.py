"""Polymarket runtime composition helpers (Phase 7.5 step 5 wiring).

The testable building blocks that `main.py` assembles when POLYMARKET
credentials are present:

  - `load_open_polymarket_positions` — open positions from the DB as the
    risk manager's `OpenPolymarketPositionView` list.
  - `GammaResolver` — slug -> GammaMarket (TTL-cached) and
    (slug, outcome) -> token_id, used by both the account-state provider
    (market context) and the trading client's token resolver.
  - `book_depth_usd` — USD asks fillable at/below a max price.
  - `make_arb_on_opportunity` — the arb-scanner callback: size a pair to
    equal shares within caps + depth, enforce the 2-concurrent-arb cap,
    and execute both legs through the PolymarketExecutor.

`main.py` keeps only the thin credential-gated glue; the live HL bot is
untouched when creds are absent.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.data.polymarket_clob import PolymarketClobReadClient
from thabrew.data.polymarket_gamma import GammaMarket, PolymarketGammaClient
from thabrew.runtime.polymarket_executor import PolymarketExecutor
from thabrew.storage.models import PolymarketPosition
from thabrew.storage.schemas import OpenPolymarketPositionView
from thabrew.strategies.polymarket_arb_scanner import (
    PolymarketArbOpportunity,
    build_arb_legs,
)

_log = logging.getLogger(__name__)


async def load_open_polymarket_positions(
    session_factory: async_sessionmaker[AsyncSession] | Callable[[], object],
    *,
    paper: bool,
) -> list[OpenPolymarketPositionView]:
    """Open Polymarket positions for the active mode, shaped for the risk
    manager's portfolio checks (count, exposure, duplicate, self-hedge)."""
    async with session_factory() as session:
        q = (
            select(PolymarketPosition)
            .where(PolymarketPosition.status == "open")
            .where(PolymarketPosition.paper == paper)
        )
        rows = (await session.execute(q)).scalars().all()
    out: list[OpenPolymarketPositionView] = []
    for r in rows:
        if r.outcome not in ("yes", "no") or (r.usdc_in or 0) <= 0:
            continue
        out.append(
            OpenPolymarketPositionView(
                market_slug=r.market_slug,
                outcome=r.outcome,  # type: ignore[arg-type]
                usdc_in=float(r.usdc_in),
            )
        )
    return out


def book_depth_usd(
    clob_book, max_price: float,
) -> float:
    """USD of asks fillable at/below `max_price` (0.0 when no book)."""
    if clob_book is None:
        return 0.0
    return clob_book.depth_usd_at_or_below(max_price)


class GammaResolver:
    """slug -> GammaMarket with a short TTL cache, plus token resolution.

    Backs both the account-state provider (volume / resolution / token)
    and the trading client's token resolver. One Gamma fetch per TTL
    serves a burst of lookups.
    """

    def __init__(
        self,
        gamma: PolymarketGammaClient,
        *,
        ttl_seconds: float = 30.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._gamma = gamma
        self._ttl = ttl_seconds
        self._clock = clock or (lambda: datetime.now(UTC).timestamp())
        self._cache: dict[str, GammaMarket] = {}
        self._fetched_at = 0.0

    async def _refresh(self) -> None:
        now = self._clock()
        if self._cache and now - self._fetched_at <= self._ttl:
            return
        try:
            markets = await self._gamma.fetch_active_markets()
        except Exception as exc:  # pragma: no cover - defensive
            _log.warning("gamma_resolver_refresh_failed err=%s", exc)
            return
        self._cache = {m.slug: m for m in markets}
        self._fetched_at = now

    async def resolve_market(self, slug: str) -> GammaMarket | None:
        await self._refresh()
        return self._cache.get(slug)

    async def resolve_token(self, slug: str, outcome: str) -> str | None:
        m = await self.resolve_market(slug)
        if m is None or not m.is_binary():
            return None
        idx = 0 if outcome == "yes" else 1
        try:
            return m.token_ids[idx]
        except IndexError:  # pragma: no cover - is_binary guards this
            return None


def make_arb_on_opportunity(
    *,
    executor: PolymarketExecutor,
    open_arb_count_provider: Callable[[], Awaitable[int]],
    per_position_cap_usd: float,
    max_concurrent_arbs: int = 2,
    pair_budget_provider: Callable[[], Awaitable[float]] | None = None,
) -> Callable[[PolymarketArbOpportunity], Awaitable[None]]:
    """Build the arb-scanner `on_opportunity` callback.

    Sizes the pair to equal whole shares within (a) the per-position USD
    cap on the costlier leg, (b) the fillable book depth, and (c) — when a
    `pair_budget_provider` is wired — the USD available for the COMBINED
    pair (yes+no legs). The runtime sets that budget to the wallet's
    exposure allowance (40% of live pUSD balance), so the arb sizes to what
    the risk gate will actually approve instead of computing a leg the
    on-chain order can't pay for, then getting rejected (audit H1). Enforces
    the 2-concurrent-arb cap (docs/08 Strategy B) and executes both legs via
    the executor (both flagged is_hedge_leg so the self-hedge guard allows
    the pair).
    """

    async def on_opportunity(opp: PolymarketArbOpportunity) -> None:
        open_arbs = await open_arb_count_provider()
        if open_arbs >= max_concurrent_arbs:
            _log.info(
                "pm_arb_skipped_cap open=%d cap=%d slug=%s",
                open_arbs, max_concurrent_arbs, opp.market_slug,
            )
            return
        costly_ask = max(opp.yes_ask, opp.no_ask)
        pair_ask = opp.yes_ask + opp.no_ask
        if costly_ask <= 0 or pair_ask <= 0:
            return
        # Whole shares bounded by the per-leg cap and fillable depth (the
        # min of both legs, already in the opp).
        cap_shares = math.floor(per_position_cap_usd / costly_ask)
        depth_shares = math.floor(opp.fillable_depth_usd / costly_ask)
        shares = min(cap_shares, depth_shares)
        # The arb buys BOTH legs, so the combined cost ≈ shares * (yes+no).
        # Bound it to the wallet's exposure budget (audit H1) so the pair is
        # sized to what the risk gate will approve.
        if pair_budget_provider is not None:
            budget = await pair_budget_provider()
            shares = min(shares, math.floor(budget / pair_ask))
        if shares < 5:  # Polymarket protocol minimum
            _log.info(
                "pm_arb_skipped_min_shares shares=%d slug=%s",
                shares, opp.market_slug,
            )
            return
        signal_id = f"arb:{opp.market_slug}:{int(datetime.now(UTC).timestamp())}"
        yes_leg, no_leg = build_arb_legs(opp, shares=shares, signal_id=signal_id)
        # Execute YES then NO. Both legs go through the same risk gate.
        await executor.execute(yes_leg)
        await executor.execute(no_leg)

    return on_opportunity


def _as_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def pm_book_equity(balance_usd: float, open_positions) -> float:
    """Total Polymarket book value = spendable pUSD + cost-basis of open
    positions. Cost-basis (not live marks) keeps this a dependency-free,
    conservative drawdown basis: a loser only dents equity once it resolves
    and the cash fails to return; a winner lifts it on redemption."""
    deployed = sum(float(getattr(p, "usdc_in", 0.0) or 0.0) for p in open_positions)
    return max(0.0, float(balance_usd)) + deployed


async def resolve_pm_equity_rails(
    session_factory,
    *,
    equity: float,
    now: datetime,
    throttle_seconds: float = 300.0,
) -> tuple[float, float]:
    """Persist + read the PM book's equity curve (``system_events`` kind
    ``pm_equity``) to derive the high-water mark and the UTC-day-open equity.

    This drives the Polymarket drawdown + daily-loss rails (rules 12/13) off
    the **PM book**, independent of the Hyperliquid book (two-projects
    doctrine; audit CR2/H3). Returns ``(high_water_mark, daily_start)``, both
    floored to the current equity so the rails can't false-trip on an empty
    history. A snapshot is written at most once per ``throttle_seconds``.
    """
    from thabrew.storage.models import SystemEvent
    from thabrew.storage.system_events import write_system_event

    now = _as_utc(now)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    async with session_factory() as s:
        rows = (await s.execute(
            select(SystemEvent)
            .where(SystemEvent.kind == "pm_equity")
            .order_by(SystemEvent.ts.asc())
        )).scalars().all()

    equities = [
        float(r.payload["equity"])
        for r in rows
        if r.payload and "equity" in r.payload
    ]
    hwm = max([equity, *equities]) if equities else equity
    day_open = equity
    for r in rows:
        if r.payload and "equity" in r.payload and _as_utc(r.ts) <= day_start:
            day_open = float(r.payload["equity"])
    latest_ts = _as_utc(rows[-1].ts) if rows else None
    if latest_ts is None or (now - latest_ts).total_seconds() >= throttle_seconds:
        await write_system_event(
            session_factory, kind="pm_equity", severity="info",
            source="pm_equity", payload={"equity": equity}, logger=_log,
        )
    return (hwm if hwm > 0 else equity), (day_open if day_open > 0 else equity)


def make_clob_read_client() -> PolymarketClobReadClient:
    return PolymarketClobReadClient()


def make_shadow_on_opportunity(
    session_factory: async_sessionmaker[AsyncSession] | Callable[[], object],
) -> Callable[[PolymarketArbOpportunity], Awaitable[None]]:
    """Build an observe-only arb callback (2026-05-23 pivot).

    Records each detected opportunity to ``system_events`` (kind
    ``pm_arb_shadow``) and logs it — but places **no order, touches no
    money, needs no credentials.** This is how we PROVE the structural-arb
    edge actually appears live (and at what frequency/size) before funding
    the wallet — the validation step we skipped on Hyperliquid.
    """
    from thabrew.storage.system_events import write_system_event

    async def on_opportunity(opp: PolymarketArbOpportunity) -> None:
        _log.info(
            "pm_arb_shadow slug=%s net_edge=%.4f ann=%.3f depth_usd=%.1f "
            "hours=%.1f conf=%.3f",
            opp.market_slug, opp.net_edge, opp.annualised_edge,
            opp.fillable_depth_usd, opp.hours_to_resolution, opp.confidence,
        )
        await write_system_event(
            session_factory,
            kind="pm_arb_shadow",
            severity="info",
            source="pm_arb_shadow",
            payload={
                "market_slug": opp.market_slug,
                "question": opp.question,
                "net_edge": opp.net_edge,
                "annualised_edge": opp.annualised_edge,
                "fillable_depth_usd": opp.fillable_depth_usd,
                "hours_to_resolution": opp.hours_to_resolution,
                "yes_ask": opp.yes_ask,
                "no_ask": opp.no_ask,
                "confidence": opp.confidence,
            },
            logger=_log,
        )

    return on_opportunity


__all__ = [
    "GammaResolver",
    "book_depth_usd",
    "load_open_polymarket_positions",
    "make_arb_on_opportunity",
    "make_clob_read_client",
    "make_shadow_on_opportunity",
    "pm_book_equity",
    "resolve_pm_equity_rails",
]

"""Strategy 3 — Polymarket structural-arbitrage scanner (Phase 7.5).

docs/02-strategies.md → Strategy 3; docs/08 → Strategy B. Pure math, no
LLM, no Telegram approval — a negative-spread pair (buy YES + buy NO for
< $1 combined, after frictions) is a deterministic edge the risk manager
approves and the bot executes.

This module is **detection + leg construction**. It reuses the *frozen*
Track A friction model (`negative_spread_edge`, `market_is_eligible`,
`docs/research/track-a-structural-arbitrage.md`) so the live scanner and
the research recorder share one source of truth for the edge math — they
must never drift. Execution + the 2-concurrent-arb cap are wired by the
runtime (Phase 7.5 step 5/6); the scanner emits opportunities through an
`on_opportunity` callback.

An arb is two legs on the *same market* (YES and NO), which the risk
manager would normally reject as a self-hedge — so both legs are built
with `is_hedge_leg=True`. Equal SHARE counts on both legs guarantee the
$1 resolution payout, so each leg's `position_size_usd = shares * ask`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from thabrew.data.polymarket_clob import OrderBook
from thabrew.scripts.record_polymarket_arb import (
    market_is_eligible,
    negative_spread_edge,
)
from thabrew.storage.schemas import ProposedPolymarketOrder

_log = logging.getLogger(__name__)

_DEFAULT_SCAN_INTERVAL_S = 60.0


@dataclass(frozen=True)
class PolymarketArbOpportunity:
    """A negative-spread opportunity that cleared the frozen Track A gate."""

    market_slug: str
    question: str
    yes_token_id: str
    no_token_id: str
    yes_ask: float
    no_ask: float
    net_edge: float
    annualised_edge: float
    fillable_depth_usd: float
    hours_to_resolution: float
    confidence: float


def confidence_for_edge(net_edge: float) -> float:
    """Deterministic edge → confidence tier (docs/03-risk-rules.md §
    "Polymarket arb scanner": ~2pp net edge → 0.70 tier, ~5pp → 0.85).

    Linear between those anchors; clamped to [0.70, 0.85]. We don't claim
    >0.85 even on fat edges — execution + resolution risk remain.
    """
    lo_edge, lo_conf = 0.02, 0.70
    hi_edge, hi_conf = 0.05, 0.85
    if net_edge <= lo_edge:
        return lo_conf
    if net_edge >= hi_edge:
        return hi_conf
    frac = (net_edge - lo_edge) / (hi_edge - lo_edge)
    return round(lo_conf + frac * (hi_conf - lo_conf), 4)


def build_arb_legs(
    opp: PolymarketArbOpportunity,
    *,
    shares: int,
    signal_id: str,
) -> tuple[ProposedPolymarketOrder, ProposedPolymarketOrder]:
    """Build the two ProposedPolymarketOrder legs (YES + NO) for an arb.

    Equal `shares` on both legs gives the guaranteed $1/pair payout, so
    each leg's USD size is `shares * leg_ask`. Both legs carry
    `is_hedge_leg=True` so the risk manager's self-hedge guard allows the
    opposite-outcome pair on the same market. Target exit is 1.0 — an arb
    is held to resolution (the winning leg pays $1), not flipped.
    """
    yes = ProposedPolymarketOrder(
        signal_id=signal_id,
        market_slug=opp.market_slug,
        outcome="yes",
        max_entry_price=opp.yes_ask,
        target_exit_price=1.0,
        position_size_usd=round(shares * opp.yes_ask, 6),
        source_strategy="polymarket_arb",
        confidence=opp.confidence,
        token_id=opp.yes_token_id,
        market_question=opp.question,
        is_hedge_leg=True,
    )
    no = ProposedPolymarketOrder(
        signal_id=signal_id,
        market_slug=opp.market_slug,
        outcome="no",
        max_entry_price=opp.no_ask,
        target_exit_price=1.0,
        position_size_usd=round(shares * opp.no_ask, 6),
        source_strategy="polymarket_arb",
        confidence=opp.confidence,
        token_id=opp.no_token_id,
        market_question=opp.question,
        is_hedge_leg=True,
    )
    return yes, no


# Protocols for the injected read clients (structural — the real Gamma /
# CLOB read clients satisfy these; tests inject fakes).
class _GammaLike:
    async def fetch_active_markets(self) -> list: ...  # pragma: no cover


class _ClobLike:
    async def fetch_book(self, token_id: str) -> OrderBook | None: ...  # pragma: no cover


OnOpportunity = Callable[[PolymarketArbOpportunity], Awaitable[None]]


class PolymarketArbScanner:
    """Scans the eligible Polymarket universe for negative-spread arbs."""

    def __init__(
        self,
        *,
        gamma: _GammaLike,
        clob: _ClobLike,
        on_opportunity: OnOpportunity | None = None,
        scan_interval_s: float = _DEFAULT_SCAN_INTERVAL_S,
        max_markets_per_tick: int = 0,   # 0 = no cap
        time_provider: Callable[[], datetime] | None = None,
    ) -> None:
        self._gamma = gamma
        self._clob = clob
        self._on_opportunity = on_opportunity
        self._interval = scan_interval_s
        self._max_markets = max_markets_per_tick
        self._now = time_provider or (lambda: datetime.now(UTC))

    async def scan_once(self) -> list[PolymarketArbOpportunity]:
        """One scan pass: filter eligible markets, price each pair against
        the live L2 book, return the opportunities that cleared the gate.
        Fires `on_opportunity` for each (best-effort)."""
        now = self._now()
        markets = await self._gamma.fetch_active_markets()
        eligible = [m for m in markets if market_is_eligible(m, now=now)]
        if self._max_markets > 0:
            eligible = eligible[: self._max_markets]
        _log.info(
            "pm_arb_tick markets=%d eligible=%d", len(markets), len(eligible),
        )

        opps: list[PolymarketArbOpportunity] = []
        for m in eligible:
            yes_book = await self._clob.fetch_book(m.token_ids[0])
            no_book = await self._clob.fetch_book(m.token_ids[1])
            if yes_book is None or no_book is None:
                continue
            hours = (
                (m.end_date - now).total_seconds() / 3600.0 if m.end_date else 0.0
            )
            edge = negative_spread_edge(
                yes_book, no_book, hours_to_resolution=hours,
            )
            if not edge.has_edge:
                continue
            opp = PolymarketArbOpportunity(
                market_slug=m.slug,
                question=m.question,
                yes_token_id=m.token_ids[0],
                no_token_id=m.token_ids[1],
                yes_ask=edge.yes_ask,
                no_ask=edge.no_ask,
                net_edge=edge.net_edge,
                annualised_edge=edge.annualised_edge,
                fillable_depth_usd=edge.fillable_depth_usd,
                hours_to_resolution=round(hours, 3),
                confidence=confidence_for_edge(edge.net_edge),
            )
            opps.append(opp)
            _log.info(
                "pm_arb_opportunity slug=%s net_edge=%.4f conf=%.3f depth=%.1f",
                opp.market_slug, opp.net_edge, opp.confidence,
                opp.fillable_depth_usd,
            )
            if self._on_opportunity is not None:
                try:
                    await self._on_opportunity(opp)
                except Exception as exc:  # pragma: no cover - defensive
                    _log.error(
                        "pm_arb_on_opportunity_failed slug=%s err=%s",
                        opp.market_slug, exc,
                    )
        _log.info("pm_arb_tick_done opportunities=%d", len(opps))
        return opps

    async def run(self, *, stop_event: asyncio.Event | None = None) -> None:
        """Scan forever on the configured interval until cancelled."""
        _log.info("pm_arb_scanner_starting interval_s=%.0f", self._interval)
        while True:
            if stop_event is not None and stop_event.is_set():
                return
            try:
                await self.scan_once()
            except Exception as exc:  # pragma: no cover - defensive
                _log.error("pm_arb_scan_error err=%s", exc)
            await asyncio.sleep(self._interval)


__all__ = [
    "OnOpportunity",
    "PolymarketArbOpportunity",
    "PolymarketArbScanner",
    "build_arb_legs",
    "confidence_for_edge",
]

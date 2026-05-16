"""Trade loop — Phase 5 signal-to-order pipeline.

Composes:
    scanner.scan_trend() → ProposedOrder → risk.evaluate_perp_order()
      → VenueDispatcher.order_manager_for(venue).place(approved)

Runs the trend scanner on a fixed cadence (default 15 min) and routes
every produced signal through the risk manager. Risk-rejected proposals
are persisted via the Signal table; risk-approved proposals are placed.

Strategy 1 is currently deferred (`docs/02-strategies.md`) so this loop
typically produces zero signals at runtime. The plumbing is exercised
via `thabrew.scripts.inject_test_signal`, which builds a TrendSignal
out-of-band and feeds it through the same `process_signal` path. Phase
5b — when a successor strategy lands — flips this to a real signal
stream with no change required here.

Volume context for the risk manager is loaded from the latest universe
snapshot for the symbol. If a symbol is not in the snapshot, we fall
back to risk-rejecting on INSUFFICIENT_LIQUIDITY by reporting zero
volume, which is the safe default.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.risk.manager import RiskConfig, evaluate_perp_order
from thabrew.runtime.account_state import build_account_state
from thabrew.runtime.dispatcher import UnknownVenue, VenueDispatcher
from thabrew.storage.models import Signal, UniverseSnapshot
from thabrew.storage.schemas import (
    ApprovedOrder,
    OrderPlacementError,
    ProposedOrder,
    RejectedOrder,
    TrendSignal,
)
from thabrew.strategies.trend_scanner import scan_trend

_log = logging.getLogger(__name__)


@dataclass
class SignalOutcome:
    """Result of processing one signal end to end. Used for tests and
    structured logging — never persisted in this shape."""

    signal_id: str
    venue: str
    symbol: str
    outcome: str  # "executed" | "rejected_risk" | "rejected_venue" | "error"
    detail: str | None = None


class TradeLoop:
    """The Phase-5 scanner→risk→order_manager pipeline."""

    def __init__(
        self,
        *,
        dispatcher: VenueDispatcher,
        session_factory: async_sessionmaker[AsyncSession] | Callable[[], object],
        venues: list[str],
        scan_interval_s: float = 15 * 60.0,
        risk_config: RiskConfig | None = None,
        time_provider: Callable[[], datetime] = lambda: datetime.now(UTC),
        top_n_universe: int = 20,
    ) -> None:
        if scan_interval_s <= 0:
            raise ValueError("scan_interval_s must be > 0")
        self._dispatcher = dispatcher
        self._session_factory = session_factory
        self._venues = list(venues)
        self._interval_s = scan_interval_s
        self._cfg = risk_config or RiskConfig()
        self._now = time_provider
        self._top_n = top_n_universe
        self._stop_event = asyncio.Event()

    @property
    def is_running(self) -> bool:
        return not self._stop_event.is_set()

    def request_stop(self) -> None:
        self._stop_event.set()

    async def run(self) -> None:
        _log.info(
            "trade_loop_starting venues=%s interval_s=%.1f paper=%s",
            self._venues, self._interval_s, self._dispatcher.paper,
        )
        self._stop_event.clear()
        while not self._stop_event.is_set():
            try:
                await self.scan_once()
            except Exception as exc:
                _log.error("trade_loop_tick_failed: %s", exc, exc_info=True)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self._interval_s
                )
        _log.info("trade_loop_stopped")

    async def scan_once(self) -> list[SignalOutcome]:
        """Single scan pass across all configured venues. Returns one
        outcome per signal processed."""
        outcomes: list[SignalOutcome] = []
        for venue in self._venues:
            signals = await self._scan_venue(venue)
            for sig in signals:
                outcome = await self.process_signal(sig)
                outcomes.append(outcome)
        return outcomes

    async def _scan_venue(self, venue: str) -> list[TrendSignal]:
        async with self._session_factory() as session:
            try:
                return await scan_trend(
                    session, venue=venue, top_n=self._top_n, now=self._now(),
                )
            except Exception as exc:
                _log.error(
                    "trade_loop_scan_failed venue=%s err=%s",
                    venue, exc, exc_info=True,
                )
                return []

    async def process_signal(self, signal: TrendSignal) -> SignalOutcome:
        """End-to-end pipeline for one signal. Used by the scan loop and by
        `thabrew.scripts.inject_test_signal`.

        Steps:
          1. Persist the Signal row (idempotent on id).
          2. Build the ProposedOrder.
          3. Pull market context for the symbol.
          4. Build AccountState via the venue's OrderManager client.
          5. Evaluate with the risk manager.
          6. If approved, place via the OrderManager.
          7. Update the Signal.outcome.
        """
        await self._persist_signal(signal)

        try:
            om = self._dispatcher.order_manager_for(signal.venue)
        except UnknownVenue as exc:
            await self._update_signal_outcome(
                signal.id, "rejected_venue", str(exc)
            )
            return SignalOutcome(
                signal_id=signal.id, venue=signal.venue, symbol=signal.symbol,
                outcome="rejected_venue", detail=str(exc),
            )

        proposed = ProposedOrder(
            signal_id=signal.id,
            venue=signal.venue,
            symbol=signal.symbol,
            side=signal.side,
            suggested_stop_pct=signal.suggested_stop_pct,
            suggested_tp_pct=signal.suggested_tp_pct,
            source_strategy="trend",
            entry_price_ref=signal.entry_price_ref,
            # Thread the LLM- (or strategy-) emitted confidence through.
            # The risk manager uses this as the primary sizing input.
            confidence=signal.confidence,
        )
        vol_24h, vol_1h = await self._load_volume_context(
            signal.venue, signal.symbol
        )
        account = await build_account_state(
            client=om._client,
            session_factory=self._session_factory,  # type: ignore[arg-type]
            market_24h_volume_usd=vol_24h,
            market_last_hour_volume_usd=vol_1h,
            cooldown_hours=self._cfg.cooldown_hours_by_strategy.get("trend", 6.0),
            paper=om.paper,
            now=self._now(),
        )

        verdict = evaluate_perp_order(proposed, account, self._cfg)
        if isinstance(verdict, RejectedOrder):
            await self._update_signal_outcome(
                signal.id, "rejected_risk", f"{verdict.reason}: {verdict.detail or ''}",
            )
            return SignalOutcome(
                signal_id=signal.id, venue=signal.venue, symbol=signal.symbol,
                outcome="rejected_risk",
                detail=f"{verdict.reason}: {verdict.detail or ''}",
            )

        assert isinstance(verdict, ApprovedOrder)
        try:
            await om.place(verdict)
        except OrderPlacementError as exc:
            await self._update_signal_outcome(
                signal.id, "error", f"{exc.kind}: {exc}",
            )
            return SignalOutcome(
                signal_id=signal.id, venue=signal.venue, symbol=signal.symbol,
                outcome="error", detail=f"{exc.kind}: {exc}",
            )

        # OrderManager.place sets signal.outcome="executed" on success; the
        # outcome row we return here is for the caller / tests.
        return SignalOutcome(
            signal_id=signal.id, venue=signal.venue, symbol=signal.symbol,
            outcome="executed",
        )

    # ── Internal ───────────────────────────────────────────────────────────

    async def _persist_signal(self, signal: TrendSignal) -> None:
        """Upsert-by-id. Idempotent for retries / injected test signals
        reusing an id."""
        async with self._session_factory() as session:
            existing = await session.get(Signal, signal.id)
            if existing is not None:
                return
            row = Signal(
                id=signal.id,
                created_at=signal.created_at,
                source="trend",
                symbol=signal.symbol,
                venue=signal.venue,
                side=signal.side,
                confidence=signal.confidence,
                suggested_stop_pct=signal.suggested_stop_pct,
                suggested_tp_pct=signal.suggested_tp_pct,
                payload={
                    "entry_price_ref": signal.entry_price_ref,
                    "indicators": signal.indicators,
                },
                outcome=None,
                outcome_reason=None,
            )
            session.add(row)
            await session.commit()

    async def _update_signal_outcome(
        self, signal_id: str, outcome: str, reason: str | None,
    ) -> None:
        async with self._session_factory() as session:
            row = await session.get(Signal, signal_id)
            if row is None:
                return
            row.outcome = outcome
            if reason:
                row.outcome_reason = reason[:64]
            await session.commit()

    async def _load_volume_context(
        self, venue: str, symbol: str
    ) -> tuple[float, float]:
        """Best-effort load of 24h + last-hour USD volume from universe
        snapshots. We use the most recent snapshot for the venue/symbol.

        Phase 5 simplification: last-hour volume is approximated as 24h/24.
        Phase 6+ can wire a finer-grained source (per-minute ticker).
        Returns (0.0, 0.0) if no snapshot exists — the risk manager will
        reject on INSUFFICIENT_LIQUIDITY, which is the safe default.
        """
        async with self._session_factory() as session:
            q = (
                select(UniverseSnapshot)
                .where(UniverseSnapshot.venue == venue)
                .where(UniverseSnapshot.symbol == symbol)
                .order_by(desc(UniverseSnapshot.snapshot_at))
                .limit(1)
            )
            snap = (await session.execute(q)).scalar_one_or_none()
        if snap is None:
            _log.warning(
                "trade_loop_no_universe_snapshot venue=%s symbol=%s",
                venue, symbol,
            )
            return 0.0, 0.0
        vol_24h = float(snap.volume_24h_usd or 0.0)
        return vol_24h, vol_24h / 24.0


def make_trend_signal(
    *,
    venue: str,
    symbol: str,
    side: str,
    entry_price: float,
    stop_pct: float,
    tp_pct: float,
    confidence: float = 0.65,
    indicators: dict | None = None,
) -> TrendSignal:
    """Convenience helper for tests and the inject-test-signal CLI.

    Default confidence 0.65 -> lands in the 0.60-0.70 tier (5% equity
    at risk) per the venture-style sizing policy. Strategies that can
    estimate confidence should pass an explicit value.
    """
    return TrendSignal(
        id=str(uuid.uuid4()),
        venue=venue,  # type: ignore[arg-type]
        symbol=symbol,
        side=side,  # type: ignore[arg-type]
        confidence=confidence,
        suggested_stop_pct=stop_pct,
        suggested_tp_pct=tp_pct,
        entry_price_ref=entry_price,
        indicators=indicators or {},
    )


__all__ = ["SignalOutcome", "TradeLoop", "make_trend_signal"]

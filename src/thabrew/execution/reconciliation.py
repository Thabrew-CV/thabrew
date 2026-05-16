"""Reconciliation loop — exchange truth vs local DB.

Spec: docs/01-architecture.md → "Reconciliation loop: every 60 seconds,
fetches exchange positions and compares to local DB. Discrepancies are
logged at ERROR level and pushed to Telegram." Phase 4 will wire the
Telegram alerts; Phase 3 logs structured events for any monitor to consume.

Design principles:
  - **DB intent, exchange truth.** Per CLAUDE.md → "Local DB is the source
    of truth for *intent*. Exchange is the source of truth for *reality*."
    When they disagree, we log and update last_synced_at; we do NOT
    silently reshape DB rows to match the exchange.
  - **One-shot is testable.** `reconcile_once()` is a pure async function
    of (clients, db state). `run()` is the simple loop wrapper.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.execution.protocol import ExchangeClient
from thabrew.storage.models import Position
from thabrew.storage.schemas import ExchangePosition
from thabrew.storage.system_events import write_system_event

_log = logging.getLogger(__name__)


# How much fractional difference between DB and exchange constitutes a drift.
_DRIFT_PCT_THRESHOLD = 0.01  # 1%


def _utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Discrepancy:
    """Single divergence between DB and exchange state."""

    kind: str   # "missing_in_db" | "missing_on_exchange" | "drift_quantity" | "drift_price"
    venue: str
    symbol: str
    detail: str


@dataclass
class ReconcileReport:
    """Outcome of a single reconciliation pass across all venues."""

    n_db_positions: int = 0
    n_exchange_positions: int = 0
    n_matched: int = 0
    discrepancies: list[Discrepancy] = field(default_factory=list)
    ran_at: datetime = field(default_factory=_utcnow)


class ReconciliationLoop:
    """Reconciles DB Position rows against per-venue exchange truth."""

    def __init__(
        self,
        *,
        clients: dict[str, ExchangeClient],
        session_factory: async_sessionmaker[AsyncSession] | Callable[[], Any],
        interval_s: float = 60.0,
        time_provider: Callable[[], datetime] = _utcnow,
        paper: bool | None = None,
    ) -> None:
        """
        Args:
            paper: when True, only reconciles Positions where `paper=True`
                (Phase 5 paper-mode runtime). When False, only `paper=False`
                (Phase 6 live). When None (default), no filter — used by
                Phase 3 tests where the column does not constrain the query.
        """
        self._clients = clients
        self._session_factory = session_factory
        self._interval_s = interval_s
        self._now = time_provider
        self._stop_event = asyncio.Event()
        self._paper_filter = paper

    @property
    def is_running(self) -> bool:
        return not self._stop_event.is_set()

    def request_stop(self) -> None:
        """Ask the loop to exit at the next tick boundary."""
        self._stop_event.set()

    async def run(self) -> None:
        """Run forever (until `request_stop` is called)."""
        _log.info(
            "reconciliation_loop_starting venues=%s interval_s=%.1f",
            sorted(self._clients), self._interval_s,
        )
        self._stop_event.clear()
        while not self._stop_event.is_set():
            try:
                report = await self.reconcile_once()
                _log.info(
                    "reconciliation_tick db=%d exchange=%d matched=%d discrepancies=%d",
                    report.n_db_positions,
                    report.n_exchange_positions,
                    report.n_matched,
                    len(report.discrepancies),
                )
                # Phase 7.6d: persist a row per tick for the dashboard's
                # "Bot status detail" panel. Severity escalates when any
                # discrepancy is present — the dashboard renders that as
                # the visible operator signal.
                await self._persist_tick(report)
            except Exception as exc:
                # Per CLAUDE.md "Fail loud." We log and keep ticking — we
                # don't want a transient exchange error to silently kill
                # reconciliation.
                _log.error("reconciliation_tick_failed: %s", exc, exc_info=True)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self._interval_s
                )
        _log.info("reconciliation_loop_stopped")

    async def _persist_tick(self, report: ReconcileReport) -> None:
        """Append a row to ``system_events`` summarising the tick (Phase 7.6d).

        Payload schema:
          {
            "n_db": int, "n_exchange": int, "n_matched": int,
            "discrepancies": [
              {"kind": str, "venue": str, "symbol": str, "detail": str},
              ...
            ],
          }
        """
        severity = "warning" if report.discrepancies else "info"
        await write_system_event(
            self._session_factory,
            kind="reconciliation",
            severity=severity,
            source="reconciliation_loop",
            payload={
                "n_db": report.n_db_positions,
                "n_exchange": report.n_exchange_positions,
                "n_matched": report.n_matched,
                "discrepancies": [
                    {
                        "kind": d.kind,
                        "venue": d.venue,
                        "symbol": d.symbol,
                        "detail": d.detail,
                    }
                    for d in report.discrepancies
                ],
            },
            ts=report.ran_at,
            logger=_log,
        )

    async def reconcile_once(self) -> ReconcileReport:
        """Single reconciliation pass. Returns a structured report so the
        caller (live: alerting layer; tests: assertions) can act."""
        report = ReconcileReport()
        for venue, client in sorted(self._clients.items()):
            await self._reconcile_venue(venue, client, report)
        return report

    # ── Internal ───────────────────────────────────────────────────────────

    async def _reconcile_venue(
        self,
        venue: str,
        client: ExchangeClient,
        report: ReconcileReport,
    ) -> None:
        # 1. Pull exchange truth.
        exchange_positions: list[ExchangePosition] = await client.get_positions()
        # 2. Pull DB intent for this venue.
        db_positions: list[Position] = await self._load_db_positions(venue)

        report.n_db_positions += len(db_positions)
        report.n_exchange_positions += len(exchange_positions)

        # Index both by symbol for diffing. We allow at most one open
        # position per (venue, symbol) per docs/03-risk-rules.md (one-way
        # mode + no averaging), so a dict keyed by symbol is correct.
        ex_by_symbol = {p.symbol: p for p in exchange_positions}
        db_by_symbol = {p.symbol: p for p in db_positions}

        # 3. Compare.
        all_symbols = set(ex_by_symbol) | set(db_by_symbol)
        for sym in sorted(all_symbols):
            ex = ex_by_symbol.get(sym)
            db = db_by_symbol.get(sym)
            if ex is None and db is not None:
                report.discrepancies.append(Discrepancy(
                    kind="missing_on_exchange",
                    venue=venue, symbol=sym,
                    detail=(
                        f"DB has open position id={db.id} side={db.side} "
                        f"qty={db.quantity:.6f} entry={db.entry_price:.4f}; "
                        f"exchange reports flat. Likely closed externally."
                    ),
                ))
            elif db is None and ex is not None:
                report.discrepancies.append(Discrepancy(
                    kind="missing_in_db",
                    venue=venue, symbol=sym,
                    detail=(
                        f"Exchange has {ex.side} qty={ex.quantity:.6f} "
                        f"entry={ex.entry_price:.4f}; DB has no row. "
                        f"Likely a manual trade outside the bot."
                    ),
                ))
            elif db is not None and ex is not None:
                # Both sides present — check drift.
                drift_qty = abs(ex.quantity - db.quantity) / max(db.quantity, 1e-9)
                drift_px = abs(ex.entry_price - db.entry_price) / max(db.entry_price, 1e-9)
                if ex.side != db.side:
                    report.discrepancies.append(Discrepancy(
                        kind="drift_side",
                        venue=venue, symbol=sym,
                        detail=f"db.side={db.side} but exchange.side={ex.side}",
                    ))
                elif drift_qty > _DRIFT_PCT_THRESHOLD:
                    report.discrepancies.append(Discrepancy(
                        kind="drift_quantity",
                        venue=venue, symbol=sym,
                        detail=(
                            f"db_qty={db.quantity:.6f} vs "
                            f"ex_qty={ex.quantity:.6f} (delta {drift_qty:.2%})"
                        ),
                    ))
                elif drift_px > _DRIFT_PCT_THRESHOLD:
                    report.discrepancies.append(Discrepancy(
                        kind="drift_price",
                        venue=venue, symbol=sym,
                        detail=(
                            f"db_entry={db.entry_price:.4f} vs "
                            f"ex_entry={ex.entry_price:.4f} (delta {drift_px:.2%})"
                        ),
                    ))
                else:
                    # Healthy match. Bump last_synced_at.
                    await self._touch_last_synced(db.id)
                    report.n_matched += 1

        for d in report.discrepancies:
            if d.venue == venue:
                _log.error(
                    "reconcile_discrepancy venue=%s symbol=%s kind=%s %s",
                    d.venue, d.symbol, d.kind, d.detail,
                )

    async def _load_db_positions(self, venue: str) -> list[Position]:
        async with self._session_factory() as session:
            q = select(Position).where(Position.venue == venue)
            if self._paper_filter is True:
                q = q.where(Position.paper.is_(True))
            elif self._paper_filter is False:
                q = q.where(Position.paper.is_(False))
            result = await session.execute(q)
            return list(result.scalars().all())

    async def _touch_last_synced(self, position_id: str) -> None:
        async with self._session_factory() as session:
            pos = await session.get(Position, position_id)
            if pos is not None:
                pos.last_synced_at = self._now()
                await session.commit()


__all__ = ["Discrepancy", "ReconcileReport", "ReconciliationLoop"]

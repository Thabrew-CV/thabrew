"""Reconciliation loop — exchange truth vs local DB.

Spec: docs/01-architecture.md -> "Reconciliation loop: every 60 seconds,
fetches exchange positions and compares to local DB. Discrepancies are
logged at ERROR level and pushed to Telegram." Phase 4 will wire the
Telegram alerts; Phase 3 logs structured events for any monitor to consume.

Design principles:
  - **DB intent, exchange truth.** Per CLAUDE.md -> "Local DB is the source
    of truth for *intent*. Exchange is the source of truth for *reality*."
    When they disagree we log, alert, and (live only) bring the DB back in
    line with the exchange for the *unambiguous* cases below. We never touch
    the exchange from here -- closing means deleting a stale *local* row, not
    sending an order.
  - **One-shot is testable.** `reconcile_once()` is a pure async function
    of (clients, db state). `run()` is the simple loop wrapper.

Self-healing (Phase 7.6e — the "6-of-5 positions" fix):
  The exchange holds at most one net position per (venue, symbol) — one-way
  mode + no-averaging (docs/03-risk-rules.md). The local book must mirror
  that. Two ways it drifts out of sync, both auto-healed when
  ``auto_close_stale=True`` (live runtime) and only after the same row has
  been seen stale for ``close_after_misses`` *consecutive* passes (debounce,
  so a single transient exchange read can never delete a real row):

    1. **Phantom** — the exchange is flat on a symbol the DB still holds open
       (the position closed externally, e.g. its stop/TP filled, and the bot
       missed the fill event). Every local row for that symbol is stale.
    2. **Fragment / duplicate** — the exchange holds one position for a
       symbol but the DB has several rows for it (leftover phantoms that a
       later same-symbol trade fragmented against). We keep the single row
       that best matches exchange truth and retire the rest.

  Closing a stale row is **DB-only and safe**: it does not touch the
  exchange (the real position, if any, keeps its venue-side stop/TP), and if
  we ever close one in error the very next pass re-detects it as
  ``missing_in_db`` and the operator is alerted. We deliberately do **not**
  write a closing ``Trade`` row with a fabricated PnL — that would pollute
  the calibration journal. The realized PnL is already reflected in the live
  exchange balance; we record an audit ``system_event`` and a Telegram
  alert instead.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.execution.protocol import ExchangeClient
from thabrew.storage.models import Position
from thabrew.storage.schemas import ExchangePosition
from thabrew.storage.system_events import write_system_event

if TYPE_CHECKING:
    from thabrew.execution.order_manager import OrderManager

_log = logging.getLogger(__name__)


# How much fractional difference between DB and exchange constitutes a drift.
_DRIFT_PCT_THRESHOLD = 0.01  # 1%


def _utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Discrepancy:
    """Single divergence between DB and exchange state."""

    kind: str   # "missing_in_db" | "missing_on_exchange" | "drift_quantity"
    #            | "drift_price" | "drift_side" | "duplicate_local"
    #            | "closed_stale"
    venue: str
    symbol: str
    detail: str


@dataclass(frozen=True)
class _StaleCandidate:
    """A local Position row that looks stale this pass (subject to debounce)."""

    position_id: str
    venue: str
    symbol: str
    reason: str   # "phantom" | "duplicate"
    detail: str


@dataclass
class ReconcileReport:
    """Outcome of a single reconciliation pass across all venues."""

    n_db_positions: int = 0
    n_exchange_positions: int = 0
    n_matched: int = 0
    discrepancies: list[Discrepancy] = field(default_factory=list)
    closed: list[Discrepancy] = field(default_factory=list)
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
        auto_close_stale: bool = False,
        close_after_misses: int = 2,
        alert: Callable[[str], Awaitable[None]] | None = None,
        order_managers: dict[str, OrderManager] | None = None,
    ) -> None:
        """
        Args:
            paper: when True, only reconciles Positions where `paper=True`
                (Phase 5 paper-mode runtime). When False, only `paper=False`
                (Phase 6 live). When None (default), no filter — used by
                Phase 3 tests where the column does not constrain the query.
            auto_close_stale: when True, stale local rows (phantoms +
                duplicate fragments) are deleted after ``close_after_misses``
                consecutive passes. Off by default so non-live callers and
                legacy tests are unaffected; the live runtime turns it on.
            close_after_misses: debounce threshold — a row must be seen stale
                this many passes in a row before it is closed. Must be >= 1.
            alert: optional async callable that receives a one-line message
                whenever a stale row is closed (wired to Telegram in prod).
            order_managers: optional {venue: OrderManager}. When supplied, a
                phantom (position closed venue-side) is *journaled* — the real
                exit P&L is pulled from the venue and written to ``trades`` so
                the calibration scoreboard sees the win/loss — instead of the
                row being silently deleted. Falls back to a plain delete when
                absent or when the venue can't supply the close.
        """
        if close_after_misses < 1:
            raise ValueError("close_after_misses must be >= 1")
        self._clients = clients
        self._session_factory = session_factory
        self._interval_s = interval_s
        self._now = time_provider
        self._stop_event = asyncio.Event()
        self._paper_filter = paper
        self._auto_close_stale = auto_close_stale
        self._close_after_misses = close_after_misses
        self._alert = alert
        self._order_managers = order_managers or {}
        # Debounce bookkeeping: position_id -> consecutive stale-pass count.
        self._stale_streak: dict[str, int] = {}

    @property
    def is_running(self) -> bool:
        return not self._stop_event.is_set()

    def request_stop(self) -> None:
        """Ask the loop to exit at the next tick boundary."""
        self._stop_event.set()

    async def run(self) -> None:
        """Run forever (until `request_stop` is called)."""
        _log.info(
            "reconciliation_loop_starting venues=%s interval_s=%.1f "
            "auto_close=%s debounce=%d",
            sorted(self._clients), self._interval_s,
            self._auto_close_stale, self._close_after_misses,
        )
        self._stop_event.clear()
        while not self._stop_event.is_set():
            try:
                report = await self.reconcile_once()
                _log.info(
                    "reconciliation_tick db=%d exchange=%d matched=%d "
                    "discrepancies=%d closed=%d",
                    report.n_db_positions,
                    report.n_exchange_positions,
                    report.n_matched,
                    len(report.discrepancies),
                    len(report.closed),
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
            "n_closed": int,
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
                "n_closed": len(report.closed),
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
        stale: list[_StaleCandidate] = []
        for venue, client in sorted(self._clients.items()):
            stale.extend(await self._reconcile_venue(venue, client, report))
        await self._apply_debounce_and_close(stale, report)
        return report

    # ── Internal ───────────────────────────────────────────────────────────

    async def _reconcile_venue(
        self,
        venue: str,
        client: ExchangeClient,
        report: ReconcileReport,
    ) -> list[_StaleCandidate]:
        # 1. Pull exchange truth.
        exchange_positions: list[ExchangePosition] = await client.get_positions()
        # 2. Pull DB intent for this venue.
        db_positions: list[Position] = await self._load_db_positions(venue)

        report.n_db_positions += len(db_positions)
        report.n_exchange_positions += len(exchange_positions)

        # Index exchange by symbol — at most one position per (venue, symbol)
        # (one-way mode + no averaging). The DB *should* mirror that but can
        # accumulate duplicates after missed close events, so we group local
        # rows into a list per symbol rather than collapsing them (which is
        # the bug that hid the "6-of-5 positions" fragmentation).
        ex_by_symbol = {p.symbol: p for p in exchange_positions}
        db_by_symbol: dict[str, list[Position]] = {}
        for p in db_positions:
            db_by_symbol.setdefault(p.symbol, []).append(p)

        stale: list[_StaleCandidate] = []

        # 3. Compare, symbol by symbol.
        all_symbols = set(ex_by_symbol) | set(db_by_symbol)
        for sym in sorted(all_symbols):
            ex = ex_by_symbol.get(sym)
            dbs = db_by_symbol.get(sym, [])

            if ex is None and dbs:
                # Phantom: exchange flat, DB still holds the symbol. Every
                # local row for it is stale.
                for db in dbs:
                    report.discrepancies.append(Discrepancy(
                        kind="missing_on_exchange",
                        venue=venue, symbol=sym,
                        detail=(
                            f"DB has open position id={db.id} side={db.side} "
                            f"qty={db.quantity:.6f} entry={db.entry_price:.4f}; "
                            f"exchange reports flat. Likely closed externally."
                        ),
                    ))
                    stale.append(_StaleCandidate(
                        position_id=db.id, venue=venue, symbol=sym,
                        reason="phantom",
                        detail=(
                            f"{db.side} qty={db.quantity:.6f} "
                            f"entry={db.entry_price:.4f}"
                        ),
                    ))
                continue

            if ex is not None and not dbs:
                report.discrepancies.append(Discrepancy(
                    kind="missing_in_db",
                    venue=venue, symbol=sym,
                    detail=(
                        f"Exchange has {ex.side} qty={ex.quantity:.6f} "
                        f"entry={ex.entry_price:.4f}; DB has no row. "
                        f"Likely a manual trade outside the bot."
                    ),
                ))
                continue

            if ex is None and not dbs:  # pragma: no cover - impossible
                continue

            # ex present AND dbs non-empty. Pick the single row that best
            # mirrors exchange truth; any others are duplicate fragments.
            keeper = self._pick_keeper(ex, dbs)
            for db in dbs:
                if db.id == keeper.id:
                    continue
                report.discrepancies.append(Discrepancy(
                    kind="duplicate_local",
                    venue=venue, symbol=sym,
                    detail=(
                        f"DB has extra row id={db.id} side={db.side} "
                        f"qty={db.quantity:.6f} for {sym}; exchange holds one "
                        f"net {ex.side} qty={ex.quantity:.6f}. Retiring "
                        f"duplicate; keeping id={keeper.id}."
                    ),
                ))
                stale.append(_StaleCandidate(
                    position_id=db.id, venue=venue, symbol=sym,
                    reason="duplicate",
                    detail=(
                        f"{db.side} qty={db.quantity:.6f} "
                        f"entry={db.entry_price:.4f}"
                    ),
                ))

            # Drift-check the keeper against exchange truth.
            self._check_drift(ex, keeper, venue, sym, report)
            if not _has_drift(report, venue, sym):
                await self._touch_last_synced(keeper.id)
                report.n_matched += 1

        for d in report.discrepancies:
            if d.venue == venue:
                _log.error(
                    "reconcile_discrepancy venue=%s symbol=%s kind=%s %s",
                    d.venue, d.symbol, d.kind, d.detail,
                )
        return stale

    @staticmethod
    def _pick_keeper(ex: ExchangePosition, dbs: list[Position]) -> Position:
        """Choose the local row that best mirrors the exchange position:
        prefer the same side, then the closest quantity, then the newest
        entry (deterministic tie-break)."""
        same_side = [d for d in dbs if d.side == ex.side]
        pool = same_side or dbs
        return min(
            pool,
            key=lambda d: (
                abs(d.quantity - ex.quantity),
                -d.entry_time.timestamp(),
            ),
        )

    @staticmethod
    def _check_drift(
        ex: ExchangePosition,
        db: Position,
        venue: str,
        sym: str,
        report: ReconcileReport,
    ) -> None:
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

    async def _apply_debounce_and_close(
        self,
        stale: list[_StaleCandidate],
        report: ReconcileReport,
    ) -> None:
        """Advance the per-row stale streak and close rows that have been
        stale for ``close_after_misses`` consecutive passes.

        Streaks are reset for any row that is *not* stale this pass, so a
        row must miss continuously to be retired — a single transient
        exchange read that omits a real position cannot trigger a close."""
        seen = {c.position_id for c in stale}
        # Reset streaks for rows that recovered (no longer stale).
        for pid in list(self._stale_streak):
            if pid not in seen:
                del self._stale_streak[pid]

        for c in stale:
            streak = self._stale_streak.get(c.position_id, 0) + 1
            self._stale_streak[c.position_id] = streak
            if not self._auto_close_stale:
                continue
            if streak < self._close_after_misses:
                continue
            if await self._close_stale_position(c):
                self._stale_streak.pop(c.position_id, None)
                report.closed.append(Discrepancy(
                    kind="closed_stale",
                    venue=c.venue, symbol=c.symbol,
                    detail=f"reason={c.reason} {c.detail}",
                ))

    async def _close_stale_position(self, c: _StaleCandidate) -> bool:
        """Retire a stale local Position row. Returns True if a row was
        removed.

        A **phantom** (the position genuinely closed venue-side) is
        *journaled* when an OrderManager is available: the real exit P&L is
        pulled from the venue and written to ``trades`` (firing the
        calibration callback), so a stop/TP loss is no longer silently
        dropped from the scoreboard. A **duplicate fragment** (a bookkeeping
        dupe of a position still open on the exchange) was never an
        independent position, so it is plain-deleted — journaling it would
        double-count P&L. If journaling isn't possible (no OrderManager, or
        the venue can't supply the close), we fall back to a plain delete.
        All paths are DB-only — the exchange is never touched.
        """
        pnl_note = ""
        journaled = False
        om = self._order_managers.get(c.venue)
        if c.reason == "phantom" and om is not None:
            try:
                trade = await om.record_external_close(
                    c.position_id, reason="reconciler_external_close",
                )
            except Exception as exc:
                _log.error(
                    "reconcile_journal_failed venue=%s symbol=%s id=%s err=%s",
                    c.venue, c.symbol, c.position_id, exc, exc_info=True,
                )
                trade = None
            if trade is not None:
                journaled = True
                pnl_note = f" Realized P&L ${trade.realized_pnl:+.2f} recorded."

        if not journaled:
            # Plain delete (duplicate fragment, or journaling unavailable).
            try:
                async with self._session_factory() as session:
                    pos = await session.get(Position, c.position_id)
                    if pos is None:
                        return False
                    await session.delete(pos)
                    await session.commit()
            except Exception as exc:
                _log.error(
                    "reconcile_close_failed venue=%s symbol=%s id=%s err=%s",
                    c.venue, c.symbol, c.position_id, exc, exc_info=True,
                )
                return False

        _log.warning(
            "reconcile_closed_stale venue=%s symbol=%s id=%s reason=%s "
            "journaled=%s %s",
            c.venue, c.symbol, c.position_id, c.reason, journaled, c.detail,
        )
        await write_system_event(
            self._session_factory,
            kind="reconciliation_close",
            severity="warning",
            source="reconciliation_loop",
            payload={
                "venue": c.venue,
                "symbol": c.symbol,
                "position_id": c.position_id,
                "reason": c.reason,
                "journaled": journaled,
                "detail": c.detail,
            },
            logger=_log,
        )
        if self._alert is not None:
            reason_label = (
                "phantom (exchange flat)" if c.reason == "phantom"
                else "duplicate fragment"
            )
            msg = (
                f"Reconciliation closed a stale local {c.symbol} position on "
                f"{c.venue} — {reason_label}.{pnl_note} {c.detail}. (Local "
                f"book only; the exchange was untouched.)"
            )
            with contextlib.suppress(Exception):
                await self._alert(msg)
        return True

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


def _has_drift(report: ReconcileReport, venue: str, sym: str) -> bool:
    """True if a drift_* discrepancy was recorded for this (venue, symbol)
    in the current report (used to decide whether the keeper is a clean
    match)."""
    return any(
        d.venue == venue and d.symbol == sym and d.kind.startswith("drift_")
        for d in report.discrepancies
    )


__all__ = ["Discrepancy", "ReconcileReport", "ReconciliationLoop"]

"""Equity snapshot loop.

Every `interval_s` seconds, polls `client.get_balance()` for each exchange
client and persists a row to `equity_snapshots`. Carries the high-water
mark forward so `DrawdownHaltOrchestrator` (which reads the latest row's
`high_water_mark`) has accurate baseline data.

Without this loop, `equity_snapshots` is never written during runtime,
which has two operational consequences:

  1. The /v2 dashboard's equity cards read $0 forever (no row to read).
  2. `DrawdownHaltOrchestrator.tick_once` exits early on `latest is None`
     and the 60% drawdown halt never triggers.

The loop is intentionally simple: one row per tick, per runtime. Each
runtime (paper vs live) has its own database, so there's no risk of
cross-mode contamination.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.execution.protocol import ExchangeClient
from thabrew.storage.models import EquitySnapshot

_log = logging.getLogger(__name__)


class EquitySnapshotLoop:
    """Periodic equity snapshot writer.

    One instance per runtime; aggregates across all exchange clients in
    that runtime (currently just Hyperliquid; multi-venue ready).
    """

    def __init__(
        self,
        *,
        clients: dict[str, ExchangeClient],
        session_factory: async_sessionmaker[AsyncSession],
        paper: bool,
        interval_s: float = 60.0,
        time_provider: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._clients = clients
        self._session_factory = session_factory
        self._paper = paper
        self._interval_s = interval_s
        self._now = time_provider
        self._stop_event = asyncio.Event()

    def request_stop(self) -> None:
        self._stop_event.set()

    async def run(self) -> None:
        _log.info(
            "equity_snapshot_loop_starting interval_s=%.1f paper=%s venues=%s",
            self._interval_s, self._paper, sorted(self._clients),
        )
        self._stop_event.clear()
        # Fire one immediately so the dashboard isn't empty on startup.
        await self._safe_tick()
        while not self._stop_event.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self._interval_s
                )
            if self._stop_event.is_set():
                break
            await self._safe_tick()
        _log.info("equity_snapshot_loop_stopped")

    async def _safe_tick(self) -> None:
        try:
            await self.tick_once()
        except Exception as exc:  # pragma: no cover - defensive
            _log.error("equity_snapshot_tick_failed: %s", exc, exc_info=True)

    async def tick_once(self) -> EquitySnapshot | None:
        """Poll every client, aggregate equity, persist one row.

        Returns the written snapshot or None if every client failed to
        respond. Public for tests — drive without spinning the run-loop.
        """
        total_equity = 0.0
        total_available = 0.0
        total_unrealized = 0.0
        total_positions = 0
        any_success = False

        for venue, client in self._clients.items():
            try:
                bal = await client.get_balance()
                total_equity += float(bal.equity)
                total_available += float(bal.available)
                any_success = True
            except Exception as exc:
                _log.warning(
                    "equity_snapshot_balance_fetch_failed venue=%s err=%s",
                    venue, exc,
                )
                continue
            try:
                positions = await client.get_positions()
                total_positions += len(positions)
                total_unrealized += sum(
                    float(p.unrealized_pnl) for p in positions
                )
            except Exception as exc:
                _log.warning(
                    "equity_snapshot_positions_fetch_failed venue=%s err=%s",
                    venue, exc,
                )

        if not any_success:
            _log.warning("equity_snapshot_skip reason=no_venue_succeeded")
            return None

        # Carry HWM forward.
        async with self._session_factory() as session:
            prev = (
                await session.execute(
                    select(EquitySnapshot)
                    .order_by(EquitySnapshot.timestamp.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            prev_hwm = float(prev.high_water_mark) if prev is not None else 0.0
            new_hwm = max(prev_hwm, total_equity)

            now = self._now()
            snap = EquitySnapshot(
                timestamp=now,
                equity=total_equity,
                available_balance=total_available,
                unrealized_pnl=total_unrealized,
                open_position_count=total_positions,
                high_water_mark=new_hwm,
                paper=self._paper,
            )
            session.add(snap)
            await session.commit()

        _log.info(
            "equity_snapshot_persisted equity=%.2f hwm=%.2f open=%d paper=%s",
            total_equity, new_hwm, total_positions, self._paper,
        )
        return snap

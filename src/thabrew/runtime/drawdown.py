"""Drawdown-halt orchestrator — Phase 5.

Per docs/03-risk-rules.md, when combined-portfolio equity drops 30% from
the high-water mark, Thabrew transitions to `halted_drawdown`, closes
every open position at market, and alerts the operator. The risk manager
already refuses *new* entries when `bot_status != "running"`; this module
is the *initiator* of that state — it watches equity vs HWM and pulls
the trigger.

Same orchestrator runs in paper and live mode. In paper, it force-closes
paper positions through the paper OrderManager. In live (Phase 6), the
live OrderManager. Either way the workflow is identical:

  1. Detect drawdown breach.
  2. Update bot_state.status = halted_drawdown.
  3. Snapshot all open positions (per venue).
  4. force_close each one through its OrderManager.
  5. Emit a structured event the alert router can pick up.

Idempotent: once `halted_drawdown`, the orchestrator no-ops on subsequent
ticks. Recovery requires operator intervention (manual flag at startup
per CLAUDE.md rule 10).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.execution.order_manager import OrderManager
from thabrew.risk.manager import RiskConfig
from thabrew.storage.models import BotState, BotStatus, EquitySnapshot, Position
from thabrew.storage.schemas import OrderPlacementError

_log = logging.getLogger(__name__)


AlertCallback = Callable[[str, dict[str, Any]], Awaitable[None]]


class DrawdownHaltOrchestrator:
    """Watches equity vs HWM; pulls the kill-switch on breach."""

    def __init__(
        self,
        *,
        order_managers: dict[str, OrderManager],
        session_factory: async_sessionmaker[AsyncSession] | Callable[[], Any],
        risk_config: RiskConfig | None = None,
        interval_s: float = 60.0,
        alert: AlertCallback | None = None,
        paper: bool,
        time_provider: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if not order_managers:
            raise ValueError("DrawdownHaltOrchestrator requires order_managers")
        if interval_s <= 0:
            raise ValueError("interval_s must be > 0")
        self._order_managers = dict(order_managers)
        self._session_factory = session_factory
        self._cfg = risk_config or RiskConfig()
        self._interval_s = interval_s
        self._alert = alert
        self._paper = paper
        self._now = time_provider
        self._stop_event = asyncio.Event()

    @property
    def is_running(self) -> bool:
        return not self._stop_event.is_set()

    def request_stop(self) -> None:
        self._stop_event.set()

    async def run(self) -> None:
        _log.info(
            "drawdown_orchestrator_starting interval_s=%.1f threshold=%.4f",
            self._interval_s, self._cfg.drawdown_halt,
        )
        self._stop_event.clear()
        while not self._stop_event.is_set():
            try:
                await self.tick_once()
            except Exception as exc:
                _log.error(
                    "drawdown_orchestrator_tick_failed: %s", exc, exc_info=True
                )
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self._interval_s
                )
        _log.info("drawdown_orchestrator_stopped")

    async def tick_once(self) -> bool:
        """Single observation. Returns True iff a halt was triggered this
        tick. Public for tests — drive without spinning the run-loop."""
        async with self._session_factory() as session:
            bs = await session.get(BotState, 1)
            if bs is None:
                return False
            if bs.status != BotStatus.RUNNING.value:
                # Already halted (any reason); nothing to do.
                return False
            latest = (
                await session.execute(
                    select(EquitySnapshot)
                    .order_by(EquitySnapshot.timestamp.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if latest is None:
                return False
            equity = latest.equity
            hwm = latest.high_water_mark
            if hwm <= 0:
                return False
            drawdown = (equity - hwm) / hwm
            if drawdown > self._cfg.drawdown_halt:
                # Healthy.
                return False
            # Breach — set the halt flag inside this session, before fanning
            # out close calls, so any subsequent risk evaluation refuses
            # new entries immediately.
            bs.status = BotStatus.HALTED_DRAWDOWN.value
            bs.halt_reason = (
                f"drawdown {drawdown:.4f} <= threshold {self._cfg.drawdown_halt}"
            )
            bs.halted_at = self._now()
            bs.updated_at = self._now()
            await session.commit()
            _log.error(
                "drawdown_halt_triggered equity=%.4f hwm=%.4f drawdown=%.4f",
                equity, hwm, drawdown,
            )

        # Outside the session: enumerate open positions and force-close each.
        # We need to load positions in a fresh transaction so the halt write
        # above is durable first.
        closed = await self._force_close_all()
        if self._alert is not None:
            with contextlib.suppress(Exception):
                await self._alert(
                    "drawdown_halt_triggered",
                    {
                        "equity": equity,
                        "hwm": hwm,
                        "drawdown": drawdown,
                        "closed_positions": closed,
                        "paper": self._paper,
                    },
                )
        return True

    async def _force_close_all(self) -> int:
        """Close every open position for the configured order managers.
        Returns the count of positions successfully closed."""
        closed = 0
        async with self._session_factory() as session:
            q = select(Position)
            if self._paper:
                q = q.where(Position.paper.is_(True))
            else:
                q = q.where(Position.paper.is_(False))
            positions = list((await session.execute(q)).scalars().all())
        for pos in positions:
            om = self._order_managers.get(pos.venue)
            if om is None:
                _log.error(
                    "drawdown_close_no_order_manager venue=%s symbol=%s",
                    pos.venue, pos.symbol,
                )
                continue
            try:
                await om.force_close(pos.symbol, reason="drawdown_halt")
                closed += 1
            except (LookupError, OrderPlacementError) as exc:
                _log.error(
                    "drawdown_close_failed venue=%s symbol=%s err=%s",
                    pos.venue, pos.symbol, exc,
                )
        _log.info("drawdown_close_complete closed=%d total=%d", closed, len(positions))
        return closed


__all__ = ["AlertCallback", "DrawdownHaltOrchestrator"]

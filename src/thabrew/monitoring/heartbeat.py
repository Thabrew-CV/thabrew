"""Heartbeat task — periodic status DM so the operator knows the bot is
alive without having to ask `/status`.

Posts once per `interval_s` (default 1h) to the operator's chat via the
alert router. The message is the same content as the `/status` command.

Stop cleanly with `request_stop()`; the task exits at the next tick
boundary.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.monitoring import views
from thabrew.monitoring.alerts import AlertLevel, AlertRouter

_log = logging.getLogger(__name__)


SessionFactory = async_sessionmaker[AsyncSession] | Callable[[], Any]


class Heartbeat:
    """Hourly status ping to the operator's Telegram chat."""

    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        alerts: AlertRouter,
        interval_s: float = 3600.0,
    ) -> None:
        self._session_factory = session_factory
        self._alerts = alerts
        self._interval_s = interval_s
        self._stop_event = asyncio.Event()

    def request_stop(self) -> None:
        self._stop_event.set()

    async def run(self) -> None:
        _log.info("heartbeat_starting interval_s=%.1f", self._interval_s)
        self._stop_event.clear()
        # Skip the first interval — the alert on start-up is annoying.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(
                self._stop_event.wait(), timeout=self._interval_s,
            )
        while not self._stop_event.is_set():
            try:
                msg = await views.render_status(self._session_factory)
                await self._alerts.notify(
                    f"heartbeat:\n{msg}", level=AlertLevel.INFO,
                )
            except Exception as exc:
                _log.error("heartbeat_failed: %s", exc, exc_info=True)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self._interval_s,
                )
        _log.info("heartbeat_stopped")


__all__ = ["Heartbeat"]

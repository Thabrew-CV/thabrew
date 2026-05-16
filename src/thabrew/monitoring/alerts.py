"""Alert router — single funnel for system events that need to reach
the operator.

Any module in the bot can call `AlertRouter.notify(msg, level=...)`.
The router applies basic rate-limiting per-key (so a flapping condition
doesn't spam the operator) and dispatches to:
  - Telegram (in production)
  - structured log (always)

Tests inject a `send` callable directly to avoid hitting Telegram.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_log = logging.getLogger(__name__)


class AlertLevel(StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


_LEVEL_EMOJI = {
    AlertLevel.INFO: "i",
    AlertLevel.WARNING: "!",
    AlertLevel.ERROR: "X",
    AlertLevel.CRITICAL: "!!!",
}


# Async sender — typically `bot.send_message(chat_id=..., text=...)` bound.
SendCallable = Callable[[str], Awaitable[None]]


@dataclass
class _RateLimitState:
    last_sent_at: dict[str, datetime] = field(default_factory=dict)


class AlertRouter:
    """Pushes alerts to a single Telegram chat.

    `dedupe_window_s`: messages with the same `key` within this window are
    suppressed (only logged). Default 5 minutes — appropriate for
    reconciliation discrepancies that may recur every tick.
    """

    def __init__(
        self,
        *,
        send: SendCallable,
        dedupe_window_s: float = 300.0,
        session_factory: "async_sessionmaker[AsyncSession] | None" = None,
    ) -> None:
        """Construct an AlertRouter.

        Args:
            send: async callable that delivers the formatted message
                (typically a partial bound to ``bot.send_message``).
            dedupe_window_s: per-``key`` dedupe window in seconds.
            session_factory: optional async sessionmaker. When provided,
                every ``notify()`` call appends a row to ``system_events``
                so the dashboard's "Bot status detail" panel can render
                recent alerts and budget transitions. Phase 7.6d.
        """
        self._send = send
        self._dedupe_window = timedelta(seconds=dedupe_window_s)
        self._state = _RateLimitState()
        self._lock = asyncio.Lock()
        self._session_factory = session_factory

    async def notify(
        self,
        message: str,
        *,
        level: AlertLevel = AlertLevel.INFO,
        key: str | None = None,
    ) -> bool:
        """Send the message. Returns True if sent, False if deduped.

        `key`: if provided, suppresses repeats within `dedupe_window_s`.
        If None, the alert is always sent (use for one-off events).

        Phase 7.6d: when a ``session_factory`` was provided at
        construction, every call (including deduped ones) also writes
        a row to ``system_events`` so the dashboard surfaces a real
        timeline of operator-facing events. Keys starting ``llm_budget``
        produce ``kind="budget"`` rows; everything else is ``kind="alert"``.
        """
        formatted = self._format(message, level)
        # Always log, regardless of dedup.
        _log.log(_log_level_for(level), "alert key=%s level=%s msg=%s",
                 key or "(none)", level.value, message)

        # Persist the event before dedup so the dashboard sees every
        # alert attempt — useful when an operator wonders "why didn't
        # I get a telegram for that?".
        await self._persist_event(message, level=level, key=key)

        if key is not None:
            async with self._lock:
                now = datetime.now(UTC)
                last = self._state.last_sent_at.get(key)
                if last is not None and (now - last) < self._dedupe_window:
                    return False
                self._state.last_sent_at[key] = now

        try:
            await self._send(formatted)
        except Exception as exc:
            # Telegram down is not fatal — we already logged.
            _log.error("alert_send_failed: %s", exc, exc_info=True)
            return False
        return True

    async def _persist_event(
        self,
        message: str,
        *,
        level: AlertLevel,
        key: str | None,
    ) -> None:
        """Append a row to ``system_events`` (best-effort).

        Routing:
          - key starts with "llm_budget" → kind="budget"
          - everything else → kind="alert"

        Severity mapping:
          INFO → info, WARNING → warning, ERROR/CRITICAL → error.

        A failure here MUST NOT abort the calling subsystem; the
        helper swallows exceptions and logs them.
        """
        if self._session_factory is None:
            return
        # Local import to avoid a circular dep at module load.
        from thabrew.storage.system_events import write_system_event

        is_budget = key is not None and key.startswith("llm_budget")
        kind = "budget" if is_budget else "alert"
        severity_map = {
            AlertLevel.INFO: "info",
            AlertLevel.WARNING: "warning",
            AlertLevel.ERROR: "error",
            AlertLevel.CRITICAL: "error",
        }
        await write_system_event(
            self._session_factory,
            kind=kind,
            severity=severity_map[level],
            source="alert_router",
            payload={"message": message, "key": key, "level": level.value},
            logger=_log,
        )

    def _format(self, message: str, level: AlertLevel) -> str:
        prefix = _LEVEL_EMOJI[level]
        return f"[{prefix}] {message}"


def _log_level_for(level: AlertLevel) -> int:
    return {
        AlertLevel.INFO: logging.INFO,
        AlertLevel.WARNING: logging.WARNING,
        AlertLevel.ERROR: logging.ERROR,
        AlertLevel.CRITICAL: logging.CRITICAL,
    }[level]


__all__ = ["AlertLevel", "AlertRouter", "SendCallable"]

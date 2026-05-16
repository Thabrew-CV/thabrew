"""Helper for writing rows to `system_events`.

Phase 7.6d: append-only audit log read by the dashboard's
"Bot status detail" panel. Producers are ReconciliationLoop,
AlertRouter, and EventScanner.

Writes are best-effort: a failure here MUST NOT abort the calling
subsystem (the bot keeps running, the dashboard just shows stale data).
Callers should pass a logger so the failure is visible in the
component's structured log.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.storage.models import SystemEvent


async def write_system_event(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    kind: str,
    severity: str,
    source: str,
    payload: dict[str, Any],
    ts: datetime | None = None,
    logger: Any = None,
) -> None:
    """Append a single row to `system_events`.

    Best-effort: exceptions are caught and logged via ``logger`` (if
    provided) instead of bubbling up. The producers (ReconciliationLoop,
    AlertRouter, EventScanner) must not crash because the audit row
    failed to write.

    Args:
        session_factory: async sessionmaker bound to the runtime engine.
        kind: one of "reconciliation" | "alert" | "budget" | "scanner".
        severity: "info" | "warning" | "error".
        source: short subsystem tag, e.g. "reconciliation_loop".
        payload: JSON-serialisable dict; structure is kind-specific
            (see ``SystemEvent`` docstring).
        ts: optional explicit timestamp; defaults to ``datetime.now(UTC)``.
        logger: optional structlog-style logger; if provided, failures
            are reported via ``logger.warning("system_event_write_failed", …)``.
    """
    try:
        async with session_factory() as session:
            row = SystemEvent(
                ts=ts or datetime.now(UTC),
                kind=kind,
                severity=severity,
                source=source,
                payload=payload,
            )
            session.add(row)
            await session.commit()
    except Exception as exc:  # pragma: no cover - defensive
        if logger is not None:
            try:
                logger.warning(
                    "system_event_write_failed",
                    kind=kind,
                    source=source,
                    error=str(exc),
                )
            except Exception:
                pass


__all__ = ["write_system_event"]

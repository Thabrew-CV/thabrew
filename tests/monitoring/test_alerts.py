"""Tests for thabrew.monitoring.alerts."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    async_sessionmaker,
    create_async_engine,
)

from thabrew.monitoring.alerts import AlertLevel, AlertRouter
from thabrew.storage.models import Base, SystemEvent


class FakeSender:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.next_exc: Exception | None = None

    async def __call__(self, text: str) -> None:
        if self.next_exc is not None:
            raise self.next_exc
        self.sent.append(text)


class TestNotify:
    async def test_sends_formatted_message(self):
        sender = FakeSender()
        router = AlertRouter(send=sender)
        ok = await router.notify("disk space low", level=AlertLevel.WARNING)
        assert ok is True
        assert len(sender.sent) == 1
        # Format includes a level marker.
        assert "[!]" in sender.sent[0]
        assert "disk space low" in sender.sent[0]

    async def test_each_level_has_distinct_marker(self):
        sender = FakeSender()
        router = AlertRouter(send=sender)
        for level in AlertLevel:
            await router.notify("x", level=level)
        markers = [m.split("] ")[0] + "]" for m in sender.sent]
        # All four markers distinct.
        assert len(set(markers)) == 4

    async def test_send_failure_returns_false_not_raises(self):
        sender = FakeSender()
        sender.next_exc = RuntimeError("telegram down")
        router = AlertRouter(send=sender)
        ok = await router.notify("anything", level=AlertLevel.ERROR)
        assert ok is False  # send failed but we didn't raise


class TestDedup:
    async def test_no_key_always_sends(self):
        sender = FakeSender()
        router = AlertRouter(send=sender, dedupe_window_s=60.0)
        await router.notify("a", level=AlertLevel.INFO)
        await router.notify("a", level=AlertLevel.INFO)
        assert len(sender.sent) == 2

    async def test_with_key_suppresses_within_window(self):
        sender = FakeSender()
        router = AlertRouter(send=sender, dedupe_window_s=60.0)
        ok1 = await router.notify("a", level=AlertLevel.INFO, key="k")
        ok2 = await router.notify("a", level=AlertLevel.INFO, key="k")
        assert ok1 is True
        assert ok2 is False
        assert len(sender.sent) == 1

    async def test_different_keys_dont_dedupe(self):
        sender = FakeSender()
        router = AlertRouter(send=sender, dedupe_window_s=60.0)
        await router.notify("a", level=AlertLevel.INFO, key="k1")
        await router.notify("a", level=AlertLevel.INFO, key="k2")
        assert len(sender.sent) == 2

    async def test_dedup_window_elapses(self):
        sender = FakeSender()
        router = AlertRouter(send=sender, dedupe_window_s=0.05)
        await router.notify("a", level=AlertLevel.INFO, key="k")
        await asyncio.sleep(0.1)
        await router.notify("a", level=AlertLevel.INFO, key="k")
        assert len(sender.sent) == 2


# ────────────────────────────────────────────────────────────────────────────
# Phase 7.6d: system_events persistence
# ────────────────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture
async def session_factory(engine):
    return async_sessionmaker(engine, expire_on_commit=False)


class TestSystemEventPersistence:
    """Phase 7.6d: every notify() appends a row to system_events.

    Routing:
      - key starts with "llm_budget" → kind="budget"
      - everything else → kind="alert"
    """

    async def test_alert_writes_alert_kind_row(self, session_factory):
        sender = FakeSender()
        router = AlertRouter(send=sender, session_factory=session_factory)
        await router.notify(
            "reconcile discrepancy on AVAX",
            level=AlertLevel.WARNING,
            key="reconcile_avax",
        )
        async with session_factory() as s:
            rows = (await s.execute(select(SystemEvent))).scalars().all()
        assert len(rows) == 1
        assert rows[0].kind == "alert"
        assert rows[0].severity == "warning"
        assert rows[0].source == "alert_router"
        assert rows[0].payload["key"] == "reconcile_avax"
        assert "AVAX" in rows[0].payload["message"]

    async def test_budget_key_writes_budget_kind_row(self, session_factory):
        sender = FakeSender()
        router = AlertRouter(send=sender, session_factory=session_factory)
        await router.notify(
            "daily_spend=$4.12 of $5.00 (82%)",
            level=AlertLevel.WARNING,
            key="llm_budget_approaching",
        )
        async with session_factory() as s:
            row = (await s.execute(select(SystemEvent))).scalar_one()
        assert row.kind == "budget"
        assert row.payload["key"] == "llm_budget_approaching"

    async def test_deduped_alerts_still_persist_event(self, session_factory):
        """Deduped notify() returns False (no Telegram send) but still
        appends a row — operator wants to see the recurrence in the
        dashboard timeline."""
        sender = FakeSender()
        router = AlertRouter(
            send=sender,
            dedupe_window_s=60.0,
            session_factory=session_factory,
        )
        await router.notify("x", level=AlertLevel.INFO, key="k")
        await router.notify("x", level=AlertLevel.INFO, key="k")
        async with session_factory() as s:
            rows = (await s.execute(select(SystemEvent))).scalars().all()
        # Telegram-sent count is 1 (dedup), but system_events count is 2.
        assert len(sender.sent) == 1
        assert len(rows) == 2

    async def test_no_session_factory_skips_persistence(
        self, session_factory,
    ):
        """When constructed without a session_factory, AlertRouter
        behaves exactly as it did pre-7.6d — no rows written, but
        notify() still returns True."""
        sender = FakeSender()
        router = AlertRouter(send=sender)
        await router.notify("x", level=AlertLevel.INFO)
        async with session_factory() as s:
            rows = (await s.execute(select(SystemEvent))).scalars().all()
        assert rows == []

    @pytest.mark.parametrize(
        "level,expected_severity",
        [
            (AlertLevel.INFO, "info"),
            (AlertLevel.WARNING, "warning"),
            (AlertLevel.ERROR, "error"),
            (AlertLevel.CRITICAL, "error"),
        ],
    )
    async def test_severity_mapping(
        self, session_factory, level, expected_severity,
    ):
        sender = FakeSender()
        router = AlertRouter(send=sender, session_factory=session_factory)
        await router.notify("x", level=level)
        async with session_factory() as s:
            row = (await s.execute(select(SystemEvent))).scalar_one()
        assert row.severity == expected_severity

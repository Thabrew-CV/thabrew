"""Smoke tests for the /cc control center (docs/09) — The Book tab."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from thabrew.dashboard import create_app
from thabrew.storage.models import Base, EquitySnapshot, Position, Signal


@pytest_asyncio.fixture
async def seeded_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sf = async_sessionmaker(engine, expire_on_commit=False)
    async with sf() as s:
        s.add(EquitySnapshot(
            timestamp=datetime(2026, 5, 21, tzinfo=UTC), equity=67.35,
            available_balance=50.0, unrealized_pnl=-0.55, open_position_count=1,
            high_water_mark=71.45, paper=False,
        ))
        s.add(Signal(
            id="sig-1", created_at=datetime(2026, 5, 21, tzinfo=UTC),
            source="market_sweep", symbol="SOL", venue="hyperliquid",
            side="long", confidence=0.72, suggested_stop_pct=0.012,
            suggested_tp_pct=0.025,
            payload=json.dumps({
                "thesis": "momentum continuation on a volume breakout",
                "catalyst": "3x volume spike",
            }),
        ))
        s.add(Position(
            id="p1", signal_id="sig-1", symbol="SOL", venue="hyperliquid",
            side="long", entry_time=datetime(2026, 5, 21, tzinfo=UTC),
            entry_price=86.78, quantity=2.72, leverage=8.0,
            current_stop_price=85.73, current_tp_price=89.55, paper=False,
        ))
        await s.commit()
    yield sf
    await engine.dispose()


@pytest_asyncio.fixture
async def empty_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def test_book_renders_position_as_story(seeded_factory):
    client = TestClient(create_app(seeded_factory))
    r = client.get("/cc/book?mode=live")
    assert r.status_code == 200
    body = r.text
    # The 5-tab shell.
    for tab in ("Book", "Brain", "Playbook", "Safety", "Learn"):
        assert f">{tab}</a>" in body
    # Glance-first: KPI band + big stats + gauge, story behind a tap.
    assert "SOL" in body
    assert ">UP</span>" in body                 # direction badge
    assert "If all stops fire" in body          # KPI band
    assert "If it wins" in body                 # stat
    assert "Max loss" in body                   # stat
    assert "Confidence" in body and "72%" in body
    assert "target" in body                     # the stop->TP gauge
    assert "Why we took this" in body           # progressive-disclosure summary
    # The AI thesis is present (inside the expandable), not at the glance.
    assert "momentum continuation on a volume breakout" in body
    # Equity headline from the snapshot.
    assert "$67.35" in body


def test_book_empty_state(empty_factory):
    client = TestClient(create_app(empty_factory))
    r = client.get("/cc/book?mode=live")
    assert r.status_code == 200
    assert "No open trades right now" in r.text


def test_other_tabs_render_coming_soon(empty_factory):
    client = TestClient(create_app(empty_factory))
    for tab, marker in (
        ("brain", "The Brain"),
        ("playbook", "The Playbook"),
        ("safety", "The Safety Net"),
        ("learn", "Learn"),
    ):
        r = client.get(f"/cc/{tab}")
        assert r.status_code == 200
        assert marker in r.text


def test_unknown_tab_falls_back_to_book(empty_factory):
    client = TestClient(create_app(empty_factory))
    r = client.get("/cc/garbage")
    assert r.status_code == 200
    assert "No open trades right now" in r.text  # book empty state


def test_bare_cc_defaults_to_book(empty_factory):
    client = TestClient(create_app(empty_factory))
    r = client.get("/cc")
    assert r.status_code == 200
    assert 'href="/cc/book"' in r.text

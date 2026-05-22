"""Tests for the per-project cost panel (docs/COSTING.md)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest_asyncio
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from thabrew.dashboard.cc_queries import project_cost, x_spend_today
from thabrew.storage.models import Base
from thabrew.storage.system_events import write_system_event


@pytest_asyncio.fixture
async def sf() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


_TODAY = datetime.now(UTC).date().isoformat()


async def _seed_x_spend(sf, spent, *, date=_TODAY, paper=True):
    await write_system_event(
        sf, kind="x_spend", severity="info", source="test",
        payload={"date": date, "spent_usd": spent, "paper": paper},
    )


class TestXSpendToday:
    async def test_returns_max_for_today(self, sf):
        await _seed_x_spend(sf, 0.50)
        await _seed_x_spend(sf, 1.25)        # later, higher
        assert await x_spend_today(sf, paper=True) == 1.25

    async def test_ignores_other_day_and_mode(self, sf):
        await _seed_x_spend(sf, 9.0, date="2020-01-01")   # old day
        await _seed_x_spend(sf, 3.0, paper=False)          # live, not paper
        assert await x_spend_today(sf, paper=True) == 0.0

    async def test_empty_is_zero(self, sf):
        assert await x_spend_today(sf, paper=True) == 0.0


class TestProjectCost:
    async def test_hyperliquid_book(self, sf):
        pc = await project_cost(
            sf, venue="hl", paper=True, llm_today_usd=2.34,
            hl_ai_budget=5.0, pm_ai_budget=5.0, x_soft=5.0, x_hard=10.0,
        )
        assert pc.book == "Hyperliquid"
        assert pc.ai_spent_usd == 2.34 and pc.ai_budget_usd == 5.0
        assert pc.x_spent_usd is None        # X is not an HL cost

    async def test_polymarket_book_includes_x_and_zero_ai(self, sf):
        await _seed_x_spend(sf, 1.10)
        pc = await project_cost(
            sf, venue="pm", paper=True, llm_today_usd=2.34,
            hl_ai_budget=5.0, pm_ai_budget=5.0, x_soft=5.0, x_hard=10.0,
        )
        assert pc.book == "Polymarket"
        assert pc.ai_spent_usd == 0.0        # PM AI is $0 until funded
        assert pc.x_spent_usd == 1.10
        assert pc.x_soft_usd == 5.0 and pc.x_hard_usd == 10.0

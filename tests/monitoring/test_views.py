"""Tests for thabrew.monitoring.views — pure formatting against real DB."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest_asyncio
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    async_sessionmaker,
    create_async_engine,
)

from thabrew.monitoring import views
from thabrew.storage.models import (
    Base,
    BotState,
    BotStatus,
    EquitySnapshot,
    LLMCall,
    Position,
    Trade,
)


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


async def _seed_running_state(session_factory) -> None:
    async with session_factory() as session:
        session.add(BotState(
            id=1, status=BotStatus.RUNNING.value, halt_reason=None,
            halted_at=None, paper_mode=True, updated_at=datetime.now(UTC),
        ))
        await session.commit()


# ── status ──────────────────────────────────────────────────────────────────


class TestStatus:
    async def test_status_with_no_data(self, session_factory):
        out = await views.render_status(session_factory)
        assert "no snapshots yet" in out
        assert "0 open" in out

    async def test_status_with_snapshot(self, session_factory):
        await _seed_running_state(session_factory)
        async with session_factory() as session:
            session.add(EquitySnapshot(
                timestamp=datetime.now(UTC), equity=1234.56,
                available_balance=1000.0, unrealized_pnl=12.3,
                open_position_count=2, high_water_mark=1500.0,
            ))
            await session.commit()
        out = await views.render_status(session_factory)
        assert "1,234.56" in out
        assert "1,500.00" in out
        assert "running" in out

    async def test_status_halt_reason_surfaces(self, session_factory):
        async with session_factory() as session:
            session.add(BotState(
                id=1, status=BotStatus.HALTED_MANUAL.value,
                halt_reason="investigating drift", halted_at=datetime.now(UTC),
                paper_mode=True, updated_at=datetime.now(UTC),
            ))
            await session.commit()
        out = await views.render_status(session_factory)
        assert "halted_manual" in out
        assert "investigating drift" in out


# ── positions ──────────────────────────────────────────────────────────────


class TestPositions:
    async def test_empty(self, session_factory):
        out = await views.render_positions(session_factory)
        assert "No open positions" in out

    async def test_lists_open_positions(self, session_factory):
        async with session_factory() as session:
            session.add(Position(
                id="p1", signal_id=None, symbol="BTC", venue="hyperliquid",
                side="long", entry_time=datetime.now(UTC), entry_price=50000.0,
                quantity=0.05, leverage=5.0,
                current_stop_price=49000.0, current_tp_price=52000.0,
                exchange_order_id="o1", exchange_stop_order_id="o2",
                exchange_tp_order_id="o3",
                last_synced_at=datetime.now(UTC),
            ))
            await session.commit()
        out = await views.render_positions(session_factory)
        assert "BTC" in out
        assert "long" in out
        assert "50,000" in out or "50000" in out


# ── pnl ─────────────────────────────────────────────────────────────────────


class TestPnL:
    async def test_unknown_window(self, session_factory):
        out = await views.render_pnl(session_factory, "year")
        assert "unknown window" in out

    async def test_no_trades(self, session_factory):
        out = await views.render_pnl(session_factory, "day")
        assert "no closed trades" in out

    async def test_aggregates_window(self, session_factory):
        now = datetime.now(UTC)
        async with session_factory() as session:
            # Two wins, one loss, all today.
            for i, pnl in enumerate([10.0, 20.0, -5.0]):
                session.add(Trade(
                    id=f"t{i}", signal_id=None, symbol="BTC",
                    venue="hyperliquid", side="long",
                    entry_time=now - timedelta(hours=2),
                    entry_price=50000.0, exit_time=now - timedelta(minutes=10),
                    exit_price=50000.0 + pnl * 20,  # placeholder
                    quantity=0.05, leverage=5.0,
                    notional_at_entry=2500.0, realized_pnl=pnl,
                    realized_pnl_pct=pnl / 1000, fees_paid=0,
                    exit_reason="tp",
                ))
            await session.commit()
        out = await views.render_pnl(session_factory, "day")
        assert "+$25.00" in out
        assert "win rate: 66.7%" in out or "66.7" in out

    async def test_window_filter(self, session_factory):
        """Trades older than the window are excluded."""
        now = datetime.now(UTC)
        async with session_factory() as session:
            # 10 days ago — excluded from day, included in week+ month
            session.add(Trade(
                id="old", signal_id=None, symbol="BTC", venue="hyperliquid",
                side="long", entry_time=now - timedelta(days=10),
                entry_price=50000, exit_time=now - timedelta(days=10),
                exit_price=50100, quantity=0.05, leverage=5.0,
                notional_at_entry=2500.0, realized_pnl=100.0,
                realized_pnl_pct=0.10, fees_paid=0, exit_reason="tp",
            ))
            await session.commit()
        day_out = await views.render_pnl(session_factory, "day")
        week_out = await views.render_pnl(session_factory, "week")
        month_out = await views.render_pnl(session_factory, "month")
        assert "no closed trades" in day_out
        assert "no closed trades" in week_out
        assert "+$100.00" in month_out


# ── trades ──────────────────────────────────────────────────────────────────


class TestTrades:
    async def test_empty(self, session_factory):
        out = await views.render_trades(session_factory)
        assert "No closed trades" in out

    async def test_lists_most_recent_first(self, session_factory):
        now = datetime.now(UTC)
        async with session_factory() as session:
            for i in range(5):
                session.add(Trade(
                    id=f"t{i}", signal_id=None, symbol=f"SYM{i}",
                    venue="bybit", side="long",
                    entry_time=now - timedelta(hours=i + 1),
                    entry_price=100.0, exit_time=now - timedelta(hours=i),
                    exit_price=101.0, quantity=1.0, leverage=1.0,
                    notional_at_entry=100.0, realized_pnl=float(i),
                    realized_pnl_pct=0.01, fees_paid=0, exit_reason="tp",
                ))
            await session.commit()
        out = await views.render_trades(session_factory, n=3)
        # Most recent (i=0, hour=-0) should appear first → SYM0.
        first_line = out.splitlines()[1]
        assert "SYM0" in first_line

    async def test_clamps_count(self, session_factory):
        # n outside [1, 50] should be clamped.
        async with session_factory() as session:
            session.add(Trade(
                id="t1", signal_id=None, symbol="BTC", venue="hyperliquid",
                side="long", entry_time=datetime.now(UTC),
                entry_price=50000, exit_time=datetime.now(UTC),
                exit_price=51000, quantity=0.05, leverage=5.0,
                notional_at_entry=2500, realized_pnl=50, realized_pnl_pct=0.05,
                fees_paid=0, exit_reason="tp",
            ))
            await session.commit()
        # n=999 should still produce a valid output (clamped to 50).
        out = await views.render_trades(session_factory, n=999)
        assert "BTC" in out


# ── budget ──────────────────────────────────────────────────────────────────


class TestBudget:
    async def test_no_calls(self, session_factory):
        out = await views.render_budget(session_factory)
        assert "$0.0000" in out
        assert "calls:    0" in out

    async def test_aggregates_today(self, session_factory):
        now = datetime.now(UTC)
        async with session_factory() as session:
            session.add(LLMCall(
                id="l1", timestamp=now, model="sonnet-4-6",
                purpose="event_analysis", input_tokens=1000, output_tokens=200,
                cost_usd=0.012, latency_ms=850, request_hash="x", response={},
            ))
            await session.commit()
        out = await views.render_budget(session_factory)
        assert "calls:    1" in out
        assert "$0.0120" in out


# ── dashboard composite ─────────────────────────────────────────────────────


class TestDashboard:
    async def test_renders_clean_when_empty(self, session_factory):
        out = await views.render_dashboard(session_factory)
        # Composite includes status + positions + pnl + trades.
        assert "thabrew status" in out
        assert "No open positions" in out
        assert "P&L (day" in out
        assert "No closed trades" in out

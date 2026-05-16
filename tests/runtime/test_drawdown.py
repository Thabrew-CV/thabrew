"""Tests for `thabrew.runtime.drawdown.DrawdownHaltOrchestrator`.

Cover:
  - Healthy equity → no trigger.
  - Drawdown <= threshold → trigger, set bot_state.status,
    force_close every open paper position.
  - Idempotent once halted.
  - Empty bot_state → no-op.
  - Alert callback invoked on trigger.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from thabrew.execution.order_manager import OrderManager
from thabrew.execution.paper_client import PaperClient
from thabrew.runtime.drawdown import DrawdownHaltOrchestrator
from thabrew.storage.models import (
    BotState,
    BotStatus,
    EquitySnapshot,
    Position,
    Trade,
)


class _FakeMidProvider:
    def __init__(self, mids: dict[str, float]) -> None:
        self._mids = dict(mids)

    async def fetch_mid_prices(
        self, symbols: list[str] | None = None
    ) -> dict[str, float]:
        if symbols is None:
            return dict(self._mids)
        return {s: self._mids[s] for s in symbols if s in self._mids}


async def _seed_bot_state_running(session_factory):
    async with session_factory() as session:
        session.add(
            BotState(
                id=1,
                status=BotStatus.RUNNING.value,
                paper_mode=True,
                updated_at=datetime.now(UTC),
            )
        )
        await session.commit()


async def _seed_equity(session_factory, *, equity: float, hwm: float):
    async with session_factory() as session:
        session.add(
            EquitySnapshot(
                timestamp=datetime.now(UTC),
                equity=equity,
                available_balance=equity,
                unrealized_pnl=0.0,
                open_position_count=0,
                high_water_mark=hwm,
            )
        )
        await session.commit()


async def test_no_bot_state_is_noop(session_factory):
    om = _make_om(session_factory)
    orch = DrawdownHaltOrchestrator(
        order_managers={"hyperliquid": om},
        session_factory=session_factory,
        paper=True,
    )
    assert await orch.tick_once() is False


async def test_healthy_equity_does_not_trigger(session_factory):
    await _seed_bot_state_running(session_factory)
    await _seed_equity(session_factory, equity=950.0, hwm=1000.0)  # -5%
    om = _make_om(session_factory)
    orch = DrawdownHaltOrchestrator(
        order_managers={"hyperliquid": om},
        session_factory=session_factory,
        paper=True,
    )
    assert await orch.tick_once() is False
    async with session_factory() as session:
        bs = await session.get(BotState, 1)
    assert bs.status == BotStatus.RUNNING.value


async def test_drawdown_breach_halts_and_closes_positions(session_factory):
    await _seed_bot_state_running(session_factory)
    # Drawdown threshold is -60% post the 2026-05 venture-sizing pivot.
    # Seed equity 350 vs HWM 1000 -> -65%, well past the halt.
    await _seed_equity(session_factory, equity=350.0, hwm=1000.0)

    # Wire a real paper client + OM with one open paper position.
    mids = _FakeMidProvider({"BTC": 80000.0})
    pc = PaperClient(
        mid_provider=mids, session_factory=session_factory,
        starting_equity_usd=1000.0, slippage_bps=0.0,
    )
    om = OrderManager(client=pc, session_factory=session_factory, paper=True)

    # Seed an open paper Position directly + mirror into the PaperClient.
    pos_id = str(uuid4())
    async with session_factory() as session:
        session.add(
            Position(
                id=pos_id,
                signal_id=None,
                symbol="BTC", venue="hyperliquid", side="long",
                entry_time=datetime.now(UTC),
                entry_price=80000.0,
                quantity=0.01, leverage=1.0,
                current_stop_price=78000.0, current_tp_price=82000.0,
                exchange_order_id="seed-entry",
                exchange_stop_order_id="seed-sl",
                exchange_tp_order_id="seed-tp",
                last_synced_at=datetime.now(UTC),
                paper=True,
            )
        )
        await session.commit()
    await pc.rehydrate_from_db()

    alert_calls = []

    async def alert(event: str, payload: dict) -> None:
        alert_calls.append((event, payload))

    orch = DrawdownHaltOrchestrator(
        order_managers={"hyperliquid": om},
        session_factory=session_factory,
        paper=True,
        alert=alert,
    )
    assert await orch.tick_once() is True

    async with session_factory() as session:
        bs = await session.get(BotState, 1)
        positions = list((await session.execute(select(Position))).scalars().all())
        trades = list((await session.execute(select(Trade))).scalars().all())
    assert bs.status == BotStatus.HALTED_DRAWDOWN.value
    assert "drawdown" in (bs.halt_reason or "").lower()
    # Position force-closed → Position row removed, Trade row appended.
    assert positions == []
    assert len(trades) == 1
    assert trades[0].exit_reason == "drawdown_halt"
    assert trades[0].paper is True
    # Alert fired.
    assert alert_calls
    assert alert_calls[0][0] == "drawdown_halt_triggered"


async def test_idempotent_when_already_halted(session_factory):
    async with session_factory() as session:
        session.add(
            BotState(
                id=1,
                status=BotStatus.HALTED_DRAWDOWN.value,
                paper_mode=True,
                halted_at=datetime.now(UTC) - timedelta(hours=1),
                updated_at=datetime.now(UTC),
            )
        )
        await session.commit()
    await _seed_equity(session_factory, equity=400.0, hwm=1000.0)
    om = _make_om(session_factory)
    orch = DrawdownHaltOrchestrator(
        order_managers={"hyperliquid": om},
        session_factory=session_factory,
        paper=True,
    )
    # Already halted → tick is a no-op (False = "no transition this tick").
    assert await orch.tick_once() is False


def _make_om(session_factory):
    """Cheap OrderManager backed by a minimal paper client. Not exercised
    end-to-end in the negative tests."""
    mids = _FakeMidProvider({})
    pc = PaperClient(
        mid_provider=mids, session_factory=session_factory,
        starting_equity_usd=1000.0, slippage_bps=0.0,
    )
    return OrderManager(client=pc, session_factory=session_factory, paper=True)


def test_rejects_bad_args(session_factory):
    om = _make_om(session_factory)
    with pytest.raises(ValueError, match="order_managers"):
        DrawdownHaltOrchestrator(
            order_managers={}, session_factory=session_factory, paper=True,
        )
    with pytest.raises(ValueError, match="interval_s"):
        DrawdownHaltOrchestrator(
            order_managers={"hyperliquid": om},
            session_factory=session_factory,
            paper=True,
            interval_s=0,
        )

"""Tests for `thabrew.runtime.account_state.build_account_state`."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from thabrew.runtime.account_state import build_account_state
from thabrew.storage.models import BotState, BotStatus, EquitySnapshot, Trade
from thabrew.storage.schemas import (
    Balance,
    ExchangePosition,
)


class _FakeClient:
    def __init__(self, equity: float, positions: list[ExchangePosition]) -> None:
        self._equity = equity
        self._positions = positions

    venue: str = "hyperliquid"

    async def get_balance(self) -> Balance:
        return Balance(
            venue="hyperliquid",
            equity=self._equity,
            available=self._equity,
            used_margin=0.0,
        )

    async def get_positions(self) -> list[ExchangePosition]:
        return list(self._positions)


async def _seed_bot_state_running(session_factory):
    async with session_factory() as session:
        session.add(
            BotState(
                id=1,
                status=BotStatus.RUNNING.value,
                halt_reason=None,
                halted_at=None,
                paper_mode=True,
                updated_at=datetime.now(UTC),
            )
        )
        await session.commit()


async def test_build_account_state_minimal(session_factory):
    await _seed_bot_state_running(session_factory)
    client = _FakeClient(equity=1000.0, positions=[])
    snap = await build_account_state(
        client=client,
        session_factory=session_factory,
        market_24h_volume_usd=100_000_000.0,
        market_last_hour_volume_usd=4_000_000.0,
    )
    assert snap.equity == 1000.0
    # No prior snapshots → HWM falls back to current equity.
    assert snap.high_water_mark == 1000.0
    assert snap.daily_starting_equity == 1000.0
    assert snap.bot_status == "running"
    assert snap.open_positions == []


async def test_build_account_state_with_equity_snapshot(session_factory):
    await _seed_bot_state_running(session_factory)
    now = datetime.now(UTC)
    async with session_factory() as session:
        # Historic snapshot with higher HWM.
        session.add(
            EquitySnapshot(
                timestamp=now - timedelta(days=5),
                equity=2000.0,
                available_balance=2000.0,
                unrealized_pnl=0.0,
                open_position_count=0,
                high_water_mark=2000.0,
            )
        )
        await session.commit()
    client = _FakeClient(equity=1500.0, positions=[])
    snap = await build_account_state(
        client=client,
        session_factory=session_factory,
        market_24h_volume_usd=100_000_000.0,
        market_last_hour_volume_usd=4_000_000.0,
        now=now,
    )
    assert snap.high_water_mark == 2000.0


async def test_build_account_state_open_position_mapped(session_factory):
    await _seed_bot_state_running(session_factory)
    client = _FakeClient(
        equity=1000.0,
        positions=[
            ExchangePosition(
                venue="hyperliquid", symbol="BTC", side="long",
                quantity=0.01, entry_price=80000.0,
                unrealized_pnl=10.0, leverage=1.0,
            )
        ],
    )
    snap = await build_account_state(
        client=client,
        session_factory=session_factory,
        market_24h_volume_usd=100_000_000.0,
        market_last_hour_volume_usd=4_000_000.0,
    )
    assert len(snap.open_positions) == 1
    assert snap.open_positions[0].symbol == "BTC"


async def test_build_account_state_cooldown_from_recent_paper_trade(
    session_factory,
):
    await _seed_bot_state_running(session_factory)
    now = datetime.now(UTC)
    # A paper trade closed 30 min ago — should produce a 6h cooldown by default.
    async with session_factory() as session:
        session.add(
            Trade(
                id=str(uuid4()),
                signal_id=None,
                symbol="BTC", venue="hyperliquid", side="long",
                entry_time=now - timedelta(hours=2),
                entry_price=80000.0,
                exit_time=now - timedelta(minutes=30),
                exit_price=80500.0,
                quantity=0.01, leverage=1.0,
                notional_at_entry=800.0,
                realized_pnl=5.0, realized_pnl_pct=0.0,
                fees_paid=0.0, exit_reason="manual",
                payload=None,
                paper=True,
            )
        )
        await session.commit()
    client = _FakeClient(equity=1000.0, positions=[])
    snap = await build_account_state(
        client=client,
        session_factory=session_factory,
        market_24h_volume_usd=100_000_000.0,
        market_last_hour_volume_usd=4_000_000.0,
        paper=True,
        cooldown_hours=6.0,
        now=now,
    )
    assert "BTC" in snap.cooldown_until_by_symbol
    # 30 min ago + 6h = 5.5h in the future.
    expected = now - timedelta(minutes=30) + timedelta(hours=6.0)
    assert abs(
        (snap.cooldown_until_by_symbol["BTC"] - expected).total_seconds()
    ) < 5


async def test_build_account_state_unknown_status_coerces_to_halted(
    session_factory,
):
    async with session_factory() as session:
        session.add(
            BotState(
                id=1,
                status="something_weird",
                halt_reason=None,
                halted_at=None,
                paper_mode=True,
                updated_at=datetime.now(UTC),
            )
        )
        await session.commit()
    client = _FakeClient(equity=1000.0, positions=[])
    snap = await build_account_state(
        client=client,
        session_factory=session_factory,
        market_24h_volume_usd=100_000_000.0,
        market_last_hour_volume_usd=4_000_000.0,
    )
    assert snap.bot_status == "halted_manual"

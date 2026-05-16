"""Smoke tests for SQLAlchemy ORM models — round-trip every table."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from thabrew.storage.models import (
    BotState,
    BotStatus,
    Candle,
    EquitySnapshot,
    FundingRate,
    LLMCall,
    Position,
    Signal,
    Trade,
    UniverseSnapshot,
)


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


async def test_candle_round_trip(session: AsyncSession) -> None:
    ts = _now()
    session.add(
        Candle(
            venue="hyperliquid",
            symbol="BTC",
            timeframe="4h",
            timestamp=ts,
            open=50000.0,
            high=50500.0,
            low=49800.0,
            close=50300.0,
            volume=120.5,
        )
    )
    await session.commit()

    result = await session.execute(select(Candle).where(Candle.symbol == "BTC"))
    row = result.scalar_one()
    assert row.close == 50300.0
    assert row.timestamp == ts
    assert row.venue == "hyperliquid"


async def test_candle_pk_collision_raises(session: AsyncSession) -> None:
    ts = _now()
    base = dict(
        venue="hyperliquid",
        symbol="ETH",
        timeframe="15m",
        timestamp=ts,
        open=1.0,
        high=1.0,
        low=1.0,
        close=1.0,
        volume=1.0,
    )
    session.add(Candle(**base))
    await session.commit()

    session.add(Candle(**base))
    with pytest.raises(IntegrityError):
        await session.commit()
    await session.rollback()


async def test_funding_rate_round_trip(session: AsyncSession) -> None:
    session.add(
        FundingRate(venue="bybit", symbol="BTCUSDT", timestamp=_now(), rate=0.0001)
    )
    await session.commit()
    rows = (await session.execute(select(FundingRate))).scalars().all()
    assert len(rows) == 1
    assert rows[0].rate == 0.0001


async def test_universe_snapshot_round_trip(session: AsyncSession) -> None:
    snap = _now()
    session.add_all(
        [
            UniverseSnapshot(
                snapshot_at=snap, venue="hyperliquid", symbol="BTC",
                rank=1, volume_24h_usd=1_500_000_000.0,
            ),
            UniverseSnapshot(
                snapshot_at=snap, venue="hyperliquid", symbol="ETH",
                rank=2, volume_24h_usd=900_000_000.0,
            ),
        ]
    )
    await session.commit()
    rows = (await session.execute(
        select(UniverseSnapshot).order_by(UniverseSnapshot.rank)
    )).scalars().all()
    assert [r.symbol for r in rows] == ["BTC", "ETH"]


async def test_signal_with_payload(session: AsyncSession) -> None:
    sid = str(uuid.uuid4())
    session.add(
        Signal(
            id=sid,
            created_at=_now(),
            source="trend",
            symbol="BTC",
            venue="hyperliquid",
            side="long",
            confidence=0.78,
            suggested_stop_pct=0.02,
            suggested_tp_pct=0.05,
            payload={"ema_fast": 51000, "ema_slow": 49800},
            outcome=None,
            outcome_reason=None,
            trade_id=None,
        )
    )
    await session.commit()
    row = (await session.execute(select(Signal).where(Signal.id == sid))).scalar_one()
    assert row.payload["ema_fast"] == 51000


async def test_trade_round_trip(session: AsyncSession) -> None:
    tid = str(uuid.uuid4())
    entry = _now()
    session.add(
        Trade(
            id=tid,
            signal_id=None,
            symbol="BTC",
            venue="hyperliquid",
            side="long",
            entry_time=entry,
            entry_price=50000.0,
            exit_time=entry,
            exit_price=51000.0,
            quantity=0.05,
            leverage=5.0,
            notional_at_entry=2500.0,
            realized_pnl=50.0,
            realized_pnl_pct=0.01,
            fees_paid=1.25,
            exit_reason="tp",
        )
    )
    await session.commit()
    row = (await session.execute(select(Trade).where(Trade.id == tid))).scalar_one()
    assert row.realized_pnl == 50.0
    assert row.exit_reason == "tp"


async def test_position_round_trip(session: AsyncSession) -> None:
    pid = str(uuid.uuid4())
    session.add(
        Position(
            id=pid, signal_id=None, symbol="ETH", venue="hyperliquid",
            side="short", entry_time=_now(), entry_price=3000.0,
            quantity=0.5, leverage=3.0,
            current_stop_price=3100.0, current_tp_price=2800.0,
            exchange_order_id="o-1",
        )
    )
    await session.commit()
    row = (await session.execute(select(Position).where(Position.id == pid))).scalar_one()
    assert row.current_stop_price == 3100.0


async def test_equity_snapshot(session: AsyncSession) -> None:
    ts = _now()
    session.add(
        EquitySnapshot(
            timestamp=ts, equity=1000.0, available_balance=500.0,
            unrealized_pnl=10.0, open_position_count=1, high_water_mark=1100.0,
        )
    )
    await session.commit()
    row = (await session.execute(select(EquitySnapshot))).scalar_one()
    assert row.equity == 1000.0


async def test_bot_state_singleton(session: AsyncSession) -> None:
    session.add(
        BotState(
            id=1, status=BotStatus.RUNNING.value, halt_reason=None,
            halted_at=None, paper_mode=True, updated_at=_now(),
        )
    )
    await session.commit()
    rows = (await session.execute(select(BotState))).scalars().all()
    assert len(rows) == 1
    assert rows[0].status == "running"

    # Inserting a second row with id != 1 violates the singleton check.
    session.add(
        BotState(
            id=2, status=BotStatus.RUNNING.value, halt_reason=None,
            halted_at=None, paper_mode=True, updated_at=_now(),
        )
    )
    with pytest.raises(IntegrityError):
        await session.commit()
    await session.rollback()


async def test_llm_call_round_trip(session: AsyncSession) -> None:
    cid = str(uuid.uuid4())
    session.add(
        LLMCall(
            id=cid, timestamp=_now(), model="claude-sonnet-4-6",
            purpose="event_analysis", input_tokens=1500, output_tokens=400,
            cost_usd=0.012, latency_ms=850, request_hash="abc123",
            response={"venue": "hyperliquid", "side": "long"},
        )
    )
    await session.commit()
    row = (await session.execute(select(LLMCall).where(LLMCall.id == cid))).scalar_one()
    assert row.response["venue"] == "hyperliquid"
    assert row.cost_usd == 0.012

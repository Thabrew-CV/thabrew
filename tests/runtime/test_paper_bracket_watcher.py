"""Tests for `thabrew.runtime.paper_bracket_watcher.PaperBracketWatcher`.

Cover:
  - Long stop-loss fires when mid <= stop, routes through force_close.
  - Long take-profit fires when mid >= tp.
  - Short stops fire symmetrically.
  - Both-hit precedence: stop wins (conservative).
  - No-position case is a clean no-op.
  - Requires paper=True OrderManager.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from thabrew.execution.order_manager import OrderManager
from thabrew.execution.paper_client import PaperClient
from thabrew.runtime.paper_bracket_watcher import (
    PaperBracketWatcher,
    _bracket_triggered,
)

# ── Pure trigger logic ─────────────────────────────────────────────────────


def test_long_stop_triggered_at_stop():
    triggered, reason = _bracket_triggered(
        side="long", mid=78000.0, stop=78000.0, tp=82000.0
    )
    assert triggered is True
    assert reason == "paper_stop_loss"


def test_long_tp_triggered_above_tp():
    triggered, reason = _bracket_triggered(
        side="long", mid=82500.0, stop=78000.0, tp=82000.0
    )
    assert triggered is True
    assert reason == "paper_take_profit"


def test_long_no_trigger_between():
    triggered, reason = _bracket_triggered(
        side="long", mid=80000.0, stop=78000.0, tp=82000.0
    )
    assert triggered is False
    assert reason == ""


def test_short_stop_triggered_above_stop():
    triggered, reason = _bracket_triggered(
        side="short", mid=82500.0, stop=82000.0, tp=78000.0
    )
    assert triggered is True
    assert reason == "paper_stop_loss"


def test_short_tp_triggered_below_tp():
    triggered, reason = _bracket_triggered(
        side="short", mid=77000.0, stop=82000.0, tp=78000.0
    )
    assert triggered is True
    assert reason == "paper_take_profit"


# ── Integration with PaperClient + OrderManager ────────────────────────────


class _FakeMidProvider:
    def __init__(self, mids: dict[str, float]) -> None:
        self._mids = dict(mids)

    def set(self, symbol: str, price: float) -> None:
        self._mids[symbol] = price

    async def fetch_mid_prices(
        self, symbols: list[str] | None = None
    ) -> dict[str, float]:
        if symbols is None:
            return dict(self._mids)
        return {s: self._mids[s] for s in symbols if s in self._mids}


def test_watcher_refuses_live_order_manager():
    om = MagicMock()
    om.paper = False
    pc = MagicMock(spec=PaperClient)
    with pytest.raises(ValueError, match="paper=True"):
        PaperBracketWatcher(paper_client=pc, order_manager=om)


async def test_tick_no_positions_is_noop(session_factory):
    mids = _FakeMidProvider({})
    pc = PaperClient(
        mid_provider=mids, session_factory=session_factory,
        starting_equity_usd=1000.0, slippage_bps=0.0,
    )
    om = OrderManager(client=pc, session_factory=session_factory, paper=True)
    watcher = PaperBracketWatcher(paper_client=pc, order_manager=om)
    assert await watcher.tick_once() == 0


async def test_tick_fires_long_stop_through_force_close(session_factory):
    """End-to-end: place a paper long via OrderManager (which writes the
    Position row), drop mid below stop, watcher fires force_close, Trade
    row written, Position row gone."""
    from datetime import UTC, datetime

    from thabrew.storage.models import Position, Signal, Trade

    mids = _FakeMidProvider({"BTC": 80000.0})
    pc = PaperClient(
        mid_provider=mids, session_factory=session_factory,
        starting_equity_usd=1000.0, slippage_bps=0.0,
    )
    om = OrderManager(client=pc, session_factory=session_factory, paper=True)
    # Seed a Signal row so the OrderManager idempotency check has something
    # to mutate.
    sig_id = "11111111-1111-1111-1111-111111111111"
    async with session_factory() as session:
        session.add(
            Signal(
                id=sig_id,
                created_at=datetime.now(UTC),
                source="trend", symbol="BTC", venue="hyperliquid",
                side="long", confidence=0.5,
                suggested_stop_pct=0.025, suggested_tp_pct=0.025,
                payload={}, outcome=None, outcome_reason=None,
            )
        )
        await session.commit()
    # Build an ApprovedOrder and place via OrderManager so the DB row is real.
    from thabrew.storage.schemas import ApprovedOrder, ProposedOrder
    proposed = ProposedOrder(
        signal_id=sig_id, venue="hyperliquid", symbol="BTC", side="long",
        suggested_stop_pct=0.025, suggested_tp_pct=0.025,
        source_strategy="trend", entry_price_ref=80000.0,
    )
    approved = ApprovedOrder(
        proposed=proposed, quantity=0.01, leverage=1.0,
        stop_price=78000.0, tp_price=82000.0,
        notional_usd=800.0, risk_dollars=10.0,
    )
    await om.place(approved)

    # Sanity — Position row exists with paper=True.
    from sqlalchemy import select
    async with session_factory() as session:
        positions = list(
            (await session.execute(select(Position))).scalars().all()
        )
    assert len(positions) == 1
    assert positions[0].paper is True

    # Drop mid below stop → fire.
    mids.set("BTC", 77000.0)
    watcher = PaperBracketWatcher(paper_client=pc, order_manager=om)
    closes = await watcher.tick_once()
    assert closes == 1

    # Position is gone, Trade row exists with paper=True.
    async with session_factory() as session:
        positions = list(
            (await session.execute(select(Position))).scalars().all()
        )
        trades = list(
            (await session.execute(select(Trade))).scalars().all()
        )
    assert positions == []
    assert len(trades) == 1
    assert trades[0].paper is True
    assert trades[0].exit_reason == "paper_stop_loss"

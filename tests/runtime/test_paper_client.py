"""Tests for `thabrew.execution.paper_client.PaperClient`.

Cover:
  - place_market_with_brackets at mid +/- slippage.
  - get_balance reflects starting equity + realized + unrealized.
  - close_position consumes mid and updates realized P&L.
  - rehydrate_from_db rebuilds in-memory state from DB Position rows.
  - get_positions reports unrealized P&L correctly.
  - place refuses second long on the same symbol.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from thabrew.execution.paper_client import PaperClient
from thabrew.storage.models import Position
from thabrew.storage.schemas import OrderPlacementError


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


async def test_place_fills_at_mid_plus_slippage(session_factory):
    mids = _FakeMidProvider({"BTC": 80000.0})
    client = PaperClient(
        mid_provider=mids,
        session_factory=session_factory,
        starting_equity_usd=1000.0,
        slippage_bps=10.0,  # 0.1%
    )
    res = await client.place_market_with_brackets(
        symbol="BTC", side="long", quantity=0.001, leverage=1.0,
        stop_price=78000.0, tp_price=82000.0,
        client_order_id="abc",
    )
    # Long fill = mid * (1 + slippage); 10 bps = 0.001 → 80080.
    assert res.avg_fill_price == pytest.approx(80080.0)
    assert res.venue == "hyperliquid"
    assert res.filled_quantity == pytest.approx(0.001)
    assert res.entry_order_id.startswith("paper-entry-")
    assert res.stop_order_id is not None
    assert res.tp_order_id is not None


async def test_place_short_fills_at_mid_minus_slippage(session_factory):
    mids = _FakeMidProvider({"BTC": 80000.0})
    client = PaperClient(
        mid_provider=mids, session_factory=session_factory,
        starting_equity_usd=1000.0, slippage_bps=10.0,
    )
    res = await client.place_market_with_brackets(
        symbol="BTC", side="short", quantity=0.001, leverage=1.0,
        stop_price=82000.0, tp_price=78000.0,
        client_order_id="xyz",
    )
    assert res.avg_fill_price == pytest.approx(79920.0)


async def test_place_refuses_duplicate_symbol(session_factory):
    mids = _FakeMidProvider({"BTC": 80000.0})
    client = PaperClient(
        mid_provider=mids, session_factory=session_factory,
        starting_equity_usd=1000.0, slippage_bps=0.0,
    )
    await client.place_market_with_brackets(
        symbol="BTC", side="long", quantity=0.001, leverage=1.0,
        stop_price=78000.0, tp_price=82000.0, client_order_id="a",
    )
    with pytest.raises(OrderPlacementError, match="already open"):
        await client.place_market_with_brackets(
            symbol="BTC", side="long", quantity=0.001, leverage=1.0,
            stop_price=78000.0, tp_price=82000.0, client_order_id="b",
        )


async def test_close_position_realises_pnl_long(session_factory):
    mids = _FakeMidProvider({"BTC": 80000.0})
    client = PaperClient(
        mid_provider=mids, session_factory=session_factory,
        starting_equity_usd=1000.0, slippage_bps=0.0,
    )
    await client.place_market_with_brackets(
        symbol="BTC", side="long", quantity=0.1, leverage=1.0,
        stop_price=78000.0, tp_price=82000.0, client_order_id="t1",
    )
    mids.set("BTC", 81000.0)
    res = await client.close_position("BTC")
    # entry 80000, exit 81000, qty 0.1 → realized +100.
    assert res.avg_fill_price == pytest.approx(81000.0)
    assert client.realized_pnl() == pytest.approx(100.0)
    assert client.snapshot_positions() == []


async def test_close_position_realises_pnl_short(session_factory):
    mids = _FakeMidProvider({"BTC": 80000.0})
    client = PaperClient(
        mid_provider=mids, session_factory=session_factory,
        starting_equity_usd=1000.0, slippage_bps=0.0,
    )
    await client.place_market_with_brackets(
        symbol="BTC", side="short", quantity=0.1, leverage=1.0,
        stop_price=82000.0, tp_price=78000.0, client_order_id="t1",
    )
    mids.set("BTC", 79000.0)
    res = await client.close_position("BTC")
    assert res.avg_fill_price == pytest.approx(79000.0)
    # short entry 80000, exit 79000, qty 0.1 → realized +100.
    assert client.realized_pnl() == pytest.approx(100.0)


async def test_close_no_open_position_raises(session_factory):
    mids = _FakeMidProvider({"BTC": 80000.0})
    client = PaperClient(
        mid_provider=mids, session_factory=session_factory,
        starting_equity_usd=1000.0, slippage_bps=0.0,
    )
    with pytest.raises(OrderPlacementError, match="no paper position"):
        await client.close_position("BTC")


async def test_balance_tracks_starting_plus_realized_plus_unrealized(
    session_factory,
):
    mids = _FakeMidProvider({"BTC": 80000.0})
    client = PaperClient(
        mid_provider=mids, session_factory=session_factory,
        starting_equity_usd=1000.0, slippage_bps=0.0,
    )
    # Open a long 0.01 BTC at 80000.
    await client.place_market_with_brackets(
        symbol="BTC", side="long", quantity=0.01, leverage=2.0,
        stop_price=79000.0, tp_price=82000.0, client_order_id="b",
    )
    # Mid moves to 81000 → unrealized +10.
    mids.set("BTC", 81000.0)
    bal = await client.get_balance()
    assert bal.equity == pytest.approx(1010.0)
    # Used margin = qty * entry / leverage = 0.01 * 80000 / 2 = 400.
    assert bal.used_margin == pytest.approx(400.0)
    assert bal.available == pytest.approx(610.0)


async def test_get_positions_reports_unrealized(session_factory):
    mids = _FakeMidProvider({"ETH": 3000.0})
    client = PaperClient(
        mid_provider=mids, session_factory=session_factory,
        starting_equity_usd=1000.0, slippage_bps=0.0,
    )
    await client.place_market_with_brackets(
        symbol="ETH", side="long", quantity=0.5, leverage=1.0,
        stop_price=2900.0, tp_price=3200.0, client_order_id="e",
    )
    mids.set("ETH", 3100.0)
    positions = await client.get_positions()
    assert len(positions) == 1
    assert positions[0].symbol == "ETH"
    assert positions[0].unrealized_pnl == pytest.approx(50.0)


async def test_rehydrate_from_db_restores_state(session_factory):
    """Seed the DB with a paper Position; rehydrate; client should know
    about it for bracket / balance purposes."""
    # Seed.
    async with session_factory() as session:
        session.add(
            Position(
                id=str(uuid4()),
                signal_id=None,
                symbol="BTC",
                venue="hyperliquid",
                side="long",
                entry_time=datetime.now(UTC),
                entry_price=80000.0,
                quantity=0.01,
                leverage=1.0,
                current_stop_price=78000.0,
                current_tp_price=82000.0,
                exchange_order_id="paper-entry-seed",
                exchange_stop_order_id="paper-sl-seed",
                exchange_tp_order_id="paper-tp-seed",
                last_synced_at=datetime.now(UTC),
                paper=True,
            )
        )
        await session.commit()

    mids = _FakeMidProvider({"BTC": 81000.0})
    client = PaperClient(
        mid_provider=mids, session_factory=session_factory,
        starting_equity_usd=1000.0, slippage_bps=0.0,
    )
    await client.rehydrate_from_db()
    snap = client.snapshot_positions()
    assert len(snap) == 1
    assert snap[0].symbol == "BTC"
    assert snap[0].stop_price == pytest.approx(78000.0)
    # Balance should reflect unrealized +10.
    bal = await client.get_balance()
    assert bal.equity == pytest.approx(1010.0)

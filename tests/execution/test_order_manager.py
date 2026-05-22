"""Tests for thabrew.execution.order_manager.

Uses a real in-memory SQLite session factory + a fake ExchangeClient.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    async_sessionmaker,
    create_async_engine,
)

from thabrew.execution.order_manager import OrderManager, make_client_order_id
from thabrew.storage.models import Base, Position, Signal, Trade
from thabrew.storage.schemas import (
    ApprovedOrder,
    ExternalClose,
    OrderPlacementError,
    OrderResult,
    ProposedOrder,
)

# ────────────────────────────────────────────────────────────────────────────
# Fixtures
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


class FakeExchangeClient:
    """Implements the parts of ExchangeClient the order manager needs."""

    venue = "hyperliquid"

    def __init__(self) -> None:
        self.place_calls: list[dict[str, Any]] = []
        self.close_calls: list[str] = []
        self.next_result: OrderResult | None = None
        self.next_exc: OrderPlacementError | None = None
        self.next_close_result: OrderResult | None = None
        self.next_close_exc: Exception | None = None
        self.next_external_close = None  # ExternalClose | None

    async def place_market_with_brackets(self, **kwargs):
        self.place_calls.append(kwargs)
        if self.next_exc is not None:
            raise self.next_exc
        return self.next_result or _ok_order_result(kwargs["symbol"], kwargs["side"])

    async def close_position(self, symbol):
        self.close_calls.append(symbol)
        if self.next_close_exc is not None:
            raise self.next_close_exc
        return self.next_close_result or OrderResult(
            venue="hyperliquid", symbol=symbol, side="long",
            entry_order_id="hl-close-1", stop_order_id=None, tp_order_id=None,
            filled_quantity=0.05, avg_fill_price=51000.0, leverage=1.0,
        )

    async def get_last_close(self, symbol):
        return self.next_external_close

    # The order manager doesn't use these, but the Protocol declares them.
    async def get_balance(self):  # pragma: no cover
        raise NotImplementedError

    async def get_positions(self):  # pragma: no cover
        return []

    async def cancel_order(self, order_id, *, symbol=None):  # pragma: no cover
        return None

    async def stream_user_events(self):  # pragma: no cover
        raise NotImplementedError


def _ok_order_result(symbol: str, side: str) -> OrderResult:
    return OrderResult(
        venue="hyperliquid",
        symbol=symbol,
        side=side,  # type: ignore[arg-type]
        entry_order_id="hl-entry-1",
        stop_order_id="hl-stop-1",
        tp_order_id="hl-tp-1",
        filled_quantity=0.05,
        avg_fill_price=50000.0,
        leverage=5.0,
    )


def _proposed(signal_id: str = "sig-1") -> ProposedOrder:
    return ProposedOrder(
        signal_id=signal_id,
        venue="hyperliquid",
        symbol="BTC",
        side="long",
        suggested_stop_pct=0.02,
        suggested_tp_pct=0.04,
        source_strategy="trend",
        entry_price_ref=50000.0,
    )


def _approved(signal_id: str = "sig-1") -> ApprovedOrder:
    return ApprovedOrder(
        proposed=_proposed(signal_id),
        quantity=0.05,
        leverage=5.0,
        stop_price=49000.0,
        tp_price=52000.0,
        notional_usd=2500.0,
        risk_dollars=10.0,
    )


@pytest_asyncio.fixture
async def seed_signal(session_factory):
    """Seed a parent Signal row so the order manager can annotate it."""
    async def _seed(signal_id: str) -> Signal:
        async with session_factory() as session:
            sig = Signal(
                id=signal_id,
                created_at=datetime.now(UTC),
                source="trend",
                symbol="BTC",
                venue="hyperliquid",
                side="long",
                confidence=0.7,
                suggested_stop_pct=0.02,
                suggested_tp_pct=0.04,
                payload={},
                outcome=None,
                outcome_reason=None,
                trade_id=None,
            )
            session.add(sig)
            await session.commit()
            return sig
    return _seed


# ────────────────────────────────────────────────────────────────────────────
# Tests
# ────────────────────────────────────────────────────────────────────────────


class TestMakeClientOrderId:
    def test_deterministic(self):
        sig = str(uuid.uuid4())
        assert make_client_order_id(sig) == make_client_order_id(sig)

    def test_length_under_36(self):
        out = make_client_order_id(str(uuid.uuid4()))
        assert len(out) <= 36

    def test_starts_with_thab_prefix(self):
        out = make_client_order_id("any-id")
        assert out.startswith("thab-")


class TestPlaceHappy:
    async def test_places_and_persists_position(self, session_factory, seed_signal):
        await seed_signal("sig-1")
        client = FakeExchangeClient()
        mgr = OrderManager(client=client, session_factory=session_factory)

        pos = await mgr.place(_approved("sig-1"))

        # Position row written.
        assert isinstance(pos, Position)
        assert pos.signal_id == "sig-1"
        assert pos.symbol == "BTC"
        assert pos.side == "long"
        assert pos.quantity == 0.05
        assert pos.entry_price == 50000.0
        assert pos.exchange_order_id == "hl-entry-1"
        assert pos.exchange_stop_order_id == "hl-stop-1"
        assert pos.exchange_tp_order_id == "hl-tp-1"

        # Client was called with deterministic cloid.
        assert len(client.place_calls) == 1
        call = client.place_calls[0]
        assert call["client_order_id"] == make_client_order_id("sig-1")
        assert call["stop_price"] == 49000.0
        assert call["tp_price"] == 52000.0

        # Signal outcome was annotated.
        async with session_factory() as session:
            sig = await session.get(Signal, "sig-1")
            assert sig is not None
            assert sig.outcome == "executed"

    async def test_idempotent_on_resubmit(self, session_factory, seed_signal):
        """Re-placing the same signal returns the existing position, doesn't
        call the venue a second time."""
        await seed_signal("sig-1")
        client = FakeExchangeClient()
        mgr = OrderManager(client=client, session_factory=session_factory)

        first = await mgr.place(_approved("sig-1"))
        second = await mgr.place(_approved("sig-1"))

        assert first.id == second.id
        # Client called only once.
        assert len(client.place_calls) == 1


class TestPlaceFailure:
    async def test_stop_attachment_failed_records_and_reraises(
        self, session_factory, seed_signal
    ):
        await seed_signal("sig-1")
        client = FakeExchangeClient()
        client.next_exc = OrderPlacementError(
            "stop trigger rejected", kind="stop_attachment_failed",
            venue="hyperliquid", symbol="BTC",
        )
        mgr = OrderManager(client=client, session_factory=session_factory)

        with pytest.raises(OrderPlacementError) as exc:
            await mgr.place(_approved("sig-1"))
        assert exc.value.kind == "stop_attachment_failed"

        # No Position row.
        async with session_factory() as session:
            rows = (await session.execute(select(Position))).scalars().all()
            assert rows == []
            # Signal annotated with rejected_risk + reason text.
            sig = await session.get(Signal, "sig-1")
            assert sig.outcome == "rejected_risk"
            assert "stop_attachment_failed" in (sig.outcome_reason or "")

    async def test_insufficient_margin_records_and_reraises(
        self, session_factory, seed_signal
    ):
        await seed_signal("sig-1")
        client = FakeExchangeClient()
        client.next_exc = OrderPlacementError(
            "not enough", kind="insufficient_margin",
            venue="hyperliquid", symbol="BTC",
        )
        mgr = OrderManager(client=client, session_factory=session_factory)

        with pytest.raises(OrderPlacementError) as exc:
            await mgr.place(_approved("sig-1"))
        assert exc.value.kind == "insufficient_margin"

        async with session_factory() as session:
            rows = (await session.execute(select(Position))).scalars().all()
            assert rows == []
            sig = await session.get(Signal, "sig-1")
            # Non-stop-attach failures get outcome="expired" — we didn't get
            # to a position, and the signal has aged out of usefulness.
            assert sig.outcome == "expired"

    async def test_failure_without_signal_row_does_not_crash(
        self, session_factory
    ):
        """If the order manager is given a signal_id that has no row in the
        signals table (e.g. event-only flow not yet persisting signals), the
        failure path should still raise the OrderPlacementError cleanly."""
        client = FakeExchangeClient()
        client.next_exc = OrderPlacementError(
            "rejected", kind="entry_rejected",
            venue="hyperliquid", symbol="BTC",
        )
        mgr = OrderManager(client=client, session_factory=session_factory)

        with pytest.raises(OrderPlacementError):
            await mgr.place(_approved("sig-orphan"))


class TestForceClose:
    async def test_close_long_writes_trade_and_deletes_position(
        self, session_factory, seed_signal
    ):
        """Happy path: open position → force_close → Trade row + no Position."""
        await seed_signal("sig-1")
        client = FakeExchangeClient()
        mgr = OrderManager(client=client, session_factory=session_factory)

        pos = await mgr.place(_approved("sig-1"))
        # Exit at 51000 vs entry 50000 → +$50 on 0.05 BTC.
        client.next_close_result = OrderResult(
            venue="hyperliquid", symbol="BTC", side="long",
            entry_order_id="hl-close-1", stop_order_id=None, tp_order_id=None,
            filled_quantity=0.05, avg_fill_price=51000.0, leverage=1.0,
        )

        trade = await mgr.force_close("BTC", reason="manual_telegram")

        assert isinstance(trade, Trade)
        assert trade.symbol == "BTC"
        assert trade.side == "long"
        assert trade.entry_price == pos.entry_price
        assert trade.exit_price == 51000.0
        assert trade.realized_pnl == pytest.approx(50.0)
        assert trade.exit_reason == "manual_telegram"
        # Client got the close call.
        assert client.close_calls == ["BTC"]
        # Position row gone.
        async with session_factory() as session:
            from sqlalchemy import select
            remaining = (await session.execute(select(Position))).scalars().all()
            assert remaining == []

    async def test_close_short_pnl_is_inverted(self, session_factory):
        """Short PnL = (entry - exit) x qty, not (exit - entry)."""
        client = FakeExchangeClient()
        mgr = OrderManager(client=client, session_factory=session_factory)
        # Seed a short position directly in the DB.
        async with session_factory() as session:
            short_pos = Position(
                id="pos-short-1", signal_id=None, symbol="ETH",
                venue="hyperliquid", side="short",
                entry_time=datetime.now(UTC), entry_price=3000.0,
                quantity=0.5, leverage=3.0,
                current_stop_price=3100.0, current_tp_price=2800.0,
                exchange_order_id="hl-s-1", exchange_stop_order_id="hl-s-sl",
                exchange_tp_order_id="hl-s-tp",
                last_synced_at=datetime.now(UTC),
            )
            session.add(short_pos)
            await session.commit()

        # Exit short at 2900 (better for us) → PnL = (3000-2900) x 0.5 = +$50.
        client.next_close_result = OrderResult(
            venue="hyperliquid", symbol="ETH", side="short",
            entry_order_id="hl-close-2", stop_order_id=None, tp_order_id=None,
            filled_quantity=0.5, avg_fill_price=2900.0, leverage=1.0,
        )
        trade = await mgr.force_close("ETH", reason="manual_telegram")
        assert trade.realized_pnl == pytest.approx(50.0)
        assert trade.side == "short"

    async def test_close_without_open_position_raises(self, session_factory):
        client = FakeExchangeClient()
        mgr = OrderManager(client=client, session_factory=session_factory)
        with pytest.raises(LookupError, match="no open position"):
            await mgr.force_close("BTC", reason="manual_telegram")

    async def test_close_failure_leaves_db_untouched(
        self, session_factory, seed_signal
    ):
        """If the venue rejects the close, we MUST NOT touch the DB —
        reconciliation will catch any drift on the next tick."""
        await seed_signal("sig-1")
        client = FakeExchangeClient()
        mgr = OrderManager(client=client, session_factory=session_factory)

        pos = await mgr.place(_approved("sig-1"))
        client.next_close_exc = OrderPlacementError(
            "rate limited", kind="rate_limited",
            venue="hyperliquid", symbol="BTC",
        )

        with pytest.raises(OrderPlacementError):
            await mgr.force_close("BTC", reason="manual_telegram")

        # Position still there, no Trade written.
        async with session_factory() as session:
            from sqlalchemy import select
            positions = (await session.execute(select(Position))).scalars().all()
            trades = (await session.execute(select(Trade))).scalars().all()
            assert len(positions) == 1
            assert positions[0].id == pos.id
            assert trades == []

    async def test_on_trade_closed_callback_fires_after_commit(
        self, session_factory, seed_signal
    ):
        """Phase A: every closed trade must invoke on_trade_closed with
        the persisted Trade row. Callback errors are swallowed (logged
        only) — the close path must NOT raise back into the caller.
        """
        await seed_signal("sig-1")
        client = FakeExchangeClient()

        captured: list = []
        async def cb(trade: Trade) -> None:
            # The Trade row must already be committed (have an id).
            assert trade.id
            captured.append(trade)

        mgr = OrderManager(
            client=client, session_factory=session_factory,
            on_trade_closed=cb,
        )
        await mgr.place(_approved("sig-1"))
        client.next_close_result = OrderResult(
            venue="hyperliquid", symbol="BTC", side="long",
            entry_order_id="hl-close-9", stop_order_id=None, tp_order_id=None,
            filled_quantity=0.05, avg_fill_price=51000.0, leverage=1.0,
        )
        trade = await mgr.force_close("BTC", reason="stop_hit")
        assert len(captured) == 1
        assert captured[0].id == trade.id
        assert captured[0].realized_pnl == pytest.approx(50.0)

    async def test_on_trade_closed_callback_errors_do_not_break_close(
        self, session_factory, seed_signal
    ):
        """Callback that raises must NOT propagate — the Trade row is
        already committed by then; the close must complete cleanly."""
        await seed_signal("sig-1")
        client = FakeExchangeClient()

        async def cb_that_raises(trade: Trade) -> None:
            raise RuntimeError("downstream calibration crashed")

        mgr = OrderManager(
            client=client, session_factory=session_factory,
            on_trade_closed=cb_that_raises,
        )
        await mgr.place(_approved("sig-1"))
        client.next_close_result = OrderResult(
            venue="hyperliquid", symbol="BTC", side="long",
            entry_order_id="hl-close-10", stop_order_id=None, tp_order_id=None,
            filled_quantity=0.05, avg_fill_price=51000.0, leverage=1.0,
        )
        # Should NOT raise.
        trade = await mgr.force_close("BTC", reason="stop_hit")
        assert trade.realized_pnl == pytest.approx(50.0)
        # Position still removed despite the callback exception.
        async with session_factory() as session:
            from sqlalchemy import select
            positions = (await session.execute(select(Position))).scalars().all()
            assert positions == []


class TestRecordExternalClose:
    """A position closed venue-side (stop/TP) is journaled from fill history —
    no order is sent, the real exit P&L is recorded, calibration fires."""

    async def test_journals_external_close(self, session_factory, seed_signal):
        await seed_signal("sig-1")
        client = FakeExchangeClient()
        captured: list[Trade] = []

        async def cb(trade: Trade) -> None:
            captured.append(trade)

        mgr = OrderManager(
            client=client, session_factory=session_factory, on_trade_closed=cb,
        )
        pos = await mgr.place(_approved("sig-1"))  # entry 50000, qty 0.05, long
        # The venue reports the position closed at 49000 (a stop-loss).
        client.next_external_close = ExternalClose(
            symbol="BTC", exit_price=49000.0, quantity=0.05,
            realized_pnl=-50.0, fees=0.1,
        )

        trade = await mgr.record_external_close(pos.id)

        assert trade is not None
        # Realized = (exit - entry) * qty for a long = (49000-50000)*0.05.
        assert trade.realized_pnl == pytest.approx(-50.0)
        assert trade.exit_reason == "reconciler_external_close"
        # No close order was sent to the venue.
        assert client.close_calls == []
        # Position deleted, Trade row written, calibration callback fired.
        async with session_factory() as session:
            positions = (await session.execute(select(Position))).scalars().all()
            trades = (await session.execute(select(Trade))).scalars().all()
        assert positions == []
        assert len(trades) == 1
        assert len(captured) == 1 and captured[0].id == trade.id

    async def test_returns_none_when_no_fill(self, session_factory, seed_signal):
        await seed_signal("sig-1")
        client = FakeExchangeClient()
        mgr = OrderManager(client=client, session_factory=session_factory)
        pos = await mgr.place(_approved("sig-1"))
        client.next_external_close = None  # venue can't supply the close

        result = await mgr.record_external_close(pos.id)
        assert result is None
        # Position left intact (caller falls back to a plain delete).
        async with session_factory() as session:
            positions = (await session.execute(select(Position))).scalars().all()
        assert len(positions) == 1

    async def test_returns_none_when_position_missing(self, session_factory):
        client = FakeExchangeClient()
        mgr = OrderManager(client=client, session_factory=session_factory)
        assert await mgr.record_external_close("nonexistent-id") is None

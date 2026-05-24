"""Tests for thabrew.runtime.polymarket_reconciler (Phase 7.5 step 6).

Real in-memory SQLite so the move-position-to-trade persistence is exercised
end to end; the Polymarket client is a fake.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from thabrew.runtime.polymarket_reconciler import PolymarketReconciler
from thabrew.storage.models import (
    Base,
    PolymarketPosition,
    PolymarketTrade,
    SystemEvent,
)
from thabrew.storage.schemas import OrderPlacementError, PolymarketOrderResult

_T0 = datetime(2026, 5, 22, 12, 0, tzinfo=UTC)


@pytest_asyncio.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


class FakeClient:
    venue = "polymarket"

    def __init__(self, *, price: float = 0.55) -> None:
        self.price = price
        self.sells: list[dict] = []
        self.redeemed: list[str] = []
        self.sell_result: PolymarketOrderResult | None = None
        self.raise_sell: Exception | None = None

    async def get_market_price(self, market_slug, outcome) -> float:
        return self.price

    async def place_polymarket_sell(self, **kw) -> PolymarketOrderResult:
        self.sells.append(kw)
        if self.raise_sell is not None:
            raise self.raise_sell
        if self.sell_result is not None:
            return self.sell_result
        return PolymarketOrderResult(
            market_slug=kw["market_slug"], outcome=kw["outcome"],
            order_id="0xsell", status="filled",
            filled_shares=kw["shares"], avg_fill_price=kw["min_price"],
        )

    async def place_polymarket_limit(self, **kw):  # pragma: no cover
        raise AssertionError("reconciler must not buy")

    async def redeem_resolved(self, condition_id) -> dict:
        self.redeemed.append(condition_id)
        return {"redeemed": condition_id}


async def _seed(sf, **over) -> str:
    pid = over.pop("id", str(uuid.uuid4()))
    base = dict(
        id=pid,
        signal_id="sig-1",
        market_slug="fed-cuts-june-2026",
        market_question="Fed cut in June?",
        outcome="yes",
        condition_id="0xcond",
        token_id="tok-yes",
        entry_time=_T0,
        entry_price=0.40,
        quantity=125,
        usdc_in=50.0,
        target_exit_price=0.70,
        current_mark_price=0.40,
        status="open",
        paper=True,
    )
    base.update(over)
    async with sf() as s:
        s.add(PolymarketPosition(**base))
        await s.commit()
    return pid


async def _positions(sf) -> list[PolymarketPosition]:
    async with sf() as s:
        return list(
            (await s.execute(select(PolymarketPosition))).scalars().all()
        )


async def _trades(sf) -> list[PolymarketTrade]:
    async with sf() as s:
        return list((await s.execute(select(PolymarketTrade))).scalars().all())


def _reconciler(sf, client, **kw) -> PolymarketReconciler:
    return PolymarketReconciler(
        client=client, session_factory=sf, time_provider=lambda: _T0, **kw,
    )


# ── mark-to-market ────────────────────────────────────────────────────────────


class TestReconcileMarks:
    async def test_updates_open_position_marks(self, session_factory):
        await _seed(session_factory)
        ex = _reconciler(session_factory, FakeClient(price=0.62), paper=True)
        summary = await ex.reconcile_marks()
        assert summary.open_positions == 1
        assert summary.marks_updated == 1
        assert summary.mark_failures == 0
        rows = await _positions(session_factory)
        assert rows[0].current_mark_price == pytest.approx(0.62)
        assert rows[0].last_synced_at == _T0

    async def test_zero_price_is_failsafe(self, session_factory):
        await _seed(session_factory)
        ex = _reconciler(session_factory, FakeClient(price=0.0), paper=True)
        summary = await ex.reconcile_marks()
        assert summary.marks_updated == 0
        assert summary.mark_failures == 1
        rows = await _positions(session_factory)
        # Prior mark (0.40) is left untouched.
        assert rows[0].current_mark_price == pytest.approx(0.40)

    async def test_no_open_positions(self, session_factory):
        ex = _reconciler(session_factory, FakeClient(), paper=True)
        summary = await ex.reconcile_marks()
        assert summary == summary.__class__(0, 0, 0)


# ── behavioural exit (sell / flip) ────────────────────────────────────────────


class TestSellPosition:
    async def test_paper_sell_closes_to_trade(self, session_factory):
        pid = await _seed(session_factory)
        client = FakeClient()
        ex = _reconciler(session_factory, client, paper=True)
        out = await ex.sell_position(pid, min_price=0.70)
        assert out is not None
        # 125 shares * 0.70 = $87.50 out, $50 in -> +$37.50.
        assert out.usdc_out == pytest.approx(87.5)
        assert out.realized_pnl == pytest.approx(37.5)
        assert out.exit_reason == "sold"
        assert client.sells == []  # paper: no client call
        assert await _positions(session_factory) == []  # row moved
        trades = await _trades(session_factory)
        assert len(trades) == 1 and trades[0].exit_reason == "sold"

    async def test_live_sell_calls_client(self, session_factory):
        pid = await _seed(session_factory, paper=False)
        client = FakeClient()
        ex = _reconciler(session_factory, client, paper=False)
        out = await ex.sell_position(pid, min_price=0.65)
        assert out is not None and out.exit_reason == "sold"
        assert client.sells and client.sells[0]["shares"] == 125
        assert await _positions(session_factory) == []

    async def test_resting_sell_leaves_position_open(self, session_factory):
        pid = await _seed(session_factory, paper=False)
        client = FakeClient()
        client.sell_result = PolymarketOrderResult(
            market_slug="fed-cuts-june-2026", outcome="yes",
            order_id="0xrest", status="resting", filled_shares=0,
            avg_fill_price=0.0,
        )
        ex = _reconciler(session_factory, client, paper=False)
        assert await ex.sell_position(pid, min_price=0.65) is None
        assert len(await _positions(session_factory)) == 1
        assert await _trades(session_factory) == []

    async def test_sell_failure_leaves_position_open(self, session_factory):
        pid = await _seed(session_factory, paper=False)
        client = FakeClient()
        client.raise_sell = OrderPlacementError("nope", kind="transient")
        ex = _reconciler(session_factory, client, paper=False)
        assert await ex.sell_position(pid, min_price=0.65) is None
        assert len(await _positions(session_factory)) == 1

    async def test_missing_position_returns_none(self, session_factory):
        ex = _reconciler(session_factory, FakeClient(), paper=True)
        assert await ex.sell_position("nope", min_price=0.5) is None


# ── settlement + redemption ───────────────────────────────────────────────────


class TestSettlement:
    async def test_settle_win_pays_par(self, session_factory):
        pid = await _seed(session_factory)
        ex = _reconciler(session_factory, FakeClient(), paper=True)
        out = await ex.settle_resolved(pid, won=True)
        assert out is not None
        # 125 * $1 = $125 out, $50 in -> +$75.
        assert out.exit_price == 1.0
        assert out.usdc_out == pytest.approx(125.0)
        assert out.realized_pnl == pytest.approx(75.0)
        assert out.exit_reason == "resolved_win"
        assert await _positions(session_factory) == []

    async def test_settle_loss_is_full_stake(self, session_factory):
        pid = await _seed(session_factory)
        ex = _reconciler(session_factory, FakeClient(), paper=True)
        out = await ex.settle_resolved(pid, won=False)
        assert out.exit_price == 0.0
        assert out.usdc_out == pytest.approx(0.0)
        assert out.realized_pnl == pytest.approx(-50.0)
        assert out.realized_pnl_pct == pytest.approx(-1.0)
        assert out.exit_reason == "resolved_loss"

    async def test_settle_idempotent(self, session_factory):
        pid = await _seed(session_factory)
        ex = _reconciler(session_factory, FakeClient(), paper=True)
        assert await ex.settle_resolved(pid, won=True) is not None
        assert await ex.settle_resolved(pid, won=True) is None  # already gone

    async def test_redeem_and_settle_paper_skips_chain(self, session_factory):
        pid = await _seed(session_factory)
        client = FakeClient()
        ex = _reconciler(session_factory, client, paper=True)
        out = await ex.redeem_and_settle(pid, won=True)
        assert out is not None and out.realized_pnl == pytest.approx(75.0)
        assert client.redeemed == []  # paper: no on-chain redemption

    async def test_redeem_and_settle_live_win_redeems_then_books(
        self, session_factory,
    ):
        pid = await _seed(session_factory, paper=False)
        client = FakeClient()
        ex = _reconciler(session_factory, client, paper=False)
        out = await ex.redeem_and_settle(pid, won=True)
        assert out is not None
        assert client.redeemed == ["0xcond"]
        assert await _positions(session_factory) == []

    async def test_redeem_live_loss_no_chain_call(self, session_factory):
        pid = await _seed(session_factory, paper=False)
        client = FakeClient()
        ex = _reconciler(session_factory, client, paper=False)
        out = await ex.redeem_and_settle(pid, won=False)
        assert out is not None and out.realized_pnl == pytest.approx(-50.0)
        assert client.redeemed == []  # losers need no redemption


# ── alerts ────────────────────────────────────────────────────────────────────


async def _calibration_events(sf) -> list[dict]:
    async with sf() as s:
        rows = (await s.execute(
            select(SystemEvent).where(SystemEvent.kind == "calibration")
        )).scalars().all()
    return [r.payload for r in rows]


class TestCalibrationRecording:
    async def test_settle_writes_calibration_with_venue_and_category(
        self, session_factory,
    ):
        # fed-cuts market + confidence 0.82 → tier_15, category macro.
        pid = await _seed(session_factory, confidence=0.82)
        ex = _reconciler(session_factory, FakeClient(), paper=True)
        await ex.settle_resolved(pid, won=True)
        events = await _calibration_events(session_factory)
        assert len(events) == 1
        p = events[0]
        assert p["venue"] == "polymarket"
        assert p["category"] == "macro"      # "fed-cuts-june-2026"
        assert p["tier"] == "tier_15"        # 0.82
        assert p["won"] is True
        assert p["confidence"] == pytest.approx(0.82)
        assert p["paper"] is True

    async def test_loss_records_won_false(self, session_factory):
        pid = await _seed(session_factory, confidence=0.65)
        ex = _reconciler(session_factory, FakeClient(), paper=True)
        await ex.settle_resolved(pid, won=False)
        p = (await _calibration_events(session_factory))[0]
        assert p["won"] is False
        assert p["tier"] == "tier_5"         # 0.65

    async def test_no_confidence_skips_calibration(self, session_factory):
        # A position with no recorded confidence is not graded.
        pid = await _seed(session_factory, confidence=None)
        ex = _reconciler(session_factory, FakeClient(), paper=True)
        await ex.settle_resolved(pid, won=True)
        assert await _calibration_events(session_factory) == []

    async def test_sell_also_records_calibration(self, session_factory):
        pid = await _seed(session_factory, confidence=0.82)
        ex = _reconciler(session_factory, FakeClient(), paper=True)
        await ex.sell_position(pid, min_price=0.70)
        events = await _calibration_events(session_factory)
        assert len(events) == 1 and events[0]["won"] is True  # sold at profit


class TestAlerts:
    async def test_close_fires_alert(self, session_factory):
        pid = await _seed(session_factory)
        events = []

        async def alert(ev, payload):
            events.append((ev, payload))
        ex = _reconciler(session_factory, FakeClient(), paper=True, alert=alert)
        await ex.settle_resolved(pid, won=True)
        assert any(ev == "polymarket_settled" for ev, _ in events)


# ── resolution detection (audit CR3) ─────────────────────────────────────────
def _market(*, closed=True, prices=(1.0, 0.0)):
    from types import SimpleNamespace
    return SimpleNamespace(closed=closed, outcome_prices=list(prices))


def _resolver(market):
    async def fn(slug):
        return market
    return fn


class TestResolvedWinner:
    def test_yes_won(self):
        from thabrew.runtime.polymarket_reconciler import _resolved_winner
        assert _resolved_winner(_market(prices=(1.0, 0.0)), "yes") is True
        assert _resolved_winner(_market(prices=(1.0, 0.0)), "no") is False

    def test_no_won(self):
        from thabrew.runtime.polymarket_reconciler import _resolved_winner
        assert _resolved_winner(_market(prices=(0.0, 1.0)), "no") is True
        assert _resolved_winner(_market(prices=(0.0, 1.0)), "yes") is False

    def test_not_closed_is_none(self):
        from thabrew.runtime.polymarket_reconciler import _resolved_winner
        assert _resolved_winner(_market(closed=False), "yes") is None

    def test_ambiguous_split_is_none(self):
        from thabrew.runtime.polymarket_reconciler import _resolved_winner
        # closed but not a clean 1/0 split (e.g. mid-resolution / void)
        assert _resolved_winner(_market(prices=(0.5, 0.5)), "yes") is None

    def test_missing_market_is_none(self):
        from thabrew.runtime.polymarket_reconciler import _resolved_winner
        assert _resolved_winner(None, "yes") is None


class TestSettleResolvedPositions:
    async def test_paper_winner_settles_and_closes(self, session_factory):
        await _seed(session_factory, outcome="yes", paper=True)
        ex = _reconciler(session_factory, FakeClient(), paper=True)
        n = await ex.settle_resolved_positions(_resolver(_market(prices=(1.0, 0.0))))
        assert n == 1
        assert await _positions(session_factory) == []      # row moved out
        trades = await _trades(session_factory)
        assert len(trades) == 1 and trades[0].exit_price == 1.0

    async def test_unresolved_left_open(self, session_factory):
        await _seed(session_factory, paper=True)
        ex = _reconciler(session_factory, FakeClient(), paper=True)
        n = await ex.settle_resolved_positions(_resolver(_market(closed=False)))
        assert n == 0
        assert len(await _positions(session_factory)) == 1   # untouched

    async def test_live_winner_redeems_on_chain(self, session_factory):
        await _seed(session_factory, outcome="yes", paper=False)
        client = FakeClient()
        ex = _reconciler(session_factory, client, paper=False)
        n = await ex.settle_resolved_positions(_resolver(_market(prices=(1.0, 0.0))))
        assert n == 1
        assert client.redeemed == ["0xcond"]                 # claimed on-chain

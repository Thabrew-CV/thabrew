"""Tests for thabrew.execution.reconciliation.

In-memory SQLite + fake ExchangeClient. The loop's tick scheduling is
exercised separately from the per-pass logic so the slow path is unit-
testable without sleeping.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    async_sessionmaker,
    create_async_engine,
)

from thabrew.execution.reconciliation import (
    ReconciliationLoop,
)
from thabrew.storage.models import Base, Position
from thabrew.storage.schemas import ExchangePosition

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
    def __init__(self, venue: str = "hyperliquid") -> None:
        self.venue = venue
        self.positions: list[ExchangePosition] = []
        self.calls = 0

    async def get_positions(self) -> list[ExchangePosition]:
        self.calls += 1
        return list(self.positions)

    # Protocol stubs (unused in these tests).
    async def get_balance(self):  # pragma: no cover
        raise NotImplementedError

    async def place_market_with_brackets(self, **kwargs):  # pragma: no cover
        raise NotImplementedError

    async def cancel_order(self, order_id, *, symbol=None):  # pragma: no cover
        raise NotImplementedError

    async def close_position(self, symbol):  # pragma: no cover
        raise NotImplementedError

    async def stream_user_events(self):  # pragma: no cover
        raise NotImplementedError


def _ex_pos(
    symbol: str = "BTC",
    side: str = "long",
    qty: float = 0.05,
    entry: float = 50000.0,
    venue: str = "hyperliquid",
) -> ExchangePosition:
    return ExchangePosition(
        venue=venue,  # type: ignore[arg-type]
        symbol=symbol,
        side=side,  # type: ignore[arg-type]
        quantity=qty,
        entry_price=entry,
        unrealized_pnl=0.0,
        leverage=5.0,
    )


async def _seed_db_position(
    session_factory,
    *,
    symbol: str = "BTC",
    side: str = "long",
    qty: float = 0.05,
    entry: float = 50000.0,
    venue: str = "hyperliquid",
    pos_id: str = "pos-1",
    last_synced_at: datetime | None = None,
) -> Position:
    async with session_factory() as session:
        p = Position(
            id=pos_id, signal_id=None, symbol=symbol, venue=venue, side=side,
            entry_time=datetime.now(UTC), entry_price=entry, quantity=qty,
            leverage=5.0, current_stop_price=entry * 0.98,
            current_tp_price=entry * 1.04,
            exchange_order_id="hl-1", exchange_stop_order_id="hl-1-sl",
            exchange_tp_order_id="hl-1-tp",
            last_synced_at=last_synced_at or datetime.now(UTC),
        )
        session.add(p)
        await session.commit()
        return p


# ────────────────────────────────────────────────────────────────────────────
# reconcile_once — happy path
# ────────────────────────────────────────────────────────────────────────────


class TestHappyPath:
    async def test_clean_match_updates_last_synced(self, session_factory):
        old_sync = datetime(2026, 1, 1, tzinfo=UTC)
        await _seed_db_position(session_factory, last_synced_at=old_sync)
        client = FakeExchangeClient()
        client.positions = [_ex_pos()]

        fixed_now = datetime(2026, 5, 14, 12, 0, tzinfo=UTC)
        loop = ReconciliationLoop(
            clients={"hyperliquid": client},
            session_factory=session_factory,
            time_provider=lambda: fixed_now,
        )
        report = await loop.reconcile_once()

        assert report.n_matched == 1
        assert report.discrepancies == []
        # Position's last_synced_at bumped.
        async with session_factory() as session:
            p = await session.get(Position, "pos-1")
            assert p.last_synced_at == fixed_now

    async def test_empty_state_clean(self, session_factory):
        client = FakeExchangeClient()
        loop = ReconciliationLoop(
            clients={"hyperliquid": client},
            session_factory=session_factory,
        )
        report = await loop.reconcile_once()
        assert report.n_db_positions == 0
        assert report.n_exchange_positions == 0
        assert report.n_matched == 0
        assert report.discrepancies == []


# ────────────────────────────────────────────────────────────────────────────
# Discrepancies
# ────────────────────────────────────────────────────────────────────────────


class TestDiscrepancies:
    async def test_missing_on_exchange(self, session_factory):
        """DB has a position; exchange reports flat (closed externally)."""
        await _seed_db_position(session_factory, symbol="BTC")
        client = FakeExchangeClient()
        client.positions = []  # exchange flat

        loop = ReconciliationLoop(
            clients={"hyperliquid": client},
            session_factory=session_factory,
        )
        report = await loop.reconcile_once()

        assert len(report.discrepancies) == 1
        d = report.discrepancies[0]
        assert d.kind == "missing_on_exchange"
        assert d.symbol == "BTC"
        assert "closed externally" in d.detail

    async def test_missing_in_db(self, session_factory):
        """Exchange has a position; DB doesn't (manual trade)."""
        client = FakeExchangeClient()
        client.positions = [_ex_pos(symbol="ETH")]

        loop = ReconciliationLoop(
            clients={"hyperliquid": client},
            session_factory=session_factory,
        )
        report = await loop.reconcile_once()

        assert len(report.discrepancies) == 1
        d = report.discrepancies[0]
        assert d.kind == "missing_in_db"
        assert d.symbol == "ETH"

    async def test_drift_quantity(self, session_factory):
        await _seed_db_position(session_factory, qty=0.05)
        client = FakeExchangeClient()
        # 10% larger quantity on exchange → drift.
        client.positions = [_ex_pos(qty=0.055)]

        loop = ReconciliationLoop(
            clients={"hyperliquid": client},
            session_factory=session_factory,
        )
        report = await loop.reconcile_once()

        assert any(d.kind == "drift_quantity" for d in report.discrepancies)

    async def test_drift_price(self, session_factory):
        await _seed_db_position(session_factory, entry=50000.0)
        client = FakeExchangeClient()
        client.positions = [_ex_pos(entry=51000.0)]  # 2% drift

        loop = ReconciliationLoop(
            clients={"hyperliquid": client},
            session_factory=session_factory,
        )
        report = await loop.reconcile_once()

        assert any(d.kind == "drift_price" for d in report.discrepancies)

    async def test_drift_side(self, session_factory):
        await _seed_db_position(session_factory, side="long")
        client = FakeExchangeClient()
        client.positions = [_ex_pos(side="short")]

        loop = ReconciliationLoop(
            clients={"hyperliquid": client},
            session_factory=session_factory,
        )
        report = await loop.reconcile_once()

        assert any(d.kind == "drift_side" for d in report.discrepancies)

    async def test_small_drift_below_threshold_does_not_flag(self, session_factory):
        await _seed_db_position(session_factory, qty=0.05, entry=50000.0)
        client = FakeExchangeClient()
        # Quantity drift 0.5% < 1% threshold; price drift 0.5% < 1% threshold.
        client.positions = [_ex_pos(qty=0.05025, entry=50250.0)]

        loop = ReconciliationLoop(
            clients={"hyperliquid": client},
            session_factory=session_factory,
        )
        report = await loop.reconcile_once()
        assert report.discrepancies == []
        assert report.n_matched == 1


# ────────────────────────────────────────────────────────────────────────────
# Multi-venue + loop scheduler
# ────────────────────────────────────────────────────────────────────────────


class TestMultiVenue:
    async def test_independent_per_venue_books(self, session_factory):
        await _seed_db_position(session_factory, symbol="BTC", venue="hyperliquid", pos_id="hl-1")
        await _seed_db_position(session_factory, symbol="ETHUSDT", venue="bybit", pos_id="by-1")

        hl_client = FakeExchangeClient(venue="hyperliquid")
        hl_client.positions = [_ex_pos(symbol="BTC", venue="hyperliquid")]
        by_client = FakeExchangeClient(venue="bybit")
        # Bybit exchange shows no positions → discrepancy on Bybit side only.
        by_client.positions = []

        loop = ReconciliationLoop(
            clients={"hyperliquid": hl_client, "bybit": by_client},
            session_factory=session_factory,
        )
        report = await loop.reconcile_once()

        assert report.n_matched == 1
        assert len(report.discrepancies) == 1
        assert report.discrepancies[0].venue == "bybit"


class TestLoopScheduler:
    async def test_run_loops_and_can_be_stopped(self, session_factory):
        client = FakeExchangeClient()
        loop = ReconciliationLoop(
            clients={"hyperliquid": client},
            session_factory=session_factory,
            interval_s=0.05,
        )
        # Start the loop, let it tick a few times, then ask it to stop.
        task = asyncio.create_task(loop.run())
        await asyncio.sleep(0.15)  # ~3 ticks
        loop.request_stop()
        await asyncio.wait_for(task, timeout=1.0)
        assert client.calls >= 2  # at least two reconcile passes ran

    async def test_run_continues_on_per_tick_error(self, session_factory):
        """A single bad tick should not kill the loop."""
        client = FakeExchangeClient()

        # Inject an exception on the first call, recover on the second.
        original_get = client.get_positions
        call_count = {"n": 0}

        async def flaky_get_positions():
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise RuntimeError("transient")
            return await original_get()

        client.get_positions = flaky_get_positions  # type: ignore[assignment]

        loop = ReconciliationLoop(
            clients={"hyperliquid": client},
            session_factory=session_factory,
            interval_s=0.05,
        )
        task = asyncio.create_task(loop.run())
        await asyncio.sleep(0.20)
        loop.request_stop()
        await asyncio.wait_for(task, timeout=1.0)
        assert call_count["n"] >= 2  # recovered after the failure


# ────────────────────────────────────────────────────────────────────────────
# Phase 7.6d: system_events persistence
# ────────────────────────────────────────────────────────────────────────────


class TestSystemEventPersistence:
    """Each reconciliation tick appends a row to `system_events` so the
    dashboard's bot-status panel can render the latest tick.

    Severity:
      - info when discrepancies == 0
      - warning when ≥1 discrepancy
    """

    async def test_clean_tick_writes_info_row(self, session_factory):
        from sqlalchemy import select

        from thabrew.storage.models import SystemEvent

        client = FakeExchangeClient()
        # DB + exchange both empty → clean tick, no discrepancies.
        loop = ReconciliationLoop(
            clients={"hyperliquid": client},
            session_factory=session_factory,
            interval_s=0.05,
        )
        task = asyncio.create_task(loop.run())
        await asyncio.sleep(0.07)
        loop.request_stop()
        await asyncio.wait_for(task, timeout=1.0)

        async with session_factory() as s:
            rows = (await s.execute(
                select(SystemEvent).where(SystemEvent.kind == "reconciliation")
            )).scalars().all()
        assert len(rows) >= 1
        latest = max(rows, key=lambda r: r.ts)
        assert latest.kind == "reconciliation"
        assert latest.severity == "info"
        assert latest.payload["discrepancies"] == []
        assert latest.source == "reconciliation_loop"

    async def test_discrepancy_tick_writes_warning_row(self, session_factory):
        from sqlalchemy import select

        from thabrew.storage.models import SystemEvent

        client = FakeExchangeClient()
        # Exchange has a position that's not in the DB.
        client.positions = [_ex_pos(symbol="AVAX")]

        loop = ReconciliationLoop(
            clients={"hyperliquid": client},
            session_factory=session_factory,
            interval_s=0.05,
        )
        await loop.reconcile_once()
        # reconcile_once doesn't persist (run() does), so use the
        # underlying _persist_tick path via run():
        task = asyncio.create_task(loop.run())
        await asyncio.sleep(0.07)
        loop.request_stop()
        await asyncio.wait_for(task, timeout=1.0)

        async with session_factory() as s:
            rows = (await s.execute(
                select(SystemEvent).where(SystemEvent.kind == "reconciliation")
            )).scalars().all()
        # At least one tick should have flagged the missing_in_db drift.
        warning_rows = [r for r in rows if r.severity == "warning"]
        assert warning_rows
        d = warning_rows[0].payload["discrepancies"]
        assert d
        assert d[0]["kind"] == "missing_in_db"
        assert d[0]["symbol"] == "AVAX"


# ────────────────────────────────────────────────────────────────────────────
# Phase 7.6e: self-healing — debounced auto-close of stale local rows
# (the "6-of-5 positions" fix). Closing is DB-only; the exchange is never
# touched.
# ────────────────────────────────────────────────────────────────────────────


async def _count_positions(session_factory) -> int:
    from sqlalchemy import select as _select

    async with session_factory() as s:
        rows = (await s.execute(_select(Position))).scalars().all()
        return len(rows)


async def _position_ids(session_factory) -> set[str]:
    from sqlalchemy import select as _select

    async with session_factory() as s:
        rows = (await s.execute(_select(Position))).scalars().all()
        return {r.id for r in rows}


class TestSelfHealing:
    async def test_phantom_not_closed_when_auto_close_off(self, session_factory):
        """Default behaviour (auto_close_stale=False) only reports — the
        stale row survives no matter how many passes run."""
        await _seed_db_position(session_factory, symbol="SOL", pos_id="sol-1")
        client = FakeExchangeClient()
        client.positions = []  # exchange flat — SOL is a phantom

        loop = ReconciliationLoop(
            clients={"hyperliquid": client},
            session_factory=session_factory,
        )
        await loop.reconcile_once()
        await loop.reconcile_once()
        await loop.reconcile_once()
        assert await _count_positions(session_factory) == 1  # untouched

    async def test_phantom_closed_after_debounce(self, session_factory):
        """A phantom is retired only after `close_after_misses` consecutive
        stale passes — never on the first sighting."""
        await _seed_db_position(session_factory, symbol="SOL", pos_id="sol-1")
        client = FakeExchangeClient()
        client.positions = []  # exchange flat — SOL is a phantom

        loop = ReconciliationLoop(
            clients={"hyperliquid": client},
            session_factory=session_factory,
            auto_close_stale=True,
            close_after_misses=2,
        )
        # Pass 1: reported, NOT closed (debounce not satisfied).
        r1 = await loop.reconcile_once()
        assert r1.closed == []
        assert await _count_positions(session_factory) == 1
        # Pass 2: streak hits threshold → row deleted.
        r2 = await loop.reconcile_once()
        assert len(r2.closed) == 1
        assert r2.closed[0].kind == "closed_stale"
        assert r2.closed[0].symbol == "SOL"
        assert await _count_positions(session_factory) == 0

    async def test_transient_miss_does_not_close(self, session_factory):
        """A one-pass blip (exchange momentarily empty, then recovers) must
        NOT delete a real position — the streak resets when the row matches
        again."""
        await _seed_db_position(session_factory, symbol="SOL", pos_id="sol-1")
        client = FakeExchangeClient()

        loop = ReconciliationLoop(
            clients={"hyperliquid": client},
            session_factory=session_factory,
            auto_close_stale=True,
            close_after_misses=2,
        )
        # Pass 1: exchange transiently empty → counts as stale once.
        client.positions = []
        await loop.reconcile_once()
        # Pass 2: exchange recovers → match, streak resets.
        client.positions = [_ex_pos(symbol="SOL")]
        r2 = await loop.reconcile_once()
        assert r2.closed == []
        # Pass 3: empty again → streak back at 1, still below threshold.
        client.positions = []
        r3 = await loop.reconcile_once()
        assert r3.closed == []
        assert await _count_positions(session_factory) == 1

    async def test_fragmentation_keeps_best_match(self, session_factory):
        """Exchange holds one net short; DB has three rows for the symbol
        (a wrong-side long + two shorts). The reconciler keeps the single
        short closest to exchange quantity and retires the other two."""
        await _seed_db_position(
            session_factory, symbol="BTC", side="long",
            qty=0.00051, entry=77508.0, pos_id="btc-long",
        )
        await _seed_db_position(
            session_factory, symbol="BTC", side="short",
            qty=0.00017, entry=77637.0, pos_id="btc-short-near",
        )
        await _seed_db_position(
            session_factory, symbol="BTC", side="short",
            qty=0.00068, entry=77497.0, pos_id="btc-short-far",
        )
        client = FakeExchangeClient()
        # Exchange truth: one net short, qty 0.00034.
        client.positions = [_ex_pos(symbol="BTC", side="short", qty=0.00034)]

        loop = ReconciliationLoop(
            clients={"hyperliquid": client},
            session_factory=session_factory,
            auto_close_stale=True,
            close_after_misses=2,
        )
        await loop.reconcile_once()   # pass 1 — report only
        await loop.reconcile_once()   # pass 2 — retire duplicates
        remaining = await _position_ids(session_factory)
        # Keeper is the short whose qty is nearest 0.00034 → btc-short-near
        # (|0.00017-0.00034|=0.00017 < |0.00068-0.00034|=0.00034).
        assert remaining == {"btc-short-near"}

    async def test_alert_fires_on_close(self, session_factory):
        """A close pushes a one-line operator alert."""
        await _seed_db_position(session_factory, symbol="SOL", pos_id="sol-1")
        client = FakeExchangeClient()
        client.positions = []
        sent: list[str] = []

        async def _alert(msg: str) -> None:
            sent.append(msg)

        loop = ReconciliationLoop(
            clients={"hyperliquid": client},
            session_factory=session_factory,
            auto_close_stale=True,
            close_after_misses=2,
            alert=_alert,
        )
        await loop.reconcile_once()
        await loop.reconcile_once()
        assert len(sent) == 1
        assert "SOL" in sent[0]

    async def test_close_writes_audit_event(self, session_factory):
        from sqlalchemy import select as _select

        from thabrew.storage.models import SystemEvent

        await _seed_db_position(session_factory, symbol="SOL", pos_id="sol-1")
        client = FakeExchangeClient()
        client.positions = []

        loop = ReconciliationLoop(
            clients={"hyperliquid": client},
            session_factory=session_factory,
            auto_close_stale=True,
            close_after_misses=2,
        )
        await loop.reconcile_once()
        await loop.reconcile_once()

        async with session_factory() as s:
            rows = (await s.execute(
                _select(SystemEvent).where(
                    SystemEvent.kind == "reconciliation_close"
                )
            )).scalars().all()
        assert len(rows) == 1
        assert rows[0].payload["symbol"] == "SOL"
        assert rows[0].payload["reason"] == "phantom"

    async def test_invalid_debounce_rejected(self, session_factory):
        client = FakeExchangeClient()
        with pytest.raises(ValueError, match="close_after_misses"):
            ReconciliationLoop(
                clients={"hyperliquid": client},
                session_factory=session_factory,
                close_after_misses=0,
            )


# ────────────────────────────────────────────────────────────────────────────
# Calibration-integrity: phantoms are JOURNALED (real exit P&L), not silently
# deleted. Duplicates are still plain-deleted (never independent positions).
# ────────────────────────────────────────────────────────────────────────────


class _FakeTrade:
    def __init__(self, pnl: float) -> None:
        self.realized_pnl = pnl


class _FakeOrderManager:
    """Mimics OrderManager.record_external_close: records the call, deletes the
    Position row (as the real one does), and returns a Trade-like object."""

    def __init__(self, session_factory, *, pnl=-1.22, returns_trade=True) -> None:
        self._sf = session_factory
        self._pnl = pnl
        self._returns = returns_trade
        self.calls: list[tuple[str, str]] = []

    async def record_external_close(self, position_id, *, reason="x"):
        self.calls.append((position_id, reason))
        if not self._returns:
            return None
        async with self._sf() as s:
            pos = await s.get(Position, position_id)
            if pos is not None:
                await s.delete(pos)
                await s.commit()
        return _FakeTrade(self._pnl)


class TestExternalCloseJournaling:
    async def test_phantom_journaled_when_order_manager_present(
        self, session_factory,
    ):
        await _seed_db_position(session_factory, symbol="SUI", pos_id="sui-1")
        client = FakeExchangeClient()
        client.positions = []  # exchange flat → SUI is a phantom (real close)
        om = _FakeOrderManager(session_factory, pnl=-1.22)

        loop = ReconciliationLoop(
            clients={"hyperliquid": client},
            session_factory=session_factory,
            auto_close_stale=True,
            close_after_misses=2,
            order_managers={"hyperliquid": om},
        )
        await loop.reconcile_once()          # pass 1 — report only
        r2 = await loop.reconcile_once()     # pass 2 — journal

        # Journaled via the OrderManager (real exit P&L), not plain-deleted.
        assert om.calls == [("sui-1", "reconciler_external_close")]
        assert len(r2.closed) == 1
        assert await _count_positions(session_factory) == 0

    async def test_phantom_falls_back_to_delete_when_journal_returns_none(
        self, session_factory,
    ):
        await _seed_db_position(session_factory, symbol="SUI", pos_id="sui-1")
        client = FakeExchangeClient()
        client.positions = []
        om = _FakeOrderManager(session_factory, returns_trade=False)

        loop = ReconciliationLoop(
            clients={"hyperliquid": client},
            session_factory=session_factory,
            auto_close_stale=True,
            close_after_misses=2,
            order_managers={"hyperliquid": om},
        )
        await loop.reconcile_once()
        r2 = await loop.reconcile_once()
        # Tried to journal, got None → plain-deleted anyway.
        assert om.calls  # was attempted
        assert len(r2.closed) == 1
        assert await _count_positions(session_factory) == 0

    async def test_duplicate_is_not_journaled(self, session_factory):
        # Exchange holds one BTC short; DB has the keeper + a wrong-side dupe.
        await _seed_db_position(
            session_factory, symbol="BTC", side="short", qty=0.001,
            pos_id="btc-keep",
        )
        await _seed_db_position(
            session_factory, symbol="BTC", side="long", qty=0.002,
            pos_id="btc-dup",
        )
        client = FakeExchangeClient()
        client.positions = [_ex_pos(symbol="BTC", side="short", qty=0.001)]
        om = _FakeOrderManager(session_factory)

        loop = ReconciliationLoop(
            clients={"hyperliquid": client},
            session_factory=session_factory,
            auto_close_stale=True,
            close_after_misses=2,
            order_managers={"hyperliquid": om},
        )
        await loop.reconcile_once()
        await loop.reconcile_once()
        # The duplicate is a bookkeeping dupe, never an independent position →
        # plain-deleted, NEVER journaled (journaling would double-count P&L).
        assert om.calls == []
        remaining = await _position_ids(session_factory)
        assert "btc-dup" not in remaining
        assert "btc-keep" in remaining

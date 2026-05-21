"""Tests for `thabrew.runtime.equity_snapshot_loop.EquitySnapshotLoop`.

Cover:
  - HWM carries forward: max(prev_hwm, current_equity).
  - Aggregation across multiple venues.
  - Skip-when-every-client-fails: no row written.
  - Integration with `dashboard.queries_v2.paper_equity_sparkline`: a
    freshly-written snapshot shows up in the dashboard query.
  - Integration with `DrawdownHaltOrchestrator`: a written snapshot
    unblocks the orchestrator's HWM lookup.

The dashboard contract was the original bug — `equity_snapshots` had
no writer outside the demo seed script. These tests pin the writer →
reader handshake so a future refactor can't silently regress it again.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from thabrew.dashboard.queries_v2 import paper_equity_sparkline
from thabrew.runtime.drawdown import DrawdownHaltOrchestrator
from thabrew.runtime.equity_snapshot_loop import EquitySnapshotLoop
from thabrew.storage.models import (
    BotState,
    BotStatus,
    EquitySnapshot,
)
from thabrew.storage.schemas import Balance, ExchangePosition


class _FakeClient:
    """Stand-in for ExchangeClient — only the methods the loop touches.

    Configurable per-call to model balance changes between ticks.
    """

    def __init__(
        self,
        *,
        venue: str = "hyperliquid",
        equity: float = 1000.0,
        available: float = 1000.0,
        positions: list[ExchangePosition] | None = None,
        raise_balance: Exception | None = None,
        raise_positions: Exception | None = None,
    ) -> None:
        self.venue = venue
        self.equity = equity
        self.available = available
        self.positions = positions or []
        self.raise_balance = raise_balance
        self.raise_positions = raise_positions

    async def get_balance(self) -> Balance:
        if self.raise_balance is not None:
            raise self.raise_balance
        return Balance(
            venue=self.venue,  # type: ignore[arg-type]
            equity=self.equity,
            available=self.available,
            used_margin=max(0.0, self.equity - self.available),
        )

    async def get_positions(self) -> list[ExchangePosition]:
        if self.raise_positions is not None:
            raise self.raise_positions
        return list(self.positions)


class _Clock:
    """Monotonic clock for deterministic, unique snapshot timestamps."""

    def __init__(self, start: datetime | None = None) -> None:
        self._t = start or datetime(2026, 5, 21, tzinfo=UTC)

    def __call__(self) -> datetime:
        t = self._t
        self._t = self._t + timedelta(seconds=60)
        return t


async def _count_snapshots(session_factory) -> int:
    async with session_factory() as session:
        rows = (await session.execute(select(EquitySnapshot))).scalars().all()
    return len(rows)


async def _latest_snapshot(session_factory) -> EquitySnapshot | None:
    async with session_factory() as session:
        return (
            await session.execute(
                select(EquitySnapshot)
                .order_by(EquitySnapshot.timestamp.desc())
                .limit(1)
            )
        ).scalar_one_or_none()


# ──────────────────────────────────────────────────────────────────────────
# HWM logic
# ──────────────────────────────────────────────────────────────────────────


async def test_first_tick_writes_snapshot_and_seeds_hwm(session_factory):
    client = _FakeClient(equity=1000.0, available=900.0)
    loop = EquitySnapshotLoop(
        clients={"hyperliquid": client},
        session_factory=session_factory,
        paper=True,
        time_provider=_Clock(),
    )
    snap = await loop.tick_once()
    assert snap is not None
    assert snap.equity == pytest.approx(1000.0)
    assert snap.high_water_mark == pytest.approx(1000.0)
    assert snap.available_balance == pytest.approx(900.0)
    assert snap.paper is True
    assert await _count_snapshots(session_factory) == 1


async def test_hwm_carries_forward_when_equity_drops(session_factory):
    """Equity falling must NOT lower the HWM."""
    client = _FakeClient(equity=1500.0)
    loop = EquitySnapshotLoop(
        clients={"hyperliquid": client},
        session_factory=session_factory,
        paper=True,
        time_provider=_Clock(),
    )
    first = await loop.tick_once()
    assert first.high_water_mark == pytest.approx(1500.0)

    client.equity = 900.0  # -40% drawdown
    second = await loop.tick_once()
    assert second is not None
    assert second.equity == pytest.approx(900.0)
    assert second.high_water_mark == pytest.approx(1500.0)


async def test_hwm_advances_on_new_high(session_factory):
    client = _FakeClient(equity=1000.0)
    loop = EquitySnapshotLoop(
        clients={"hyperliquid": client},
        session_factory=session_factory,
        paper=True,
        time_provider=_Clock(),
    )
    await loop.tick_once()

    client.equity = 1200.0
    snap = await loop.tick_once()
    assert snap.equity == pytest.approx(1200.0)
    assert snap.high_water_mark == pytest.approx(1200.0)

    client.equity = 1100.0
    snap = await loop.tick_once()
    assert snap.equity == pytest.approx(1100.0)
    assert snap.high_water_mark == pytest.approx(1200.0)


# ──────────────────────────────────────────────────────────────────────────
# Multi-venue + failure tolerance
# ──────────────────────────────────────────────────────────────────────────


async def test_aggregates_across_venues(session_factory):
    a = _FakeClient(venue="hyperliquid", equity=600.0, available=500.0)
    b = _FakeClient(venue="bybit", equity=400.0, available=350.0)
    loop = EquitySnapshotLoop(
        clients={"hyperliquid": a, "bybit": b},
        session_factory=session_factory,
        paper=True,
        time_provider=_Clock(),
    )
    snap = await loop.tick_once()
    assert snap is not None
    assert snap.equity == pytest.approx(1000.0)
    assert snap.available_balance == pytest.approx(850.0)


async def test_all_clients_fail_writes_no_row(session_factory):
    boom = RuntimeError("venue unreachable")
    client = _FakeClient(raise_balance=boom)
    loop = EquitySnapshotLoop(
        clients={"hyperliquid": client},
        session_factory=session_factory,
        paper=True,
        time_provider=_Clock(),
    )
    snap = await loop.tick_once()
    assert snap is None
    assert await _count_snapshots(session_factory) == 0


async def test_partial_failure_still_writes_succeeding_venues(session_factory):
    boom = RuntimeError("hl flaky")
    a = _FakeClient(venue="hyperliquid", equity=500.0, raise_balance=boom)
    b = _FakeClient(venue="bybit", equity=400.0)
    loop = EquitySnapshotLoop(
        clients={"hyperliquid": a, "bybit": b},
        session_factory=session_factory,
        paper=True,
        time_provider=_Clock(),
    )
    snap = await loop.tick_once()
    assert snap is not None
    assert snap.equity == pytest.approx(400.0)


async def test_paper_flag_is_persisted(session_factory):
    client = _FakeClient(equity=1000.0)
    loop = EquitySnapshotLoop(
        clients={"hyperliquid": client},
        session_factory=session_factory,
        paper=False,
        time_provider=_Clock(),
    )
    snap = await loop.tick_once()
    assert snap is not None
    assert snap.paper is False


async def test_unrealized_pnl_aggregated_from_positions(session_factory):
    positions = [
        ExchangePosition(
            venue="hyperliquid", symbol="BTC", side="long",
            quantity=0.1, entry_price=80000.0, unrealized_pnl=125.0,
            leverage=10.0,
        ),
        ExchangePosition(
            venue="hyperliquid", symbol="ETH", side="short",
            quantity=2.0, entry_price=3000.0, unrealized_pnl=-25.0,
            leverage=5.0,
        ),
    ]
    client = _FakeClient(equity=1000.0, positions=positions)
    loop = EquitySnapshotLoop(
        clients={"hyperliquid": client},
        session_factory=session_factory,
        paper=True,
        time_provider=_Clock(),
    )
    snap = await loop.tick_once()
    assert snap is not None
    assert snap.open_position_count == 2
    assert snap.unrealized_pnl == pytest.approx(100.0)


# ──────────────────────────────────────────────────────────────────────────
# Integration: dashboard sees freshly-written snapshots
# ──────────────────────────────────────────────────────────────────────────


async def test_dashboard_query_picks_up_loop_writes(session_factory):
    """The original bug: dashboard read $0 because nothing wrote rows.
    This test pins the contract — a loop tick → a sparkline point."""
    client = _FakeClient(equity=1000.0)
    loop = EquitySnapshotLoop(
        clients={"hyperliquid": client},
        session_factory=session_factory,
        paper=True,
        time_provider=_Clock(),
    )

    # Before any tick, dashboard has nothing.
    assert await paper_equity_sparkline(session_factory) == []

    await loop.tick_once()
    client.equity = 1050.0
    await loop.tick_once()

    points = await paper_equity_sparkline(session_factory)
    assert len(points) == 2
    assert points[0].equity == pytest.approx(1000.0)
    assert points[1].equity == pytest.approx(1050.0)


async def test_dashboard_query_filters_out_live_when_paper_only(session_factory):
    paper_client = _FakeClient(equity=1000.0)
    live_client = _FakeClient(equity=5000.0)
    paper_loop = EquitySnapshotLoop(
        clients={"hyperliquid": paper_client},
        session_factory=session_factory,
        paper=True,
        time_provider=_Clock(datetime(2026, 5, 21, 12, 0, tzinfo=UTC)),
    )
    live_loop = EquitySnapshotLoop(
        clients={"hyperliquid": live_client},
        session_factory=session_factory,
        paper=False,
        time_provider=_Clock(datetime(2026, 5, 21, 13, 0, tzinfo=UTC)),
    )
    await paper_loop.tick_once()
    await live_loop.tick_once()

    points = await paper_equity_sparkline(session_factory)
    assert len(points) == 1
    assert points[0].equity == pytest.approx(1000.0)


# ──────────────────────────────────────────────────────────────────────────
# Integration: drawdown orchestrator unblocked by snapshot writer
# ──────────────────────────────────────────────────────────────────────────


async def test_drawdown_orchestrator_reads_loop_written_snapshot(session_factory):
    """Drawdown halt was the other casualty of the empty-table bug.
    With the loop running, the orchestrator should see equity/hwm and
    fire a halt when the breach math holds."""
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

    # First tick: equity = HWM = 1000. No drawdown.
    client = _FakeClient(equity=1000.0)
    loop = EquitySnapshotLoop(
        clients={"hyperliquid": client},
        session_factory=session_factory,
        paper=True,
        time_provider=_Clock(),
    )
    await loop.tick_once()

    # Second tick: equity collapses past the -60% halt threshold.
    client.equity = 350.0
    await loop.tick_once()

    # Wire the orchestrator with a no-op order-manager dict — we only
    # care that the breach is *detected*; the force-close path is
    # covered in test_drawdown.py.
    class _NoOpOM:
        async def force_close(self, *_args, **_kwargs) -> None:
            return None

    orch = DrawdownHaltOrchestrator(
        order_managers={"hyperliquid": _NoOpOM()},  # type: ignore[dict-item]
        session_factory=session_factory,
        paper=True,
        time_provider=_Clock(),
    )
    triggered = await orch.tick_once()
    assert triggered is True

    async with session_factory() as session:
        bs = await session.get(BotState, 1)
    assert bs.status == BotStatus.HALTED_DRAWDOWN.value

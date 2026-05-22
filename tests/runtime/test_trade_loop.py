"""Tests for `thabrew.runtime.trade_loop.TradeLoop.process_signal`.

Exercises the end-to-end path: signal → ProposedOrder → AccountState →
risk manager → OrderManager → DB. Strategy 1 being deferred means the
scanner never produces signals in practice, but the pipeline must work
when fed an injected signal.

Three flows asserted:
  1. Happy path: signal in, paper position opened, signal.outcome=executed.
  2. Risk rejects: signal in, paper position NOT opened, signal.outcome
     contains the risk reason.
  3. Unknown venue: signal in, signal.outcome=rejected_venue.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from thabrew.execution.order_manager import OrderManager
from thabrew.execution.paper_client import PaperClient
from thabrew.risk.manager import RiskConfig
from thabrew.runtime.dispatcher import VenueDispatcher
from thabrew.runtime.trade_loop import TradeLoop, make_trend_signal
from thabrew.storage.models import (
    BotState,
    BotStatus,
    Position,
    Signal,
    UniverseSnapshot,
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


async def _seed(
    session_factory,
    *,
    symbol: str = "BTC",
    universe_volume: float = 200_000_000.0,
) -> None:
    """Seed bot_state RUNNING + a fresh universe snapshot for the symbol."""
    async with session_factory() as session:
        session.add(
            BotState(
                id=1,
                status=BotStatus.RUNNING.value,
                paper_mode=True,
                updated_at=datetime.now(UTC),
            )
        )
        session.add(
            UniverseSnapshot(
                snapshot_at=datetime.now(UTC),
                venue="hyperliquid",
                symbol=symbol,
                rank=1,
                volume_24h_usd=universe_volume,
            )
        )
        await session.commit()


async def _build_loop(session_factory, *, equity: float = 1000.0) -> TradeLoop:
    mids = _FakeMidProvider({"BTC": 80000.0})
    pc = PaperClient(
        mid_provider=mids, session_factory=session_factory,
        starting_equity_usd=equity, slippage_bps=0.0,
    )
    om = OrderManager(client=pc, session_factory=session_factory, paper=True)
    dispatcher = VenueDispatcher(order_managers={"hyperliquid": om})
    return TradeLoop(
        dispatcher=dispatcher,
        session_factory=session_factory,
        venues=["hyperliquid"],
        scan_interval_s=900.0,
        risk_config=RiskConfig(),
    )


async def test_process_signal_happy_path_opens_paper_position(session_factory):
    await _seed(session_factory)
    loop = await _build_loop(session_factory)
    signal = make_trend_signal(
        venue="hyperliquid", symbol="BTC", side="long",
        entry_price=80000.0, stop_pct=0.01, tp_pct=0.02,
    )
    outcome = await loop.process_signal(signal)
    assert outcome.outcome == "executed"
    # Position row exists, paper=True.
    async with session_factory() as session:
        positions = list(
            (await session.execute(select(Position))).scalars().all()
        )
        sig = await session.get(Signal, signal.id)
    assert len(positions) == 1
    assert positions[0].paper is True
    assert sig is not None
    assert sig.outcome == "executed"


async def test_process_signal_rejected_when_below_min_volume(session_factory):
    # Volume below the $2M floor → INSUFFICIENT_LIQUIDITY.
    await _seed(session_factory, universe_volume=1_000.0)
    loop = await _build_loop(session_factory)
    signal = make_trend_signal(
        venue="hyperliquid", symbol="BTC", side="long",
        entry_price=80000.0, stop_pct=0.01, tp_pct=0.02,
    )
    outcome = await loop.process_signal(signal)
    assert outcome.outcome == "rejected_risk"
    assert "INSUFFICIENT_LIQUIDITY" in (outcome.detail or "")
    async with session_factory() as session:
        positions = list(
            (await session.execute(select(Position))).scalars().all()
        )
    assert positions == []


async def test_process_signal_unknown_venue(session_factory):
    await _seed(session_factory)
    loop = await _build_loop(session_factory)
    # Force a venue the dispatcher doesn't know — bybit is not wired.
    signal = make_trend_signal(
        venue="bybit", symbol="BTC", side="long",
        entry_price=80000.0, stop_pct=0.01, tp_pct=0.02,
    )
    outcome = await loop.process_signal(signal)
    assert outcome.outcome == "rejected_venue"
    assert "bybit" in (outcome.detail or "")


async def test_process_signal_idempotent_on_same_id(session_factory):
    await _seed(session_factory)
    loop = await _build_loop(session_factory)
    signal = make_trend_signal(
        venue="hyperliquid", symbol="BTC", side="long",
        entry_price=80000.0, stop_pct=0.01, tp_pct=0.02,
    )
    first = await loop.process_signal(signal)
    assert first.outcome == "executed"
    # Process the same signal again — OrderManager idempotency means we
    # don't get a second position.
    second = await loop.process_signal(signal)
    # The second call goes through the risk manager again; the existing
    # position triggers NO_AVERAGING. The outcome we report depends on
    # ordering — the key invariant is "no second position opened."
    async with session_factory() as session:
        positions = list(
            (await session.execute(select(Position))).scalars().all()
        )
    assert len(positions) == 1
    assert second.outcome in ("executed", "rejected_risk")


@pytest.mark.parametrize("ctor_kwarg", ["scan_interval_s", "top_n_universe"])
def test_constructor_validates_args(session_factory, ctor_kwarg):
    mids = _FakeMidProvider({"BTC": 80000.0})
    pc = PaperClient(
        mid_provider=mids, session_factory=session_factory,
        starting_equity_usd=1000.0, slippage_bps=0.0,
    )
    om = OrderManager(client=pc, session_factory=session_factory, paper=True)
    dispatcher = VenueDispatcher(order_managers={"hyperliquid": om})
    if ctor_kwarg == "scan_interval_s":
        with pytest.raises(ValueError, match="scan_interval_s"):
            TradeLoop(
                dispatcher=dispatcher,
                session_factory=session_factory,
                venues=["hyperliquid"],
                scan_interval_s=0,
            )
    else:
        # top_n_universe doesn't validate; trivial smoke.
        TradeLoop(
            dispatcher=dispatcher,
            session_factory=session_factory,
            venues=["hyperliquid"],
            top_n_universe=10,
        )

"""Tests for thabrew.runtime.polymarket_executor (Phase 7.5).

Uses a real in-memory SQLite so the persistence path is exercised end to
end; the Polymarket client and account-state provider are fakes.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from thabrew.llm.schemas import LLMProposal
from thabrew.runtime.polymarket_executor import PolymarketExecutor
from thabrew.storage.models import Base, PolymarketPosition
from thabrew.storage.schemas import (
    ApprovedPolymarketOrder,
    OrderPlacementError,
    PolymarketAccountState,
    PolymarketOrderResult,
    ProposedPolymarketOrder,
    RejectedPolymarketOrder,
)


@pytest_asyncio.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _proposed(**over) -> ProposedPolymarketOrder:
    base = dict(
        signal_id="sig-1",
        market_slug="fed-cuts-june-2026",
        outcome="yes",
        max_entry_price=0.40,
        target_exit_price=0.70,
        position_size_usd=50.0,
        source_strategy="event",
        confidence=0.82,
        token_id="tok-yes",
        market_question="Fed cut in June?",
    )
    base.update(over)
    return ProposedPolymarketOrder(**base)


def _state(**over) -> PolymarketAccountState:
    base = dict(
        equity=1000.0,
        high_water_mark=1000.0,
        daily_starting_equity=1000.0,
        bot_status="running",
        active_capital_usd=1000.0,
        open_polymarket_positions=[],
        market_24h_volume_usd=250_000.0,
        market_last_hour_volume_usd=0.0,
        book_depth_usd_at_max_price=5_000.0,
        seconds_to_resolution=10 * 86400.0,
    )
    base.update(over)
    return PolymarketAccountState(**base)


class FakeClient:
    venue = "polymarket"

    def __init__(self) -> None:
        self.placed: list[dict] = []
        self.result: PolymarketOrderResult | None = None
        self.raise_exc: Exception | None = None

    async def place_polymarket_limit(self, **kw) -> PolymarketOrderResult:
        self.placed.append(kw)
        if self.raise_exc is not None:
            raise self.raise_exc
        if self.result is not None:
            return self.result
        return PolymarketOrderResult(
            market_slug=kw["market_slug"], outcome=kw["outcome"],
            token_id="tok-yes", order_id="0xlive", status="filled",
            filled_shares=kw["shares"], avg_fill_price=kw["max_price"],
        )

    async def get_market_price(self, market_slug, outcome) -> float:
        return 0.40

    async def redeem_resolved(self, condition_id):
        return {}


def _provider(state):
    async def provide(_proposed):
        return state
    return provide


async def _rows(sf) -> list[PolymarketPosition]:
    async with sf() as s:
        return list((await s.execute(select(PolymarketPosition))).scalars().all())


# ── live mode ───────────────────────────────────────────────────────────────


class TestExecuteLive:
    async def test_approved_fill_persists_position(self, session_factory):
        client = FakeClient()
        ex = PolymarketExecutor(
            client=client, account_state_provider=_provider(_state()),
            session_factory=session_factory, paper=False,
        )
        verdict = await ex.execute(_proposed())
        assert isinstance(verdict, ApprovedPolymarketOrder)
        # shares = floor(50/0.40) = 125
        assert verdict.shares == 125
        assert client.placed and client.placed[0]["shares"] == 125
        rows = await _rows(session_factory)
        assert len(rows) == 1
        assert rows[0].market_slug == "fed-cuts-june-2026"
        assert rows[0].outcome == "yes"
        assert rows[0].quantity == 125
        assert rows[0].status == "open"
        assert rows[0].paper is False
        assert rows[0].usdc_in == pytest.approx(50.0)

    async def test_rejected_does_not_place_or_persist(self, session_factory):
        client = FakeClient()
        # Thin market → POLYMARKET_THIN_MARKET reject.
        ex = PolymarketExecutor(
            client=client,
            account_state_provider=_provider(_state(market_24h_volume_usd=1.0)),
            session_factory=session_factory, paper=False,
        )
        verdict = await ex.execute(_proposed())
        assert isinstance(verdict, RejectedPolymarketOrder)
        assert verdict.reason == "POLYMARKET_THIN_MARKET"
        assert client.placed == []
        assert await _rows(session_factory) == []

    async def test_no_state_returns_none(self, session_factory):
        client = FakeClient()
        ex = PolymarketExecutor(
            client=client, account_state_provider=_provider(None),
            session_factory=session_factory, paper=False,
        )
        assert await ex.execute(_proposed()) is None
        assert client.placed == []

    async def test_placement_failure_no_row(self, session_factory):
        client = FakeClient()
        client.raise_exc = OrderPlacementError("rejected", kind="entry_rejected")
        ex = PolymarketExecutor(
            client=client, account_state_provider=_provider(_state()),
            session_factory=session_factory, paper=False,
        )
        verdict = await ex.execute(_proposed())
        assert isinstance(verdict, ApprovedPolymarketOrder)  # risk approved
        assert await _rows(session_factory) == []            # but no fill

    async def test_resting_order_not_persisted(self, session_factory):
        client = FakeClient()
        client.result = PolymarketOrderResult(
            market_slug="fed-cuts-june-2026", outcome="yes",
            order_id="0xrest", status="resting", filled_shares=0,
            avg_fill_price=0.0,
        )
        ex = PolymarketExecutor(
            client=client, account_state_provider=_provider(_state()),
            session_factory=session_factory, paper=False,
        )
        await ex.execute(_proposed())
        assert await _rows(session_factory) == []


# ── paper mode ──────────────────────────────────────────────────────────────


class TestExecutePaper:
    async def test_paper_fill_simulated_without_client(self, session_factory):
        client = FakeClient()
        ex = PolymarketExecutor(
            client=client, account_state_provider=_provider(_state()),
            session_factory=session_factory, paper=True,
        )
        verdict = await ex.execute(_proposed())
        assert isinstance(verdict, ApprovedPolymarketOrder)
        # Paper mode must NOT touch the real client.
        assert client.placed == []
        rows = await _rows(session_factory)
        assert len(rows) == 1
        assert rows[0].paper is True
        assert rows[0].entry_price == pytest.approx(0.40)
        assert rows[0].quantity == 125


# ── alerts ──────────────────────────────────────────────────────────────────


def _llm_pm(**over) -> LLMProposal:
    base = dict(
        item_ids=["i-1"],
        venue="polymarket",
        symbol_or_market="fed-cuts-june-2026",
        side="yes",
        thesis="Market underprices a June cut given the dovish testimony.",
        catalyst="Powell testimony",
        confidence=0.82,
        time_horizon_hours=240,
        polymarket_entry_price_max=0.40,
        polymarket_target_price=0.70,
        risk_flags=[],
    )
    base.update(over)
    return LLMProposal(**base)


class TestExecuteEventProposal:
    async def test_sizes_by_tier_and_persists(self, session_factory):
        # confidence 0.82 -> 0.25 tier; active capital $71 -> $17.75 size
        # -> shares = floor(17.75 / 0.40) = 44.
        client = FakeClient()
        ex = PolymarketExecutor(
            client=client,
            account_state_provider=_provider(_state(active_capital_usd=71.0)),
            session_factory=session_factory, paper=True,
        )
        verdict = await ex.execute_event_proposal(_llm_pm(), "sig-9")
        assert isinstance(verdict, ApprovedPolymarketOrder)
        assert verdict.shares == 44
        rows = await _rows(session_factory)
        assert rows[0].quantity == 44
        assert rows[0].outcome == "yes"

    async def test_size_capped_at_per_position_limit(self, session_factory):
        # Big book: 0.15 tier * $100k = $15k, capped at $100/position.
        # shares = floor(100 / 0.40) = 250.
        ex = PolymarketExecutor(
            client=FakeClient(),
            account_state_provider=_provider(_state(
                active_capital_usd=100_000.0, book_depth_usd_at_max_price=50_000.0,
            )),
            session_factory=session_factory, paper=True,
        )
        verdict = await ex.execute_event_proposal(_llm_pm(), "sig-9")
        assert isinstance(verdict, ApprovedPolymarketOrder)
        assert verdict.shares == 250

    async def test_non_polymarket_proposal_raises(self, session_factory):
        ex = PolymarketExecutor(
            client=FakeClient(), account_state_provider=_provider(_state()),
            session_factory=session_factory, paper=True,
        )
        perp = _llm_pm(
            venue="hyperliquid", side="long", symbol_or_market="BTC",
            polymarket_entry_price_max=None, polymarket_target_price=None,
            suggested_stop_pct=0.03, suggested_tp_pct=0.07,
        )
        with pytest.raises(ValueError, match="not a polymarket"):
            await ex.execute_event_proposal(perp, "sig-9")


class TestEdgeGate:
    async def test_insufficient_edge_rejects_without_state_or_place(
        self, session_factory,
    ):
        # entry 0.40, target 0.44 → edge 0.04 < 0.08 default min.
        called = {"state": False}

        async def provide(_p):
            called["state"] = True
            return _state()
        client = FakeClient()
        ex = PolymarketExecutor(
            client=client, account_state_provider=provide,
            session_factory=session_factory, paper=True,
        )
        verdict = await ex.execute_event_proposal(
            _llm_pm(polymarket_entry_price_max=0.40,
                    polymarket_target_price=0.44),
            "sig-edge",
        )
        assert isinstance(verdict, RejectedPolymarketOrder)
        assert verdict.reason == "POLYMARKET_INSUFFICIENT_EDGE"
        # Gate runs BEFORE state fetch / placement / persistence.
        assert called["state"] is False
        assert client.placed == []
        assert await _rows(session_factory) == []

    async def test_healthy_edge_passes(self, session_factory):
        # entry 0.40, target 0.70 → edge 0.30 ≥ 0.08.
        ex = PolymarketExecutor(
            client=FakeClient(), account_state_provider=_provider(_state()),
            session_factory=session_factory, paper=True,
        )
        verdict = await ex.execute_event_proposal(_llm_pm(), "sig-ok")
        assert isinstance(verdict, ApprovedPolymarketOrder)

    async def test_edge_rejection_fires_alert(self, session_factory):
        events = []

        async def alert(ev, payload):
            events.append((ev, payload))
        ex = PolymarketExecutor(
            client=FakeClient(), account_state_provider=_provider(_state()),
            session_factory=session_factory, paper=True, alert=alert,
        )
        await ex.execute_event_proposal(
            _llm_pm(polymarket_entry_price_max=0.60,
                    polymarket_target_price=0.62),
            "sig-edge",
        )
        assert any(
            ev == "polymarket_rejected"
            and p["reason"] == "POLYMARKET_INSUFFICIENT_EDGE"
            for ev, p in events
        )


class TestConvexitySizing:
    async def test_cheap_entry_sizes_up_vs_mid(self, session_factory):
        # Same confidence/capital; a cheap convex entry buys more $ exposure
        # than a mid-band entry (POLYMARKET-STRATEGY §2C). Compare usdc_in.
        async def run(entry, target):
            ex = PolymarketExecutor(
                client=FakeClient(),
                account_state_provider=_provider(_state(active_capital_usd=200.0)),
                session_factory=session_factory, paper=True,
            )
            v = await ex.execute_event_proposal(
                _llm_pm(polymarket_entry_price_max=entry,
                        polymarket_target_price=target),
                "sig-cx",
            )
            assert isinstance(v, ApprovedPolymarketOrder)
            return v.usdc_cost_estimate

        mid = await run(0.40, 0.70)     # mid-band, multiplier 1.0
        cheap = await run(0.10, 0.50)   # cheap, boosted
        assert cheap > mid


class TestAlerts:
    async def test_executed_alert_fired(self, session_factory):
        events = []

        async def alert(ev, payload):
            events.append((ev, payload))
        ex = PolymarketExecutor(
            client=FakeClient(), account_state_provider=_provider(_state()),
            session_factory=session_factory, paper=True, alert=alert,
        )
        await ex.execute(_proposed())
        assert any(ev == "polymarket_executed" for ev, _ in events)

    async def test_rejected_alert_fired(self, session_factory):
        events = []

        async def alert(ev, payload):
            events.append((ev, payload))
        ex = PolymarketExecutor(
            client=FakeClient(),
            account_state_provider=_provider(_state(market_24h_volume_usd=1.0)),
            session_factory=session_factory, paper=True, alert=alert,
        )
        await ex.execute(_proposed())
        assert any(ev == "polymarket_rejected" for ev, _ in events)

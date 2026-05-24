"""Tests for thabrew.runtime.polymarket_compose (Phase 7.5 wiring helpers)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from thabrew.data.polymarket_clob import BookLevel, OrderBook
from thabrew.data.polymarket_gamma import GammaMarket
from thabrew.runtime.polymarket_compose import (
    GammaResolver,
    book_depth_usd,
    load_open_polymarket_positions,
    make_arb_on_opportunity,
    make_shadow_on_opportunity,
)
from thabrew.storage.models import Base, PolymarketPosition
from thabrew.strategies.polymarket_arb_scanner import PolymarketArbOpportunity


@pytest_asyncio.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _add_position(sf, *, slug, outcome, usdc_in, status="open", paper=False):
    async with sf() as s:
        s.add(PolymarketPosition(
            id=str(uuid.uuid4()), market_slug=slug, outcome=outcome,
            entry_time=datetime.now(UTC), entry_price=0.4, quantity=10,
            usdc_in=usdc_in, status=status, paper=paper,
        ))
        await s.commit()


class TestLoadOpenPositions:
    async def test_only_open_matching_paper_flag(self, session_factory):
        await _add_position(session_factory, slug="m1", outcome="yes", usdc_in=40, paper=False)
        await _add_position(session_factory, slug="m2", outcome="no", usdc_in=20, paper=True)
        await _add_position(session_factory, slug="m3", outcome="yes", usdc_in=10, status="closed_sold", paper=False)
        live = await load_open_polymarket_positions(session_factory, paper=False)
        assert [(p.market_slug, p.outcome) for p in live] == [("m1", "yes")]
        paper = await load_open_polymarket_positions(session_factory, paper=True)
        assert [p.market_slug for p in paper] == ["m2"]

    async def test_empty(self, session_factory):
        assert await load_open_polymarket_positions(session_factory, paper=False) == []


class TestBookDepth:
    def test_none_book_zero(self):
        assert book_depth_usd(None, 0.5) == 0.0

    def test_depth_at_or_below(self):
        book = OrderBook(
            token_id="t",
            asks=[BookLevel(price=0.40, size=100), BookLevel(price=0.50, size=100)],
        )
        # only the 0.40 level is at/below 0.45 -> 0.40*100 = 40
        assert book_depth_usd(book, 0.45) == pytest.approx(40.0)
        # both levels at/below 0.50 -> 40 + 50 = 90
        assert book_depth_usd(book, 0.50) == pytest.approx(90.0)


class FakeGamma:
    def __init__(self, markets, *, count_box=None):
        self._markets = markets
        self.fetches = 0

    async def fetch_active_markets(self):
        self.fetches += 1
        return list(self._markets)


def _gmarket(slug="m1"):
    return GammaMarket(
        slug=slug, question="Q?", token_ids=[f"{slug}-yes", f"{slug}-no"],
        volume_24h_usd=100_000.0, end_date=datetime(2026, 6, 1, tzinfo=UTC),
        closed=False, active=True,
    )


class TestGammaResolver:
    async def test_resolve_market_and_token(self):
        g = FakeGamma([_gmarket("m1")])
        r = GammaResolver(g, ttl_seconds=30.0, clock=lambda: 1000.0)
        m = await r.resolve_market("m1")
        assert m is not None and m.slug == "m1"
        assert await r.resolve_token("m1", "yes") == "m1-yes"
        assert await r.resolve_token("m1", "no") == "m1-no"
        assert await r.resolve_token("missing", "yes") is None

    async def test_ttl_cache_avoids_refetch(self):
        g = FakeGamma([_gmarket("m1")])
        t = [1000.0]
        r = GammaResolver(g, ttl_seconds=30.0, clock=lambda: t[0])
        await r.resolve_market("m1")
        await r.resolve_market("m1")
        assert g.fetches == 1  # cached
        t[0] = 1040.0  # past TTL
        await r.resolve_market("m1")
        assert g.fetches == 2  # refetched


class FakeExecutor:
    def __init__(self):
        self.legs = []

    async def execute(self, proposed):
        self.legs.append(proposed)
        return None


def _opp(yes_ask=0.42, no_ask=0.42, depth=500.0):
    return PolymarketArbOpportunity(
        market_slug="m1", question="Q?", yes_token_id="m1-yes",
        no_token_id="m1-no", yes_ask=yes_ask, no_ask=no_ask, net_edge=0.05,
        annualised_edge=1.0, fillable_depth_usd=depth, hours_to_resolution=240.0,
        confidence=0.85,
    )


class TestArbOnOpportunity:
    async def test_executes_both_legs_with_equal_shares(self):
        ex = FakeExecutor()
        cb = make_arb_on_opportunity(
            executor=ex, open_arb_count_provider=_count(0),
            per_position_cap_usd=100.0, max_concurrent_arbs=2,
        )
        await cb(_opp())
        assert len(ex.legs) == 2
        yes, no = ex.legs
        assert yes.outcome == "yes" and no.outcome == "no"
        # shares = min(floor(100/0.42)=238, floor(500/0.42)=1190) = 238
        assert int(yes.position_size_usd / yes.max_entry_price) == 238
        assert int(no.position_size_usd / no.max_entry_price) == 238
        assert yes.is_hedge_leg and no.is_hedge_leg

    async def test_concurrent_cap_blocks(self):
        ex = FakeExecutor()
        cb = make_arb_on_opportunity(
            executor=ex, open_arb_count_provider=_count(2),
            per_position_cap_usd=100.0, max_concurrent_arbs=2,
        )
        await cb(_opp())
        assert ex.legs == []

    async def test_depth_limits_shares(self):
        ex = FakeExecutor()
        cb = make_arb_on_opportunity(
            executor=ex, open_arb_count_provider=_count(0),
            per_position_cap_usd=100.0,
        )
        await cb(_opp(depth=10.0))  # depth too thin -> floor(10/0.42)=23 shares
        # 23 >= 5, so it executes; shares bounded by depth not cap.
        assert len(ex.legs) == 2
        assert int(ex.legs[0].position_size_usd / ex.legs[0].max_entry_price) == 23

    async def test_below_min_shares_skips(self):
        ex = FakeExecutor()
        cb = make_arb_on_opportunity(
            executor=ex, open_arb_count_provider=_count(0),
            per_position_cap_usd=1.0,  # cap too small -> floor(1/0.42)=2 < 5
        )
        await cb(_opp())
        assert ex.legs == []

    async def test_pair_budget_caps_combined_cost(self):
        # $10 pair budget, yes+no=0.84/share: combined cost must stay <= budget.
        # per-leg cap floor(100/0.42)=238, but pair guard floor(10/0.84)=11 wins.
        ex = FakeExecutor()
        cb = make_arb_on_opportunity(
            executor=ex, open_arb_count_provider=_count(0),
            per_position_cap_usd=100.0, pair_budget_provider=_bal(10.0),
        )
        await cb(_opp(depth=500.0))
        assert len(ex.legs) == 2
        shares = int(ex.legs[0].position_size_usd / ex.legs[0].max_entry_price)
        assert shares == 11
        # Both legs together cost <= the budget.
        assert shares * (0.42 + 0.42) <= 10.0

    async def test_zero_budget_skips(self):
        ex = FakeExecutor()
        cb = make_arb_on_opportunity(
            executor=ex, open_arb_count_provider=_count(0),
            per_position_cap_usd=100.0, pair_budget_provider=_bal(0.0),
        )
        await cb(_opp())
        assert ex.legs == []


def _count(n):
    async def provider():
        return n
    return provider


def _bal(x):
    async def provider():
        return x
    return provider


def _arb_opp(slug: str = "will-x-happen") -> PolymarketArbOpportunity:
    return PolymarketArbOpportunity(
        market_slug=slug,
        question="Will X happen by Friday?",
        yes_token_id="tok-yes",
        no_token_id="tok-no",
        yes_ask=0.48,
        no_ask=0.49,
        net_edge=0.03,
        annualised_edge=2.5,
        fillable_depth_usd=120.0,
        hours_to_resolution=36.0,
        confidence=0.78,
    )


class TestShadowOnOpportunity:
    """Observe-only arb callback: records to system_events, places NO order,
    needs no credentials. Proves the structural edge before funding."""

    async def test_writes_pm_arb_shadow_event(self, session_factory):
        from sqlalchemy import select

        from thabrew.storage.models import SystemEvent

        cb = make_shadow_on_opportunity(session_factory)
        await cb(_arb_opp("market-a"))

        async with session_factory() as s:
            rows = (await s.execute(
                select(SystemEvent).where(SystemEvent.kind == "pm_arb_shadow")
            )).scalars().all()
        assert len(rows) == 1
        p = rows[0].payload
        assert p["market_slug"] == "market-a"
        assert p["net_edge"] == 0.03
        assert p["confidence"] == 0.78
        assert p["fillable_depth_usd"] == 120.0
        assert rows[0].severity == "info"
        assert rows[0].source == "pm_arb_shadow"


# ── PM equity rails (audit CR2/H3) ───────────────────────────────────────────
class TestPmBookEquity:
    def test_balance_plus_cost_basis(self):
        from thabrew.runtime.polymarket_compose import pm_book_equity
        pos = [_pos_view(4.0), _pos_view(6.0)]
        assert pm_book_equity(20.0, pos) == pytest.approx(30.0)

    def test_negative_balance_floored_to_zero(self):
        from thabrew.runtime.polymarket_compose import pm_book_equity
        assert pm_book_equity(-5.0, []) == 0.0


def _pos_view(usdc_in: float):
    from types import SimpleNamespace
    return SimpleNamespace(usdc_in=usdc_in)


async def _add_equity_event(sf, *, equity, ts):
    from thabrew.storage.models import SystemEvent
    async with sf() as s:
        s.add(SystemEvent(
            ts=ts, kind="pm_equity", severity="info",
            source="pm_equity", payload={"equity": equity},
        ))
        await s.commit()


async def _count_equity_events(sf) -> int:
    from sqlalchemy import select

    from thabrew.storage.models import SystemEvent
    async with sf() as s:
        rows = (await s.execute(
            select(SystemEvent).where(SystemEvent.kind == "pm_equity")
        )).scalars().all()
    return len(rows)


class TestPmEquityRails:
    async def test_empty_history_floors_to_equity_and_writes(self, session_factory):
        from thabrew.runtime.polymarket_compose import resolve_pm_equity_rails
        now = datetime(2026, 5, 24, 12, tzinfo=UTC)
        hwm, day = await resolve_pm_equity_rails(session_factory, equity=30.0, now=now)
        assert hwm == pytest.approx(30.0)
        assert day == pytest.approx(30.0)
        assert await _count_equity_events(session_factory) == 1  # snapshot written

    async def test_hwm_is_max_over_history(self, session_factory):
        from thabrew.runtime.polymarket_compose import resolve_pm_equity_rails
        now = datetime(2026, 5, 24, 12, tzinfo=UTC)
        await _add_equity_event(session_factory, equity=50.0,
                                ts=datetime(2026, 5, 20, 9, tzinfo=UTC))
        hwm, _ = await resolve_pm_equity_rails(session_factory, equity=30.0, now=now)
        assert hwm == pytest.approx(50.0)  # peak preserved despite lower current

    async def test_day_open_from_pre_daystart_snapshot(self, session_factory):
        from thabrew.runtime.polymarket_compose import resolve_pm_equity_rails
        now = datetime(2026, 5, 24, 12, tzinfo=UTC)
        # yesterday close (pre day-start) = 40; today intraday (post) = 25
        await _add_equity_event(session_factory, equity=40.0,
                                ts=datetime(2026, 5, 23, 23, tzinfo=UTC))
        await _add_equity_event(session_factory, equity=25.0,
                                ts=datetime(2026, 5, 24, 8, tzinfo=UTC))
        hwm, day = await resolve_pm_equity_rails(session_factory, equity=30.0, now=now)
        assert day == pytest.approx(40.0)   # latest snapshot at/before 00:00 today
        assert hwm == pytest.approx(40.0)   # max(30, 40, 25)

    async def test_throttle_skips_recent_write(self, session_factory):
        from thabrew.runtime.polymarket_compose import resolve_pm_equity_rails
        now = datetime(2026, 5, 24, 12, 0, 0, tzinfo=UTC)
        await _add_equity_event(session_factory, equity=30.0,
                                ts=datetime(2026, 5, 24, 11, 59, 0, tzinfo=UTC))  # 60s ago
        await resolve_pm_equity_rails(session_factory, equity=31.0, now=now,
                                      throttle_seconds=300.0)
        assert await _count_equity_events(session_factory) == 1  # no new write (throttled)

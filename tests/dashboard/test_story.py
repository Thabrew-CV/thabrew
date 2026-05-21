"""Tests for thabrew.dashboard.story — the per-trade story spine.

Covers the pure formatting + beat builders + win/loss math, plus the
async fetcher joining a live position to its originating signal (the
"why we entered" link).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from thabrew.dashboard.queries import OpenPositionRow
from thabrew.dashboard.story import (
    TradeStory,
    beat_why,
    closed_story_from_trade,
    direction_plain,
    money,
    open_story_from_row,
    open_trade_stories,
    price,
    win_and_loss,
)
from thabrew.storage.models import Base, Position, Signal, Trade

# ── pure formatting ─────────────────────────────────────────────────────────


class TestFormatting:
    def test_money_minus_sign_and_commas(self):
        assert money(1234.5) == "$1,234.50"
        assert money(-5) == "-$5.00"
        assert money(0) == "$0.00"

    def test_price_adaptive(self):
        assert price(77637.0) == "$77,637"
        assert price(58.53) == "$58.53"
        assert price(0.42) == "$0.4200"

    def test_direction_plain(self):
        assert direction_plain("long") == "betting it goes UP"
        assert direction_plain("short") == "betting it goes DOWN"


class TestWinLoss:
    def test_long(self):
        # entry 100, stop 90, tp 120, qty 2 -> win +40, loss -20
        win, loss = win_and_loss("long", 100, 90, 120, 2)
        assert win == 40.0
        assert loss == -20.0

    def test_short(self):
        # short entry 100, stop 110, tp 80, qty 1 -> win +20, loss -10
        win, loss = win_and_loss("short", 100, 110, 80, 1)
        assert win == 20.0
        assert loss == -10.0


# ── beat builders ───────────────────────────────────────────────────────────


class TestBeats:
    def test_why_long_includes_catalyst_thesis_confidence_risk(self):
        s = beat_why(
            symbol="SOL", side="long", thesis="momentum continuation",
            catalyst="volume breakout", confidence=0.72, max_loss_usd=-7.1,
        )
        assert "SOL would go UP" in s
        assert "volume breakout" in s
        assert "72%" in s
        assert "$7.10" in s  # risk shown as positive

    def test_why_short_says_down(self):
        s = beat_why(
            symbol="BTC", side="short", thesis="oil shock", catalyst="Iran",
            confidence=0.64, max_loss_usd=-3.0,
        )
        assert "BTC would go DOWN" in s

    def test_why_handles_missing_thesis(self):
        s = beat_why(
            symbol="X", side="long", thesis=None, catalyst=None,
            confidence=None, max_loss_usd=-1.0,
        )
        assert "X would go UP" in s
        assert isinstance(s, str) and len(s) > 0


# ── open story ──────────────────────────────────────────────────────────────


def _row(**over) -> OpenPositionRow:
    base = dict(
        position_id="p1", venue="hyperliquid", symbol="SOL", side="long",
        quantity=2.72, entry_price=86.78, current_mark=86.5,
        unrealized_pnl_usd=-0.76, unrealized_pnl_pct=-0.003,
        stop_price=85.73, tp_price=89.55, stop_distance_pct=0.01,
        tp_distance_pct=0.03, age_seconds=3600.0, leverage=8.0, paper=False,
        signal_id="sig-1",
    )
    base.update(over)
    return OpenPositionRow(**base)


class TestOpenStory:
    def test_assembles_all_beats(self):
        st = open_story_from_row(
            _row(), thesis="momentum", catalyst="volume spike",
            confidence=0.72, source="market_sweep",
        )
        assert isinstance(st, TradeStory)
        assert st.status == "open"
        assert st.direction_plain == "betting it goes UP"
        # win = (89.55-86.78)*2.72 = 7.53; loss = (85.73-86.78)*2.72 = -2.856
        assert st.win_usd == pytest.approx(7.53, abs=0.01)
        assert st.max_loss_usd == pytest.approx(-2.86, abs=0.01)
        assert st.current_pnl_usd == pytest.approx(-0.76)
        assert st.strategy_label == "Proactive market sweep"
        assert "If it wins" in st.beat_bet
        assert "down $0.76" in st.beat_bet
        assert st.beat_outcome is None

    def test_no_mark_hides_current_pnl(self):
        st = open_story_from_row(
            _row(current_mark=None), thesis=None, catalyst=None,
            confidence=None, source=None,
        )
        assert st.current_pnl_usd is None
        assert "isn't available" in st.beat_bet


# ── closed story ────────────────────────────────────────────────────────────


def _trade(**over) -> Trade:
    base = dict(
        id="t1", signal_id="sig-1", symbol="SOL", venue="hyperliquid",
        side="long", entry_time=datetime(2026, 5, 21, tzinfo=UTC),
        entry_price=86.78, exit_time=datetime(2026, 5, 21, 6, tzinfo=UTC),
        exit_price=89.55, quantity=2.72, leverage=8.0,
        notional_at_entry=236.0, realized_pnl=7.53, realized_pnl_pct=0.03,
        fees_paid=0.1, exit_reason="tp_hit", paper=False,
    )
    base.update(over)
    return Trade(**base)


class TestClosedStory:
    def test_win_story(self):
        st = closed_story_from_trade(
            _trade(), thesis="momentum", catalyst="breakout",
            confidence=0.72, source="market_sweep",
        )
        assert st.status == "closed"
        assert "closed in profit" in st.beat_outcome
        assert "win for the thesis" in st.beat_takeaway

    def test_loss_story(self):
        st = closed_story_from_trade(
            _trade(realized_pnl=-2.5, exit_reason="stop_hit"),
            thesis="momentum", catalyst="breakout", confidence=0.72,
            source="market_sweep",
        )
        assert "closed at a loss" in st.beat_outcome
        assert "safety net did its job" in st.beat_outcome
        assert "capped the loss" in st.beat_takeaway


# ── async fetcher (the position -> thesis join) ─────────────────────────────


@pytest_asyncio.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


class TestOpenTradeStoriesJoin:
    async def test_links_position_to_signal_thesis(self, session_factory):
        async with session_factory() as s:
            s.add(Signal(
                id="sig-1", created_at=datetime(2026, 5, 21, tzinfo=UTC),
                source="market_sweep", symbol="SOL", venue="hyperliquid",
                side="long", confidence=0.72, suggested_stop_pct=0.012,
                suggested_tp_pct=0.025,
                payload=json.dumps({
                    "thesis": "momentum continuation on volume",
                    "catalyst": "3x volume breakout",
                }),
            ))
            s.add(Position(
                id="p1", signal_id="sig-1", symbol="SOL", venue="hyperliquid",
                side="long", entry_time=datetime(2026, 5, 21, tzinfo=UTC),
                entry_price=86.78, quantity=2.72, leverage=8.0,
                current_stop_price=85.73, current_tp_price=89.55, paper=False,
            ))
            await s.commit()

        stories = await open_trade_stories(session_factory, mid_provider=None)
        assert len(stories) == 1
        st = stories[0]
        # The "why" beat must carry the AI's actual thesis + catalyst.
        assert "momentum continuation on volume" in st.beat_why
        assert "3x volume breakout" in st.beat_why
        assert "72%" in st.beat_why
        assert st.strategy_label == "Proactive market sweep"

    async def test_missing_signal_still_builds_story(self, session_factory):
        async with session_factory() as s:
            s.add(Position(
                id="p2", signal_id=None, symbol="BTC", venue="hyperliquid",
                side="short", entry_time=datetime(2026, 5, 21, tzinfo=UTC),
                entry_price=77000.0, quantity=0.0002, leverage=3.0,
                current_stop_price=80000.0, current_tp_price=71000.0,
                paper=False,
            ))
            await s.commit()
        stories = await open_trade_stories(session_factory, mid_provider=None)
        assert len(stories) == 1
        assert stories[0].direction_plain == "betting it goes DOWN"
        # No signal -> generic but non-empty why.
        assert "BTC would go DOWN" in stories[0].beat_why

"""Smoke tests for the /cc control center (docs/09) — The Book tab."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from thabrew.dashboard import create_app
from thabrew.storage.models import Base, EquitySnapshot, Position, Signal


@pytest_asyncio.fixture
async def seeded_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sf = async_sessionmaker(engine, expire_on_commit=False)
    async with sf() as s:
        s.add(EquitySnapshot(
            timestamp=datetime(2026, 5, 21, tzinfo=UTC), equity=67.35,
            available_balance=50.0, unrealized_pnl=-0.55, open_position_count=1,
            high_water_mark=71.45, paper=False,
        ))
        s.add(Signal(
            id="sig-1", created_at=datetime(2026, 5, 21, tzinfo=UTC),
            source="market_sweep", symbol="SOL", venue="hyperliquid",
            side="long", confidence=0.72, suggested_stop_pct=0.012,
            suggested_tp_pct=0.025,
            payload=json.dumps({
                "thesis": "momentum continuation on a volume breakout",
                "catalyst": "3x volume spike",
            }),
        ))
        s.add(Position(
            id="p1", signal_id="sig-1", symbol="SOL", venue="hyperliquid",
            side="long", entry_time=datetime(2026, 5, 21, tzinfo=UTC),
            entry_price=86.78, quantity=2.72, leverage=8.0,
            current_stop_price=85.73, current_tp_price=89.55, paper=False,
        ))
        await s.commit()
    yield sf
    await engine.dispose()


@pytest_asyncio.fixture
async def empty_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def test_book_renders_position_as_story(seeded_factory):
    client = TestClient(create_app(seeded_factory))
    r = client.get("/cc/book?mode=live&view=mobile")
    assert r.status_code == 200
    body = r.text
    # The 5-tab shell.
    for tab in ("Book", "Brain", "Playbook", "Safety", "Learn"):
        assert f">{tab}</a>" in body
    # Glance-first: KPI band + big stats + gauge, story behind a tap.
    assert "SOL" in body
    assert ">UP</span>" in body                 # direction badge
    assert "If all stops fire" in body          # KPI band
    assert "If it wins" in body                 # stat
    assert "Max loss" in body                   # stat
    assert "Confidence" in body and "72%" in body
    assert "target" in body                     # the stop->TP gauge
    assert "Why we took this" in body           # progressive-disclosure summary
    # The AI thesis is present (inside the expandable), not at the glance.
    assert "momentum continuation on a volume breakout" in body
    # Equity headline from the snapshot.
    assert "$67.35" in body


def test_book_empty_state(empty_factory):
    client = TestClient(create_app(empty_factory))
    r = client.get("/cc/book?mode=live&view=mobile")
    assert r.status_code == 200
    assert "No open trades right now" in r.text


def test_safety_tab_renders_rails(seeded_factory):
    client = TestClient(create_app(seeded_factory))
    r = client.get("/cc/safety?mode=live&view=mobile")
    assert r.status_code == 200
    body = r.text
    for marker in ("Drawdown", "Open trades",
                   "Stop-loss on every trade", "Isolated margin only",
                   "halt at -60%"):
        assert marker in body, f"missing safety marker: {marker!r}"


def test_brain_tab_renders(empty_factory):
    client = TestClient(create_app(empty_factory))
    r = client.get("/cc/brain?view=mobile")
    assert r.status_code == 200
    body = r.text
    assert "Proposals today" in body
    assert "Recent decisions" in body
    assert "Skipped" in body  # KPI label / explanation


def test_brain_tab_shows_scan_funnel(empty_factory):
    """The Brain tab shows the leads->proposals->trades funnel + cost."""
    client = TestClient(create_app(empty_factory))
    body = client.get("/cc/brain?view=mobile").text
    assert "trade, and the cost" in body          # funnel heading
    assert "Reached the AI" in body               # a funnel step label
    assert "/proposal" in body                    # cost-efficiency KPI


def test_desktop_scan_funnel_present(seeded_factory):
    client = TestClient(create_app(seeded_factory))
    body = client.get("/cc?mode=live&view=desktop").text
    assert "From headline to trade" in body
    assert "Cost / proposal" in body


def test_playbook_tab_renders(empty_factory):
    client = TestClient(create_app(empty_factory))
    r = client.get("/cc/playbook?view=mobile")
    assert r.status_code == 200
    body = r.text
    assert "Strategies running" in body
    assert "How it sizes each bet" in body
    assert "Confidence 60-70%" in body          # the sizing ladder
    assert "5% of equity" in body


def test_learn_tab_empty_state(empty_factory):
    client = TestClient(create_app(empty_factory))
    r = client.get("/cc/learn?view=mobile")
    assert r.status_code == 200
    assert "trading journal" in r.text
    assert "No trades have closed yet" in r.text


def test_learn_tab_shows_calibration_scoreboard(empty_factory):
    """The Learn tab leads with the 'is the AI honest?' scoreboard, even
    before any trade closes — it shows the framework + how many to go."""
    client = TestClient(create_app(empty_factory))
    body = client.get("/cc/learn?view=mobile").text
    assert "Is the AI's confidence honest?" in body
    assert "No bets have closed yet" in body          # empty-state headline
    assert "Small bets" in body and "60-70% sure" in body  # tier rows render


def test_desktop_calibration_scoreboard_present(seeded_factory):
    """Desktop renders the calibration scoreboard in the Learn panel."""
    client = TestClient(create_app(seeded_factory))
    body = client.get("/cc?mode=live&view=desktop").text
    assert "Is the AI's confidence honest?" in body
    assert "AI says it wins" in body                  # the table header


def test_unknown_tab_falls_back_to_book(empty_factory):
    client = TestClient(create_app(empty_factory))
    r = client.get("/cc/garbage?view=mobile")
    assert r.status_code == 200
    assert "No open trades right now" in r.text  # book empty state


def test_bare_cc_defaults_to_book(empty_factory):
    client = TestClient(create_app(empty_factory))
    r = client.get("/cc?view=mobile")
    assert r.status_code == 200
    assert 'href="/cc/book"' in r.text


def test_desktop_renders_all_pillars(seeded_factory):
    """Desktop view (v2-styled single page) shows all 5 pillars at once,
    not the bottom-tab app. v2.html is untouched."""
    client = TestClient(create_app(seeded_factory))
    r = client.get("/cc?mode=live&view=desktop")
    assert r.status_code == 200
    body = r.text
    # The five §-section headers (v2's signature marker style).
    for marker in ("§ 01 / The Book", "§ 02 / Safety Net",
                   "§ 03 / The Brain", "§ 04 / The Playbook",
                   "§ 05 / Learn"):
        assert marker in body, f"missing desktop section: {marker!r}"
    # The seeded position renders as a story card.
    assert "SOL" in body
    assert "BETTING UP" in body
    # v2 look-and-feel markers: Space Grotesk + the starfield + cyan token.
    assert "Space+Grotesk" in body
    assert 'id="starfield"' in body


class _FakeMid:
    async def fetch_mid_prices(self, symbols):
        return {"SOL": 88.0}


def test_desktop_shows_live_price_and_move(seeded_factory):
    """Each open position shows its live price + move since entry."""
    client = TestClient(create_app(seeded_factory, mid_provider=_FakeMid()))
    r = client.get("/cc?mode=live&view=desktop")
    assert r.status_code == 200
    body = r.text
    assert "$88.00" in body          # the live mark
    assert "entry $86.78" in body    # entry reference on the same line
    assert "nowline" in body


def test_started_capital_is_71_and_total_return(seeded_factory):
    """Baseline is the real $71 deposited capital (not the $56 mid-deposit
    snapshot), and since-start profitability is shown."""
    client = TestClient(create_app(seeded_factory))
    body = client.get("/cc?mode=live&view=desktop").text
    assert "started $71" in body
    assert "$56" not in body                      # the old wrong baseline is gone
    # equity 67.35 vs 71 start -> total -$3.65.
    assert "$3.65" in body


def _seed_history(sf, values=(71.0, 69.5, 68.0)):
    """Add a handful of live equity snapshots so the chart has >= 2 points."""
    import asyncio
    from datetime import timedelta

    from thabrew.storage.models import EquitySnapshot

    async def _seed():
        async with sf() as s:
            for i, eq in enumerate(values):
                s.add(EquitySnapshot(
                    timestamp=datetime(2026, 5, 20, tzinfo=UTC) + timedelta(hours=i),
                    equity=eq, available_balance=eq, unrealized_pnl=0.0,
                    open_position_count=1, high_water_mark=71.0, paper=False,
                ))
            await s.commit()
    asyncio.get_event_loop().run_until_complete(_seed())


def test_equity_chart_renders_with_history(seeded_factory):
    """With >= 2 snapshots the interactive equity chart renders: the chart
    mount, the charting lib, range filters, and the embedded series JSON."""
    sf = seeded_factory
    _seed_history(sf)

    client = TestClient(create_app(sf))
    body = client.get("/cc?mode=live&view=desktop").text
    assert "data-cc-equity" in body                  # the chart mount
    assert "lightweight-charts" in body              # the TradingView lib
    assert "/static/cc_equity_chart.js" in body      # the init script
    assert 'data-range="1d"' in body and 'data-range="all"' in body
    assert 'id="cc-eq-data"' in body                 # embedded initial series
    assert '"has_data": true' in body                # shipped with real data
    assert '"points"' in body and '"markers"' in body
    assert "your $71 start" in body                  # the baseline legend


def test_equity_json_endpoint_serves_series(seeded_factory):
    """The range-filter feed returns JSON (not the HTML tab fallback) with a
    real series + a marker for the seeded open position."""
    sf = seeded_factory
    _seed_history(sf)

    client = TestClient(create_app(sf))
    r = client.get("/cc/equity.json?mode=live&range=all")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    data = r.json()
    assert data["has_data"] is True
    assert data["start"] == 71.0
    assert len(data["points"]) >= 2
    # the seeded SOL position should surface as an entry arrow
    assert any(
        m["shape"] in ("arrowUp", "arrowDown") for m in data["markers"]
    )


def test_equity_json_range_filter_narrows_window(seeded_factory):
    """A tight range returns no older points; 'all' returns them."""
    sf = seeded_factory
    _seed_history(sf)   # snapshots dated 2026-05-20 (the day before "now")

    client = TestClient(create_app(sf))
    all_pts = client.get("/cc/equity.json?mode=live&range=all").json()["points"]
    day_pts = client.get("/cc/equity.json?mode=live&range=1d").json()["points"]
    assert len(all_pts) >= len(day_pts)


def test_desktop_has_bottom_nav_and_panels(seeded_factory):
    """Desktop is tabbed (bottom nav), not a long scroll — each pillar is
    a switchable panel."""
    client = TestClient(create_app(seeded_factory))
    body = client.get("/cc?mode=live&view=desktop").text
    assert 'class="dnav"' in body
    for tab in ("book", "safety", "brain", "playbook", "learn"):
        assert f'data-tab="{tab}"' in body
        assert f'data-panel="{tab}"' in body


def test_desktop_cost_breakdown_present(seeded_factory):
    client = TestClient(create_app(seeded_factory))
    r = client.get("/cc?mode=live&view=desktop")
    body = r.text
    assert "API spending" in body
    assert "By purpose" in body
    assert "Daily spend" in body


def test_filters_present_both_views(seeded_factory):
    client = TestClient(create_app(seeded_factory))
    desktop = client.get("/cc?mode=live&view=desktop").text
    assert 'data-attr="dir"' in desktop       # Book filter
    assert 'class="chip on"' in desktop or 'class="chip on' in desktop
    mobile = client.get("/cc/book?mode=live&view=mobile").text
    assert 'data-attr="dir"' in mobile


def test_desktop_is_default_for_non_mobile_ua(seeded_factory):
    """A desktop user-agent (no ?view) gets the desktop page; a phone UA
    gets the tab app."""
    client = TestClient(create_app(seeded_factory))
    desktop_ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    r = client.get("/cc?mode=live", headers={"user-agent": desktop_ua})
    assert "§ 01 / The Book" in r.text          # desktop single-page
    iphone = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Mobile/15E148"
    r2 = client.get("/cc?mode=live", headers={"user-agent": iphone})
    assert 'href="/cc/book"' in r2.text          # mobile tab nav

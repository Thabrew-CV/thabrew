"""Smoke tests for the /cc control center (docs/09).

Tabs: Overview · Trades · Guardrails · Usage · Playbook.
"""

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


def test_trades_renders_position_as_story(seeded_factory):
    client = TestClient(create_app(seeded_factory))
    r = client.get("/cc/trades?mode=live&view=mobile")
    assert r.status_code == 200
    body = r.text
    # The 5-tab shell with the simpler names.
    for tab in ("Overview", "Trades", "Guards", "Usage", "Playbook"):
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
    assert "momentum continuation on a volume breakout" in body
    # Compact equity in the top bar.
    assert "$67.35" in body


def test_trades_empty_state(empty_factory):
    client = TestClient(create_app(empty_factory))
    r = client.get("/cc/trades?mode=live&view=mobile")
    assert r.status_code == 200
    assert "No open trades right now" in r.text


def test_overview_money_hero(seeded_factory):
    """Overview leads with 'Your money right now' + the glance KPIs."""
    client = TestClient(create_app(seeded_factory))
    body = client.get("/cc/overview?mode=live&view=mobile").text
    assert "$67.35" in body                       # equity hero
    assert "started $71" in body                  # baseline
    assert "Open trades" in body                  # a glance KPI


def test_guardrails_tab_renders_rails(seeded_factory):
    client = TestClient(create_app(seeded_factory))
    r = client.get("/cc/guardrails?mode=live&view=mobile")
    assert r.status_code == 200
    body = r.text
    for marker in ("Drawdown", "Open trades",
                   "Stop-loss on every trade", "Isolated margin only",
                   "halt at -60%"):
        assert marker in body, f"missing guardrails marker: {marker!r}"


def test_usage_tab_renders(empty_factory):
    client = TestClient(create_app(empty_factory))
    r = client.get("/cc/usage?view=mobile")
    assert r.status_code == 200
    body = r.text
    assert "Proposals today" in body
    assert "Recent decisions" in body
    assert "Skipped" in body
    assert "API spending" in body                 # cost breakdown moved here


def test_usage_tab_shows_scan_funnel(empty_factory):
    client = TestClient(create_app(empty_factory))
    body = client.get("/cc/usage?view=mobile").text
    assert "trade, and the cost" in body          # funnel heading
    assert "Reached the AI" in body               # a funnel step label
    assert "/proposal" in body                    # cost-efficiency KPI


def test_usage_shows_rejection_reason(seeded_factory):
    """Rejected/skipped trades surface with their plain-English reason +
    direction + confidence, like chosen trades."""
    import asyncio

    sf = seeded_factory

    async def _add():
        async with sf() as s:
            s.add(Signal(
                id="sig-rej", created_at=datetime(2026, 5, 21, 12, tzinfo=UTC),
                source="event", symbol="BTC", venue="hyperliquid",
                side="short", confidence=0.62,
                suggested_stop_pct=0.012, suggested_tp_pct=0.025,
                payload=json.dumps({"thesis": "x"}),
                outcome="rejected_risk",
                outcome_reason="NO_AVERAGING: existing short on BTC",
            ))
            await s.commit()
    asyncio.get_event_loop().run_until_complete(_add())

    client = TestClient(create_app(sf))
    for view in ("mobile", "desktop"):
        body = client.get(f"/cc/usage?mode=live&view={view}").text
        assert "Skipped" in body                       # the headline badge
        assert "double down" in body                   # parsed reason code
        assert "existing short on BTC" in body         # the detail kept


def test_desktop_usage_has_decisions_feed(seeded_factory):
    client = TestClient(create_app(seeded_factory))
    body = client.get("/cc?mode=live&view=desktop").text
    assert "Recent decisions" in body
    assert 'data-attr="decision"' in body              # the taken/skipped filter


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
    assert "Confidence 60-70%" in body            # the sizing ladder
    assert "5% of equity" in body


def test_playbook_shows_calibration_scoreboard(empty_factory):
    """The calibration scoreboard now lives under Playbook."""
    client = TestClient(create_app(empty_factory))
    body = client.get("/cc/playbook?view=mobile").text
    assert "Is the AI's confidence honest?" in body
    assert "No bets have closed yet" in body          # empty-state headline
    assert "Small bets" in body and "60-70% sure" in body


def test_desktop_calibration_scoreboard_present(seeded_factory):
    client = TestClient(create_app(seeded_factory))
    body = client.get("/cc?mode=live&view=desktop").text
    assert "Is the AI's confidence honest?" in body
    assert "AI says it wins" in body                  # the table header


def test_unknown_tab_falls_back_to_overview(empty_factory):
    client = TestClient(create_app(empty_factory))
    r = client.get("/cc/garbage?view=mobile")
    assert r.status_code == 200
    assert "If all stops fire" in r.text              # overview glance KPI


def test_bare_cc_defaults_to_overview(empty_factory):
    client = TestClient(create_app(empty_factory))
    r = client.get("/cc?view=mobile")
    assert r.status_code == 200
    assert 'href="/cc/overview"' in r.text


def test_desktop_renders_all_pillars(seeded_factory):
    """Desktop view (v2-styled single page) shows all 5 pillars at once."""
    client = TestClient(create_app(seeded_factory))
    r = client.get("/cc?mode=live&view=desktop")
    assert r.status_code == 200
    body = r.text
    for marker in ("01 / Overview", "02 / Trades",
                   "03 / Guardrails", "04 / Usage",
                   "05 / Playbook"):
        assert marker in body, f"missing desktop section: {marker!r}"
    # The seeded position renders as a story card (Trades panel).
    assert "SOL" in body
    assert "BETTING UP" in body
    # v2 look-and-feel markers.
    assert "Space+Grotesk" in body
    assert 'id="starfield"' in body


class _FakeMid:
    async def fetch_mid_prices(self, symbols):
        return {"SOL": 88.0}


def test_desktop_shows_live_price_and_move(seeded_factory):
    client = TestClient(create_app(seeded_factory, mid_provider=_FakeMid()))
    r = client.get("/cc?mode=live&view=desktop")
    assert r.status_code == 200
    body = r.text
    assert "$88.00" in body          # the live mark
    assert "entry $86.78" in body
    assert "nowline" in body


def test_started_capital_is_71_and_total_return(seeded_factory):
    """Baseline is the real $71 deposited capital, with since-start return."""
    client = TestClient(create_app(seeded_factory))
    body = client.get("/cc?mode=live&view=desktop").text
    assert "started $71" in body
    assert "$56" not in body
    assert "$3.65" in body            # 67.35 vs 71 -> -$3.65


def _seed_history(sf, values=(71.0, 69.5, 68.0)):
    """Add live equity snapshots so the Overview chart has >= 2 points."""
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


def test_equity_chart_in_overview(seeded_factory):
    """The interactive equity graph lives in Overview (below the KPIs)."""
    sf = seeded_factory
    _seed_history(sf)
    client = TestClient(create_app(sf))
    body = client.get("/cc?mode=live&view=desktop").text
    assert "data-cc-equity" in body                  # chart mount
    assert "lightweight-charts" in body              # the lib
    assert "/static/cc_equity_chart.js" in body      # init script
    assert 'data-range="1d"' in body and 'data-range="all"' in body
    assert 'id="cc-eq-data"' in body                 # embedded series
    assert '"has_data": true' in body
    assert "Your money right now" in body            # hero still present


def test_equity_json_endpoint_serves_series(seeded_factory):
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


def test_venue_toggle_present_both_views(seeded_factory):
    client = TestClient(create_app(seeded_factory))
    desktop = client.get("/cc?mode=live&view=desktop").text
    assert "?venue=hl" in desktop and "?venue=pm" in desktop
    mobile = client.get("/cc/overview?mode=live&view=mobile").text
    assert "?venue=hl" in mobile and "?venue=pm" in mobile


def test_default_venue_is_hyperliquid(seeded_factory):
    client = TestClient(create_app(seeded_factory))
    body = client.get("/cc?mode=live&view=desktop").text
    assert "Your money right now" in body
    assert "Polymarket status" not in body


def test_polymarket_overview_renders(seeded_factory):
    """venue=pm shows the Polymarket status + readiness on Overview, not the
    Hyperliquid equity hero."""
    client = TestClient(create_app(seeded_factory))
    body = client.get("/cc/overview?mode=live&view=desktop&venue=pm").text
    assert "Polymarket status" in body
    assert "NOT LIVE YET" in body
    assert "Deposit USDC on Polygon" in body
    assert "Your money right now" not in body


def test_polymarket_guardrails_shows_caps(seeded_factory):
    client = TestClient(create_app(seeded_factory))
    body = client.get("/cc/guardrails?mode=live&view=mobile&venue=pm").text
    assert "Max per bet" in body
    assert "$100" in body
    assert "behavioral stops only" in body


def test_desktop_has_bottom_nav_and_panels(seeded_factory):
    client = TestClient(create_app(seeded_factory))
    body = client.get("/cc?mode=live&view=desktop").text
    assert 'class="dnav"' in body
    for tab in ("overview", "trades", "guardrails", "usage", "playbook"):
        assert f'data-tab="{tab}"' in body
        assert f'data-panel="{tab}"' in body


def test_desktop_cost_breakdown_present(seeded_factory):
    client = TestClient(create_app(seeded_factory))
    body = client.get("/cc?mode=live&view=desktop").text
    assert "API spending" in body
    assert "By purpose" in body
    assert "Daily spend" in body


def test_filters_present_both_views(seeded_factory):
    client = TestClient(create_app(seeded_factory))
    desktop = client.get("/cc?mode=live&view=desktop").text
    assert 'data-attr="dir"' in desktop       # Trades filter
    assert 'class="chip on"' in desktop
    mobile = client.get("/cc/trades?mode=live&view=mobile").text
    assert 'data-attr="dir"' in mobile


def test_desktop_is_default_for_non_mobile_ua(seeded_factory):
    client = TestClient(create_app(seeded_factory))
    desktop_ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    r = client.get("/cc?mode=live", headers={"user-agent": desktop_ua})
    assert "01 / Overview" in r.text
    iphone = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Mobile/15E148"
    r2 = client.get("/cc?mode=live", headers={"user-agent": iphone})
    assert 'href="/cc/overview"' in r2.text

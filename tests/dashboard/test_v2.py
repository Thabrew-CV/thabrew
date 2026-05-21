"""Tests for the Phase 7.6e v2 dashboard.

Two layers:
  1. Pure unit tests for ``whats_at_risk`` — math only, no DB.
  2. Smoke test: /v2 renders 200 against an empty session factory and
     contains the key page-scaffolding markers. Confirms wiring is
     intact without requiring a full DB seed.

v1 dashboard tests remain in test_dashboard.py untouched.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from thabrew.dashboard import create_app
from thabrew.dashboard.queries import OpenPositionRow
from thabrew.dashboard.queries_v2 import whats_at_risk
from thabrew.storage.models import Base

# ── Pure unit tests for whats_at_risk ──────────────────────────────────────

def _pos(side: str, entry: float, stop: float, tp: float, qty: float) -> OpenPositionRow:
    """Helper — only the fields whats_at_risk reads need to be real."""
    return OpenPositionRow(
        position_id="p", venue="hyperliquid", symbol="BTC", side=side,
        quantity=qty, entry_price=entry, current_mark=entry,
        unrealized_pnl_usd=0.0, unrealized_pnl_pct=0.0,
        stop_price=stop, tp_price=tp,
        stop_distance_pct=0.0, tp_distance_pct=0.0,
        age_seconds=0.0, leverage=1.0, paper=True,
    )


def test_whats_at_risk_empty_book() -> None:
    r = whats_at_risk([])
    assert r.worst_case_usd == 0
    assert r.best_case_usd == 0
    assert r.position_count == 0


def test_whats_at_risk_single_long() -> None:
    # long 1 BTC @ $100; stop $90; TP $120 → worst -$10, best +$20.
    r = whats_at_risk([_pos("long", entry=100.0, stop=90.0, tp=120.0, qty=1.0)])
    assert r.worst_case_usd == pytest.approx(-10.0, abs=1e-6)
    assert r.best_case_usd == pytest.approx(20.0, abs=1e-6)
    assert r.position_count == 1


def test_whats_at_risk_single_short() -> None:
    # short 1 BTC @ $100; stop $110; TP $80 → worst -$10, best +$20.
    r = whats_at_risk([_pos("short", entry=100.0, stop=110.0, tp=80.0, qty=1.0)])
    assert r.worst_case_usd == pytest.approx(-10.0, abs=1e-6)
    assert r.best_case_usd == pytest.approx(20.0, abs=1e-6)


def test_whats_at_risk_mixed_book_sums() -> None:
    # Long: worst -$5, best +$10. Short: worst -$3, best +$6.
    # Total: worst -$8, best +$16.
    r = whats_at_risk([
        _pos("long",  entry=100.0, stop=95.0, tp=110.0, qty=1.0),
        _pos("short", entry=100.0, stop=103.0, tp=94.0, qty=1.0),
    ])
    assert r.worst_case_usd == pytest.approx(-8.0, abs=1e-6)
    assert r.best_case_usd == pytest.approx(16.0, abs=1e-6)
    assert r.position_count == 2


# ── /v2 smoke test against an empty session factory ────────────────────────

@pytest_asyncio.fixture
async def empty_session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Fresh in-memory SQLite with the schema but zero rows. Confirms
    /v2 handles cold-boot data gracefully."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    yield session_factory
    await engine.dispose()


def test_v2_default_renders_against_empty_db(empty_session_factory) -> None:
    """v2 (single-dashboard era) must render 200 with the Jarvis hero,
    cyan accent, live-mode body, and all sections present."""
    app = create_app(empty_session_factory)
    client = TestClient(app)
    r = client.get("/v2")
    assert r.status_code == 200
    for marker in (
        "Thabrew",
        "operator console · v2",
        "Overview",
        "jarvis-ring",                  # radial hero rendered
        "live · mainnet",               # single mode badge replacing toggle
        "phase 9 unlock",               # under-ring subtitle
        "at risk if stops fire",        # right satellite
        "Research collectors",
        "Events",
    ):
        assert marker in r.text, f"missing marker: {marker!r}"
    # Paper bot retired; toggle removed.
    assert 'href="http://127.0.0.1:8081/v2"' not in r.text
    # Live theme override no longer applied to the real <html>; cyan
    # default reigns. (The string still appears inside a CSS doc
    # comment explaining the old override behavior — that's fine.)
    assert '<html lang="en" class="dark" data-theme="live">' not in r.text
    # Obsolete hardcoded placeholders must not appear.
    assert "gated · phase 9" not in r.text


def test_v2_live_mode_query_param_still_renders(empty_session_factory) -> None:
    """?mode=live is still accepted but should render the same live body
    (paper mode is also accepted but renders the same data since the
    DB filter is per-port now, not per-mode)."""
    app = create_app(empty_session_factory)
    client = TestClient(app)
    r = client.get("/v2?mode=live")
    assert r.status_code == 200
    for marker in (
        "live equity",                       # mode label
        "live · hyperliquid mainnet",        # live-mode sub-line
    ):
        assert marker in r.text, f"missing live marker: {marker!r}"
    assert "gated · phase 9" not in r.text


def test_v2_unknown_mode_falls_back_to_default(empty_session_factory) -> None:
    """Garbage in ?mode must not 500."""
    app = create_app(empty_session_factory)
    client = TestClient(app)
    r = client.get("/v2?mode=garbage")
    assert r.status_code == 200
    # Single-dashboard era: badge says "live · mainnet" regardless of mode param.
    assert "live · mainnet" in r.text


def test_v2_preserves_v1_routes(empty_session_factory) -> None:
    """Sanity: adding /v2 didn't break /, /live, /proposals, /equity."""
    app = create_app(empty_session_factory)
    client = TestClient(app)
    for path in ("/", "/live", "/proposals", "/equity"):
        r = client.get(path)
        assert r.status_code == 200, f"{path} returned {r.status_code}"


# ── Mobile template (bottom-tab app) ───────────────────────────────────────

def test_v2_mobile_renders_via_view_param(empty_session_factory) -> None:
    """?view=mobile serves the purpose-built mobile app with bottom-tab
    nav and NONE of the desktop heavy deps (no Tailwind CDN, Three.js,
    Lenis). Same context dict, different template."""
    app = create_app(empty_session_factory)
    client = TestClient(app)
    r = client.get("/v2?view=mobile")
    assert r.status_code == 200
    # Bottom-tab navigation present with all 5 tabs.
    assert "bottomnav" in r.text
    for tab in ("Home", "Trades", "Perf", "Risk", "System"):
        assert f">{tab}</span>" in r.text, f"missing nav tab: {tab}"
    # Heavy desktop deps must NOT be loaded on mobile.
    assert "cdn.tailwindcss.com" not in r.text
    assert "three.min.js" not in r.text
    assert "lenis" not in r.text.lower()
    # Inline SVG sparkline (no chart library).
    assert 'id="spark"' in r.text


def test_v2_mobile_detected_by_user_agent(empty_session_factory) -> None:
    """A phone User-Agent auto-routes to the mobile template; a desktop
    UA gets the desktop template."""
    app = create_app(empty_session_factory)
    client = TestClient(app)
    iphone = (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
    )
    r_mobile = client.get("/v2", headers={"user-agent": iphone})
    assert "bottomnav" in r_mobile.text
    assert "cdn.tailwindcss.com" not in r_mobile.text

    desktop = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    r_desktop = client.get("/v2", headers={"user-agent": desktop})
    assert "bottomnav" not in r_desktop.text
    assert "cdn.tailwindcss.com" in r_desktop.text


def test_v2_desktop_override_on_mobile_ua(empty_session_factory) -> None:
    """?view=desktop forces the desktop template even on a phone UA."""
    app = create_app(empty_session_factory)
    client = TestClient(app)
    iphone = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Mobile/15E148"
    r = client.get("/v2?view=desktop", headers={"user-agent": iphone})
    assert "bottomnav" not in r.text
    assert "cdn.tailwindcss.com" in r.text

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


def test_v2_paper_mode_renders_against_empty_db(empty_session_factory) -> None:
    """v2 default (paper mode) must render 200 with the Jarvis hero,
    toggle showing paper active, and all body sections present."""
    app = create_app(empty_session_factory)
    client = TestClient(app)
    r = client.get("/v2")
    assert r.status_code == 200
    for marker in (
        "Thabrew",
        "operator console · v2",
        "Overview",
        "jarvis-ring",                  # radial hero rendered
        "toggle-btn toggle-active-paper",          # toggle visibly on paper
        "paper equity",                 # center-ring label
        "phase 9 unlock",               # under-ring subtitle (uppercased via CSS)
        "at risk if stops fire",        # right satellite
        "Research collectors",
        "Events",
    ):
        assert marker in r.text, f"missing marker: {marker!r}"


def test_v2_live_mode_renders_real_state(empty_session_factory) -> None:
    """?mode=live flips the toggle and renders the live-mode body.

    Phase 9 unlocked: live mode now shows real equity from the database
    instead of a hardcoded $0 / "gated" placeholder. On an empty DB the
    equity reads $0.00 (no snapshots) but the body otherwise mirrors
    paper mode structure with the live theme + label."""
    app = create_app(empty_session_factory)
    client = TestClient(app)
    r = client.get("/v2?mode=live")
    assert r.status_code == 200
    for marker in (
        "toggle-btn toggle-active-live",
        "live equity",                       # mode label
        "live · hyperliquid mainnet",        # new live-mode sub-line
        'data-theme="live"',                 # html theme attribute
    ):
        assert marker in r.text, f"missing live marker: {marker!r}"
    # The old hardcoded "gated · phase 9" placeholder must NOT appear
    # — live mode is no longer gated at the template layer.
    assert "gated · phase 9" not in r.text


def test_v2_unknown_mode_falls_back_to_paper(empty_session_factory) -> None:
    """Garbage in ?mode must not 500 or render 'live' state."""
    app = create_app(empty_session_factory)
    client = TestClient(app)
    r = client.get("/v2?mode=garbage")
    assert r.status_code == 200
    assert "toggle-btn toggle-active-paper" in r.text
    assert "toggle-btn toggle-active-live" not in r.text


def test_v2_preserves_v1_routes(empty_session_factory) -> None:
    """Sanity: adding /v2 didn't break /, /live, /proposals, /equity."""
    app = create_app(empty_session_factory)
    client = TestClient(app)
    for path in ("/", "/live", "/proposals", "/equity"):
        r = client.get(path)
        assert r.status_code == 200, f"{path} returned {r.status_code}"

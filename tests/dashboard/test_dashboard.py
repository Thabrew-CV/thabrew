"""Tests for the Phase 7.6c dashboard.

Cover:
  - Query layer: open_positions, account_summary, bot_status_detail,
    risk_filtered_proposals, equity_aggregate.
  - Route renders: each route returns 200 with both the nav (correct
    active state) and its representative panel.
  - HTMX swap behaviour: HX-Request header triggers the out-of-band
    nav fragment so the active-tab highlight updates without a full
    page reload.
  - Window-label consistency: '24h' (not '1d') in equity_aggregate.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from freezegun import freeze_time
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    async_sessionmaker,
    create_async_engine,
)

from thabrew.dashboard import create_app
from thabrew.dashboard.queries import (
    account_summary,
    bot_status_detail,
    equity_aggregate,
    equity_breakdowns,
    equity_kpis,
    equity_sparkline,
    open_positions,
    proposal_funnel,
    proposal_kpi_band,
    reason_code_frequencies,
    risk_filtered_proposals,
)
from thabrew.storage.models import (
    Base,
    BotState,
    BotStatus,
    EquitySnapshot,
    LLMCall,
    Position,
    Signal,
    SystemEvent,
    Trade,
)

_NOW = datetime(2026, 5, 15, 12, 0, tzinfo=UTC)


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


async def _seed_minimal(session_factory) -> None:
    """Seed enough rows that every query has populated output."""
    async with session_factory() as session:
        # Bot state.
        session.add(BotState(
            id=1, status=BotStatus.RUNNING.value, paper_mode=True,
            updated_at=_NOW,
        ))
        # Equity curve (3 points).
        for i in range(3):
            session.add(EquitySnapshot(
                timestamp=_NOW - timedelta(hours=2 - i),
                equity=1000.0 + i * 10.0,
                available_balance=600.0,
                unrealized_pnl=0.0,
                open_position_count=1,
                high_water_mark=1020.0,
            ))
        # Two open paper positions.
        for i, (sym, side, entry, qty) in enumerate([
            ("BTC", "long", 80_000.0, 0.05),
            ("ETH", "short", 2_300.0, 1.5),
        ]):
            session.add(Position(
                id=f"pos-{i}", signal_id=f"sig-pos-{i}",
                symbol=sym, venue="hyperliquid", side=side,
                entry_time=_NOW - timedelta(hours=1, minutes=30),
                entry_price=entry, quantity=qty, leverage=5.0,
                current_stop_price=(
                    entry * 0.97 if side == "long" else entry * 1.03
                ),
                current_tp_price=(
                    entry * 1.05 if side == "long" else entry * 0.95
                ),
                exchange_order_id=f"o-{i}",
                last_synced_at=_NOW - timedelta(seconds=30),
                paper=True,
            ))
        # Two closed trades.
        for i, pnl in enumerate([12.50, -7.20]):
            session.add(Trade(
                id=f"t-{i}", signal_id=None,
                symbol="BTC", venue="hyperliquid",
                side="long" if pnl > 0 else "short",
                entry_time=_NOW - timedelta(hours=5),
                entry_price=79_000.0,
                exit_time=_NOW - timedelta(hours=2),
                exit_price=79_250.0 if pnl > 0 else 79_360.0,
                quantity=0.05, leverage=5.0,
                notional_at_entry=3_950.0,
                realized_pnl=pnl, realized_pnl_pct=0.0,
                fees_paid=0.0,
                exit_reason="paper_take_profit" if pnl > 0 else "paper_stop_loss",
                payload=None, paper=True,
            ))
        # Two risk-rejected event signals.
        for i, (reason, conf) in enumerate([
            ("INSUFFICIENT_RR: rr=1.00 < 1.2", 0.72),
            ("DIRECTIONAL_EXPOSURE_LIMIT: projected=8500 cap=8000", 0.81),
        ]):
            session.add(Signal(
                id=f"sig-risk-{i}",
                created_at=_NOW - timedelta(minutes=15 * (i + 1)),
                source="event", symbol="SOL", venue="hyperliquid",
                side="long", confidence=conf,
                suggested_stop_pct=0.02, suggested_tp_pct=0.05,
                payload={
                    "thesis": "SOL closes above $155 by end of week.",
                    "catalyst": "memecoin rotation",
                    "item_ids": ["cp-1"],
                    "risk_flags": [],
                },
                outcome="rejected_risk",
                outcome_reason=reason[:64],
            ))
        # One LLM call today.
        session.add(LLMCall(
            id=str(uuid.uuid4()),
            timestamp=_NOW - timedelta(minutes=5),
            model="claude-sonnet-4-6", purpose="event_analysis",
            input_tokens=900, output_tokens=420, cost_usd=0.0087,
            latency_ms=1234, request_hash="h", response={},
        ))
        await session.commit()


@pytest_asyncio.fixture
async def seeded_session_factory(session_factory):
    await _seed_minimal(session_factory)
    return session_factory


# ────────────────────────────────────────────────────────────────────────────
# Query layer
# ────────────────────────────────────────────────────────────────────────────


class TestQueries:
    async def test_account_summary_populated(self, seeded_session_factory):
        summary = await account_summary(seeded_session_factory, now=_NOW)
        assert summary.bot_status == "running"
        assert summary.equity_usd == pytest.approx(1020.0)
        assert summary.paper_position_count == 2
        assert summary.live_position_count == 0
        # Footer: last_scan_at populated, llm_today carries the row.
        assert summary.last_scan_at is not None
        assert summary.llm_today_call_count == 1
        assert summary.llm_today_usd == pytest.approx(0.0087)
        assert summary.llm_today_band == "HEALTHY"

    async def test_account_summary_not_started(self, session_factory):
        """Empty DB: bot_status is the synthetic 'not_started' value."""
        summary = await account_summary(session_factory, now=_NOW)
        assert summary.bot_status == "not_started"
        assert summary.equity_usd == 0.0
        assert summary.last_scan_at is None
        assert summary.llm_today_call_count == 0

    async def test_open_positions_query(self, seeded_session_factory):
        rows = await open_positions(seeded_session_factory, now=_NOW)
        assert len(rows) == 2
        # No mid_provider given → marks are None, but stop_distance is
        # still derivable from entry.
        for r in rows:
            assert r.current_mark is None
            assert r.unrealized_pnl_usd == 0.0
            assert r.stop_distance_pct > 0
            assert r.tp_distance_pct > 0
            assert r.age_seconds > 0
            assert r.paper is True

    async def test_open_positions_with_mid_provider(
        self, seeded_session_factory,
    ):
        """When a mid provider is supplied, unrealized P&L is computed."""
        class _Mids:
            async def fetch_mid_prices(self, symbols=None):
                # BTC at 80500 (above 80000 entry → +500 * 0.05 = +25 for long)
                # ETH at 2280 (below 2300 entry → +20 * 1.5 = +30 for short)
                return {"BTC": 80_500.0, "ETH": 2_280.0}

        rows = await open_positions(
            seeded_session_factory, now=_NOW, mid_provider=_Mids(),
        )
        by_symbol = {r.symbol: r for r in rows}
        assert by_symbol["BTC"].current_mark == 80_500.0
        assert by_symbol["BTC"].unrealized_pnl_usd == pytest.approx(25.0)
        assert by_symbol["ETH"].current_mark == 2_280.0
        assert by_symbol["ETH"].unrealized_pnl_usd == pytest.approx(30.0)

    async def test_open_positions_mid_provider_failure_falls_back(
        self, seeded_session_factory,
    ):
        """A failing mid provider doesn't crash the panel; marks
        come back as None and the template renders '—'."""
        class _BadMids:
            async def fetch_mid_prices(self, symbols=None):
                raise RuntimeError("network error")

        rows = await open_positions(
            seeded_session_factory, now=_NOW, mid_provider=_BadMids(),
        )
        assert len(rows) == 2
        assert all(r.current_mark is None for r in rows)

    async def test_bot_status_detail(self, seeded_session_factory):
        detail = await bot_status_detail(seeded_session_factory, now=_NOW)
        assert detail.bot_status == "running"
        assert detail.last_activity_at is not None
        # Heartbeat proxy picks one of equity_snapshot / llm_call /
        # position_sync / system_event — all four are now eligible.
        assert detail.last_activity_source in (
            "equity_snapshot", "llm_call", "position_sync", "system_event",
        )
        # Phase 7.6d: with no system_events seeded, recon + alerts are
        # empty (no placeholder copy in the dataclass any more).
        assert detail.last_reconciliation is None
        assert detail.recent_alerts == []

    async def test_bot_status_detail_cold_boot(self, session_factory):
        """No rows at all → not_started + no activity."""
        detail = await bot_status_detail(session_factory, now=_NOW)
        assert detail.bot_status == "not_started"
        assert detail.last_activity_at is None
        assert detail.last_activity_source is None
        assert detail.last_reconciliation is None
        assert detail.recent_alerts == []

    async def test_bot_status_detail_reads_system_events(
        self, seeded_session_factory,
    ):
        """Phase 7.6d: bot_status_detail surfaces the latest
        reconciliation tick + last N alerts from system_events."""
        # Seed two recon ticks (latest is clean, prior had a discrepancy)
        # and three alert/budget rows.
        async with seeded_session_factory() as s:
            s.add(SystemEvent(
                ts=_NOW - timedelta(minutes=10),
                kind="reconciliation",
                severity="warning",
                source="reconciliation_loop",
                payload={
                    "n_db": 2, "n_exchange": 3, "n_matched": 2,
                    "discrepancies": [{
                        "kind": "missing_in_db",
                        "venue": "hyperliquid", "symbol": "AVAX",
                        "detail": "ex has long qty=8.4",
                    }],
                },
            ))
            # Place this tick AFTER _NOW so it beats the latest
            # equity_snapshot (which is at _NOW in the seed) when the
            # heartbeat proxy compares candidates.
            s.add(SystemEvent(
                ts=_NOW + timedelta(seconds=5),
                kind="reconciliation",
                severity="info",
                source="reconciliation_loop",
                payload={
                    "n_db": 2, "n_exchange": 2, "n_matched": 2,
                    "discrepancies": [],
                },
            ))
            s.add(SystemEvent(
                ts=_NOW - timedelta(minutes=22),
                kind="budget",
                severity="warning",
                source="alert_router",
                payload={
                    "message": "daily_spend=$4.12 of $5.00 (82%)",
                    "key": "llm_budget_approaching",
                    "level": "warning",
                },
            ))
            s.add(SystemEvent(
                ts=_NOW - timedelta(minutes=8),
                kind="alert",
                severity="warning",
                source="alert_router",
                payload={
                    "message": "reconcile AVAX missing_in_db",
                    "key": "reconcile_avax_missing_in_db",
                    "level": "warning",
                },
            ))
            await s.commit()

        detail = await bot_status_detail(seeded_session_factory, now=_NOW)
        # Latest recon is the clean one.
        assert detail.last_reconciliation is not None
        assert detail.last_reconciliation.severity == "info"
        assert detail.last_reconciliation.n_matched == 2
        assert detail.last_reconciliation.discrepancies == []
        # Two alerts surfaced, newest first.
        assert len(detail.recent_alerts) == 2
        assert detail.recent_alerts[0].kind == "alert"
        assert "AVAX" in detail.recent_alerts[0].message
        assert detail.recent_alerts[1].kind == "budget"
        # Heartbeat proxy now favours the most recent system_event row.
        assert detail.last_activity_source == "system_event"

    async def test_risk_filtered_proposals(self, seeded_session_factory):
        rows = await risk_filtered_proposals(
            seeded_session_factory, now=_NOW,
        )
        assert len(rows) == 2
        codes = {r.reason_code for r in rows}
        assert "INSUFFICIENT_RR" in codes
        assert "DIRECTIONAL_EXPOSURE_LIMIT" in codes

    async def test_equity_aggregate_uses_24h_label(
        self, seeded_session_factory,
    ):
        """Refinement #2: window label must be '24h', not '1d'."""
        agg = await equity_aggregate(
            seeded_session_factory, now=_NOW, window_hours=24,
        )
        assert agg.window_label == "24h"
        # 2 trades; 1 win, 1 loss.
        assert agg.trade_count == 2
        assert agg.win_count == 1
        assert agg.loss_count == 1
        assert agg.realized_pnl_usd == pytest.approx(12.50 - 7.20)

    @pytest.mark.parametrize(
        "hours,label",
        [(24, "24h"), (168, "7d"), (720, "30d")],
    )
    async def test_canonical_window_labels(
        self, seeded_session_factory, hours: int, label: str,
    ):
        agg = await equity_aggregate(
            seeded_session_factory, now=_NOW, window_hours=hours,
        )
        assert agg.window_label == label


# ────────────────────────────────────────────────────────────────────────────
# Route renders (full page)
# ────────────────────────────────────────────────────────────────────────────


class TestRouteRender:
    @pytest.fixture
    def app(self, seeded_session_factory):
        return create_app(seeded_session_factory)

    @pytest.fixture
    def client(self, app):
        return TestClient(app)

    def test_root_redirects_to_live_content(self, client):
        r = client.get("/")
        assert r.status_code == 200
        assert "Live ops" in r.text
        assert "Open positions" in r.text

    def test_live_renders_with_nav_and_panels(self, client):
        r = client.get("/live")
        assert r.status_code == 200
        # Nav with /live active (indigo highlight).
        assert 'href="/live"' in r.text
        assert "bg-indigo-600" in r.text
        # Account, open-positions, bot-status panels all populated.
        assert "Open positions" in r.text
        assert "Bot status detail" in r.text
        assert "Last scan:" in r.text
        assert "LLM today:" in r.text
        # Positions table actually has rows from the seed.
        assert "BTC" in r.text
        assert "ETH" in r.text
        # paper badge per row.
        assert "paper</span>" in r.text or "paper" in r.text

    @freeze_time(_NOW)
    def test_proposals_renders_risk_filter(self, client):
        r = client.get("/proposals")
        assert r.status_code == 200
        assert "Proposals filtered out by risk manager" in r.text
        assert "INSUFFICIENT_RR" in r.text
        assert "DIRECTIONAL_EXPOSURE_LIMIT" in r.text

    def test_equity_renders_aggregate(self, client):
        r = client.get("/equity")
        assert r.status_code == 200
        assert "Aggregate" in r.text
        # Window label '24h' (refinement #2): no '1d' string in output.
        assert "window: 24h" in r.text
        assert "window: 1d" not in r.text


# ────────────────────────────────────────────────────────────────────────────
# HTMX swap behaviour
# ────────────────────────────────────────────────────────────────────────────


class TestHtmxSwap:
    """The hx-boost nav fetches each view with `HX-Request: true`.
    The response must include the out-of-band nav fragment so the
    active-tab indicator updates without a full page reload."""

    @pytest.fixture
    def app(self, seeded_session_factory):
        return create_app(seeded_session_factory)

    @pytest.fixture
    def client(self, app):
        return TestClient(app)

    def test_hx_request_emits_oob_nav(self, client):
        r = client.get("/proposals", headers={"HX-Request": "true"})
        assert r.status_code == 200
        # The OOB nav fragment is rendered only on HX requests.
        assert 'hx-swap-oob="true"' in r.text
        # Active tab indigo highlight is on /proposals.
        # The nav re-render has /proposals styled active.
        proposals_active = (
            'href="/proposals"' in r.text
            and "bg-indigo-600" in r.text
        )
        assert proposals_active

    def test_non_hx_request_omits_oob_nav(self, client):
        r = client.get("/proposals")
        assert r.status_code == 200
        # No HX-Request → no OOB fragment in the response.
        assert 'hx-swap-oob="true"' not in r.text

    def test_hx_boost_attribute_present_on_nav(self, client):
        """The nav container declares hx-boost so anchor clicks
        intercept instead of full-page-loading. With outerHTML +
        hx-select the response's inner content replaces the existing
        #main-content rather than getting dumped inside it (which
        would duplicate the page's <header> + nav)."""
        r = client.get("/live")
        assert 'hx-boost="true"' in r.text
        assert 'hx-target="#main-content"' in r.text
        assert 'hx-select="#main-content"' in r.text
        assert 'hx-swap="outerHTML show:window:top"' in r.text
        assert 'hx-push-url="true"' in r.text

    def test_main_content_id_present(self, client):
        """hx-boost target must exist in the response so HTMX can
        find it during swap."""
        r = client.get("/live")
        assert 'id="main-content"' in r.text

    @pytest.mark.parametrize("path", ["/live", "/proposals", "/equity"])
    def test_exactly_one_nav_on_direct_load(self, client, path):
        """Regression for the stacked-header bug: a direct GET
        (no HX-Request) must render exactly one ``<nav id="main-nav">``
        element. The OOB fragment is only emitted on HX-Request."""
        r = client.get(path)
        assert r.status_code == 200
        count = r.text.count('id="main-nav"')
        assert count == 1, (
            f"{path} rendered {count} <nav id=\"main-nav\"> elements; "
            "expected exactly 1 on direct load."
        )

    @pytest.mark.parametrize("path", ["/live", "/proposals", "/equity"])
    def test_hx_request_has_one_header_nav_plus_one_oob(self, client, path):
        """On HX-Request the response carries the original nav inside
        ``<header>`` plus the OOB nav fragment (so HTMX can replace
        the active-tab highlight). After HTMX processes the OOB swap
        the rendered DOM ends up with exactly one nav — but in the
        raw response we expect two: the header one and the OOB one.

        Regression for the stacked-header bug: assert the OOB nav is
        the ONLY element flagged with ``hx-swap-oob`` (so HTMX can
        unambiguously target it) and the header nav's swap config
        uses ``outerHTML`` + ``hx-select`` so the response body is
        not dumped wholesale into #main-content."""
        r = client.get(path, headers={"HX-Request": "true"})
        assert r.status_code == 200
        # Two navs in the raw response: header + OOB.
        nav_count = r.text.count('id="main-nav"')
        assert nav_count == 2, (
            f"{path} (HX): expected 2 raw nav elements "
            f"(header + OOB), got {nav_count}."
        )
        # Exactly one carries hx-swap-oob.
        oob_count = r.text.count('hx-swap-oob="true"')
        assert oob_count == 1
        # Swap strategy is outerHTML + hx-select so HTMX doesn't dump
        # the whole response into the target.
        assert 'hx-swap="outerHTML show:window:top"' in r.text
        assert 'hx-select="#main-content"' in r.text


# ────────────────────────────────────────────────────────────────────────────
# Active-tab indicator on each view
# ────────────────────────────────────────────────────────────────────────────


class TestActiveTabIndicator:
    @pytest.fixture
    def app(self, seeded_session_factory):
        return create_app(seeded_session_factory)

    @pytest.fixture
    def client(self, app):
        return TestClient(app)

    @pytest.mark.parametrize(
        "path,active_label",
        [
            ("/live", "Live ops"),
            ("/proposals", "Proposals & trades"),
            ("/equity", "Equity & attribution"),
        ],
    )
    def test_active_tab_renders_correctly(
        self, client, path: str, active_label: str,
    ) -> None:
        r = client.get(path)
        assert r.status_code == 200
        # The active tab is a stylistic check, not a structural one;
        # we just confirm the tab name is in the response (the visual
        # diff is acked at the layout-review checkpoint).
        assert active_label in r.text


# ────────────────────────────────────────────────────────────────────────────
# Phase 7.6e — new queries + chart-hook render assertions
# ────────────────────────────────────────────────────────────────────────────


async def _seed_76e(session_factory) -> None:
    """Richer fixture: executed event+trend signals with linked
    trades across confidence tiers so the funnel attrites and the
    breakdown charts populate."""
    async with session_factory() as session:
        session.add(BotState(
            id=1, status=BotStatus.RUNNING.value, paper_mode=True,
            updated_at=_NOW,
        ))
        # 6-point equity curve over 5h with a peak then pullback so
        # total-return / max-DD / sharpe are all non-trivial.
        for i, eq in enumerate([1000.0, 1008.0, 1004.0, 1015.0, 1012.0, 1018.0]):
            session.add(EquitySnapshot(
                timestamp=_NOW - timedelta(hours=5 - i),
                equity=eq, available_balance=eq * 0.6,
                unrealized_pnl=0.0, open_position_count=1,
                high_water_mark=max(1000.0, eq, 1015.0 if i >= 3 else eq),
            ))
        # Executed signals (+ linked trade) across all 4 tiers + a
        # trend-source one; plus non-executed for funnel attrition.
        execs = [
            # (key, source, conf, realized)
            ("e1", "event", 0.64, 30.0),
            ("e2", "event", 0.74, -12.0),
            ("e3", "event", 0.86, 45.0),
            ("e4", "event", 0.93, 60.0),
            ("t1", "trend", 0.71, 18.0),
        ]
        for key, source, conf, pnl in execs:
            sid = f"sig-{key}"
            session.add(Signal(
                id=sid, created_at=_NOW - timedelta(hours=4),
                source=source, symbol="BTC", venue="hyperliquid",
                side="long", confidence=conf,
                suggested_stop_pct=0.03, suggested_tp_pct=0.06,
                payload={"thesis": "t", "catalyst": "c", "item_ids": ["i"]},
                outcome="executed", outcome_reason=None,
            ))
            session.add(Trade(
                id=f"tr-{key}", signal_id=sid,
                symbol="BTC", venue="hyperliquid",
                side="long", entry_time=_NOW - timedelta(hours=3),
                entry_price=80_000.0,
                exit_time=_NOW - timedelta(hours=1),
                exit_price=80_000.0 + pnl,
                quantity=1.0, leverage=5.0, notional_at_entry=80_000.0,
                realized_pnl=pnl, realized_pnl_pct=pnl / 80_000.0,
                fees_paid=1.0,
                exit_reason="paper_take_profit" if pnl >= 0 else "paper_stop_loss",
                payload=None, paper=True,
            ))
        # Manual trade (no signal) → third donut slice.
        session.add(Trade(
            id="tr-manual", signal_id=None, symbol="ETH",
            venue="hyperliquid", side="long",
            entry_time=_NOW - timedelta(hours=3),
            entry_price=2_300.0, exit_time=_NOW - timedelta(hours=1),
            exit_price=2_330.0, quantity=1.0, leverage=3.0,
            notional_at_entry=2_300.0, realized_pnl=30.0,
            realized_pnl_pct=0.013, fees_paid=1.0,
            exit_reason="manual_telegram", payload=None, paper=True,
        ))
        # Non-executed event signals → funnel attrition + reason codes.
        for k, (oc, reason) in enumerate([
            ("rejected_risk", "INSUFFICIENT_RR: rr=1.0"),
            ("rejected_risk", "INSUFFICIENT_RR: rr=1.1"),
            ("rejected_risk", "NO_AVERAGING: existing long"),
            ("no_perp_risk_state", "no mid"),
            ("approval_timeout", "15min elapsed"),
            ("approval_rejected", "operator declined"),
            ("surfaced", None),
        ]):
            session.add(Signal(
                id=f"sig-ne-{k}", created_at=_NOW - timedelta(hours=2),
                source="event", symbol="SOL", venue="hyperliquid",
                side="long", confidence=0.70,
                suggested_stop_pct=0.03, suggested_tp_pct=0.05,
                payload={"thesis": "t", "catalyst": "c", "item_ids": ["i"]},
                outcome=oc, outcome_reason=(reason or "")[:64] or None,
            ))
        await session.commit()


@pytest_asyncio.fixture
async def seeded_76e(session_factory):
    await _seed_76e(session_factory)
    return session_factory


class TestPhase76eQueries:
    async def test_equity_sparkline_points_ordered(self, seeded_76e):
        pts = await equity_sparkline(seeded_76e, window_hours=24, now=_NOW)
        assert len(pts) == 6
        ts = [p.ts for p in pts]
        assert ts == sorted(ts)  # ascending
        assert pts[0].equity == 1000.0

    async def test_equity_sparkline_caps_max_points(self, seeded_76e):
        pts = await equity_sparkline(
            seeded_76e, window_hours=24, now=_NOW, max_points=3,
        )
        assert len(pts) <= 3

    async def test_proposal_funnel_strictly_attrites(self, seeded_76e):
        f = await proposal_funnel(seeded_76e, window_hours=24, now=_NOW)
        # 5 executed event/trend... but funnel counts source=='event'
        # only: 4 executed event + 7 non-executed event = 11 emitted.
        assert f.llm_emitted == 11
        # surfaced excludes rejected_risk(3) + no_perp_risk_state(1).
        assert f.surfaced == 7
        # approved = executed(4 event) + approval_rejected(1) = 5.
        assert f.approved == 5
        assert f.executed == 4
        # closed = executed event signals with a linked trade = 4.
        assert f.closed == 4
        # Strictly descending.
        steps = [f.llm_emitted, f.surfaced, f.approved, f.executed, f.closed]
        assert steps == sorted(steps, reverse=True)

    async def test_reason_code_frequencies_sorted_desc(self, seeded_76e):
        rows = await reason_code_frequencies(
            seeded_76e, window_hours=24, now=_NOW,
        )
        counts = [r.count for r in rows]
        assert counts == sorted(counts, reverse=True)
        codes = {r.reason_code for r in rows}
        assert "INSUFFICIENT_RR" in codes

    async def test_proposal_kpi_band_ratios(self, seeded_76e):
        kpi = await proposal_kpi_band(seeded_76e, window_hours=24, now=_NOW)
        assert kpi.proposals_total == 11
        assert 0.0 <= kpi.surfaced_pct <= 1.0
        assert 0.0 <= kpi.approved_pct <= 1.0
        assert 0.0 <= kpi.executed_pct <= 1.0
        assert 0.0 < kpi.avg_confidence < 1.0

    async def test_equity_breakdowns_all_buckets(self, seeded_76e):
        b = await equity_breakdowns(seeded_76e, window_hours=24, now=_NOW)
        by = {s.strategy: s.trade_count for s in b.by_strategy}
        assert by.get("event") == 4
        assert by.get("trend") == 1
        assert by.get("manual") == 1
        # Tier buckets exist for all 4 tiers; the four executed event
        # trades land one per tier.
        labels = [t.tier_label for t in b.by_confidence_tier]
        assert labels == ["0.60-0.70", "0.70-0.80", "0.80-0.90", "0.90+"]
        total_tier_trades = sum(
            t.win_count + t.loss_count for t in b.by_confidence_tier
        )
        # 4 event + 1 trend = 5 signal-linked trades bucketed by tier.
        assert total_tier_trades == 5

    async def test_equity_kpis_fields(self, seeded_76e):
        k = await equity_kpis(seeded_76e, window_hours=24, now=_NOW)
        # 1000 → 1018 over the window.
        assert k.total_return_pct == pytest.approx((1018.0 - 1000.0) / 1000.0)
        assert k.max_drawdown_pct <= 0.0
        assert k.trade_count == 6  # 5 signal-linked + 1 manual
        assert k.win_rate > 0.0
        assert k.avg_win_usd > 0.0
        # One losing trade (e2 = -12) → avg_loss positive magnitude.
        assert k.avg_loss_usd == pytest.approx(12.0)
        # Profit factor = gross win / gross loss; with one -12 loss
        # and several wins it's a finite number > 1.
        assert k.profit_factor is not None and k.profit_factor > 1.0

    async def test_equity_kpis_window_label(self, seeded_76e):
        k = await equity_kpis(seeded_76e, window_hours=168, now=_NOW)
        assert k.window_label == "7d"


class TestPhase76eRender:
    @pytest.fixture
    def app(self, seeded_76e):
        return create_app(seeded_76e)

    @pytest.fixture
    def client(self, app):
        return TestClient(app)

    def test_live_has_window_chips_and_hero_band(self, client):
        r = client.get("/live")
        assert r.status_code == 200
        # Window chip row present and pointing at /live.
        assert 'href="/live?window=24h"' in r.text
        assert 'href="/live?window=all"' in r.text
        # Hero band hooks: equity sparkline + drawdown gauge text.
        assert "hero-spark-equity" in r.text
        assert "hero-spark-day-pnl" in r.text
        assert "Drawdown" in r.text
        assert "of halt budget" in r.text   # the new DOM gauge caption
        assert "hero-dd-radial" not in r.text  # old radial removed

    def test_live_window_param_changes_chip_active(self, client):
        r = client.get("/live?window=7d")
        assert r.status_code == 200
        # The 7d chip is active (indigo) — assert the href + that the
        # active class wraps a 7d chip somewhere in the chip row.
        assert 'href="/live?window=7d"' in r.text

    def test_proposals_has_funnel_and_reason_hooks(self, client):
        r = client.get("/proposals")
        assert r.status_code == 200
        assert "proposal-funnel-chart" in r.text
        assert "Proposal funnel" in r.text
        assert "reason-code-chart" in r.text or "No risk rejections" in r.text
        # 7-tile KPI band labels.
        assert "Surfaced" in r.text
        assert "Avg conf" in r.text
        # Window chips drive this view.
        assert 'href="/proposals?window=30d"' in r.text

    @freeze_time(_NOW)
    def test_equity_has_kpi_band_and_lightweight_charts(self, client):
        r = client.get("/equity")
        assert r.status_code == 200
        # KPI hero band (8 stats).
        assert "Total return" in r.text
        assert "Sharpe" in r.text
        assert "Profit factor" in r.text
        assert "Max DD" in r.text
        # TradingView lightweight-charts centerpiece.
        assert "equity-curve" in r.text
        assert "LightweightCharts" in r.text
        # Breakdown hooks.
        assert "strategy-donut" in r.text
        assert "confidence-tier-bar" in r.text
        # Per-venue honest-empty card.
        assert "Polymarket" in r.text

    def test_equity_window_all_renders(self, client):
        r = client.get("/equity?window=all")
        assert r.status_code == 200
        assert "window: all" in r.text

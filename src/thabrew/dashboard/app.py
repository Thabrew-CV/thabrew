"""FastAPI route table for the Phase 7.6 dashboard.

The app is read-only: every route returns rendered HTML driven by a
single per-panel query against the SQLite DB. No mutations, no
forms, no auth. Operator runs this as a separate process; the main
runtime's TaskGroup is untouched.

HTMX nav: each view route detects the `HX-Request` header and sets
`hx_request=True` in the template context. base.html uses that flag
to emit an out-of-band `<nav hx-swap-oob>` block so the header's
active-tab indicator updates on a tab swap. When `HX-Request` is
absent (direct hit / refresh / share-link), the full page renders
with the correct active state baked in.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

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
from thabrew.dashboard.queries_v2 import (
    event_log,
    paper_equity_sparkline,
    phase9_progress,
    right_now,
    strategy_attribution,
    trade_feed,
    whats_at_risk,
)

_HERE = Path(__file__).parent
_TEMPLATES_DIR = _HERE / "templates"
_STATIC_DIR = _HERE / "static"

# Phase 7.6e: canonical window labels map to hours (mirrors
# queries._canonical_window_label). Used by route handlers to
# normalise the `?window=` query param to the same vocabulary the
# query layer expects.
# v2 iter 4: operator is in Sri Lanka — every displayed timestamp gets
# converted to Asia/Colombo via the ``local`` Jinja filter (registered
# on the Jinja env in create_app). UTC stays canonical in the DB.
_LOCAL_TZ = ZoneInfo("Asia/Colombo")


def _local_time(dt: datetime | None, fmt: str = "%H:%M:%S") -> str:
    """Jinja filter: ``{{ ts | local }}`` → 'HH:MM:SS' in Asia/Colombo.
    Pass a format string for custom output: ``{{ ts | local('%Y-%m-%d') }}``.
    Returns '—' for None so empty-state copy stays readable.
    """
    if dt is None:
        return "—"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(_LOCAL_TZ).strftime(fmt)


# v2 iter 4: X API spend tracking is not yet wired (no current bot path
# consumes X). Renders as a placeholder budget remaining = $40 credit
# the operator already holds. Will become a real query when the X feed
# client lands (docs/07 Phase 7 step 7).
_X_API_DAILY_BUDGET_USD = 40.0


def _cc_resolve_mode_start(request: Request) -> tuple[str, bool, float]:
    """Shared by the control-center page + its equity-chart JSON feed:
    resolve the active mode (paper/live) and the operator's REAL deposited
    starting capital (configured), used as the chart's profitability
    baseline — not the earliest snapshot, which can be a mid-deposit partial.
    """
    env_default = (os.environ.get("DASHBOARD_MODE") or "live").lower()
    env_default = env_default if env_default in ("paper", "live") else "live"
    raw_mode = (request.query_params.get("mode") or env_default).lower()
    mode = raw_mode if raw_mode in ("paper", "live") else env_default
    paper = mode == "paper"
    try:
        from thabrew.config.settings import get_settings as _gs
        _cfg0 = _gs()
        start_equity = float(
            _cfg0.live_starting_capital_usd if not paper
            else _cfg0.paper_starting_equity_usd
        )
    except Exception:
        start_equity = 71.0
    return mode, paper, start_equity


_WINDOW_HOURS: dict[str, int | None] = {
    "24h": 24,
    "7d": 168,
    "30d": 720,
    "all": None,
}
_DEFAULT_WINDOW = "24h"


def _parse_window(raw: str | None) -> tuple[str, int | None]:
    """Return ``(label, hours)`` for a ``?window=`` query param.

    Unknown / missing values fall back to the dashboard's canonical
    default of 24h (matching the layout's first-tab default).
    """
    label = raw if raw in _WINDOW_HOURS else _DEFAULT_WINDOW
    return label, _WINDOW_HOURS[label]


def _running_hwm(curve_points: list[Any]) -> list[dict[str, Any]]:
    """Derive a running high-water-mark series from the equity curve.

    Used by the /equity chart's HWM overlay so the operator can see
    when equity has been making new highs vs. sitting under a prior
    peak. Each point is shaped for TradingView lightweight-charts:
    ``{"time": <unix-seconds>, "value": <float>}``.
    """
    hwm = 0.0
    out: list[dict[str, Any]] = []
    for p in curve_points:
        if p.equity > hwm:
            hwm = p.equity
        out.append({"time": int(p.ts.timestamp()), "value": hwm})
    return out


def _is_hx_request(request: Request) -> bool:
    """HTMX adds an `HX-Request: true` header on every fetch it
    initiates. We use that flag to opt the base template into the
    out-of-band nav swap so the active-tab highlight updates on
    in-place navigation."""
    return request.headers.get("hx-request", "").lower() == "true"


def create_app(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    mid_provider: Any = None,
) -> FastAPI:
    """Build the dashboard app.

    Args:
        session_factory: async DB session factory.
        mid_provider: optional duck-typed object with
            `async fetch_mid_prices(symbols=[...])` returning a dict
            mapping symbol to current mid. When provided, the
            open-positions panel surfaces live marks; when None, the
            panel renders entry-price-derived stop/TP distances and
            "—" in the mark / u-P&L cells. In production this is
            the `HyperliquidReadClient`.
    """
    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
    # v2 iter 4: timezone filter for all displayed timestamps.
    templates.env.filters["local"] = _local_time
    # Phase 09 control center: plain-money / adaptive-price formatters.
    from thabrew.dashboard.story import money as _money_fmt
    from thabrew.dashboard.story import price as _price_fmt
    templates.env.filters["money"] = _money_fmt
    templates.env.filters["price"] = _price_fmt
    app = FastAPI(
        title="Thabrew operator console",
        description="Phase 7.6 — read-only dashboard.",
        # Disable the auto-generated docs surfaces — this is an
        # operator console, not an API for external callers.
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    if _STATIC_DIR.exists():
        app.mount(
            "/static",
            StaticFiles(directory=str(_STATIC_DIR)),
            name="static",
        )

    # ── Root redirects to /live ────────────────────────────────────────────

    @app.get("/", response_class=HTMLResponse)
    async def root(request: Request) -> Any:
        return await live(request)

    # ── View 1: /live ──────────────────────────────────────────────────────

    @app.get("/live", response_class=HTMLResponse)
    async def live(request: Request) -> Any:
        # Phase 7.6e item 1: window chip row drives the hero
        # sparkline span. The point-in-time tiles (equity, drawdown,
        # LLM budget) are always "now"; only the sparkline trajectory
        # follows the selected window.
        window_label, window_hours = _parse_window(
            request.query_params.get("window")
        )
        account = await account_summary(session_factory)
        positions = await open_positions(
            session_factory, mid_provider=mid_provider,
        )
        detail = await bot_status_detail(session_factory)
        sparkline = await equity_sparkline(
            session_factory,
            window_hours=(
                window_hours if window_hours is not None else 24 * 365 * 10
            ),
        )
        sparkline_data = [
            {"x": p.ts.isoformat(), "y": p.equity} for p in sparkline
        ]
        return templates.TemplateResponse(
            request, "live.html",
            {
                "active_view": "live",
                "active_window": window_label,
                "account": account,
                "positions": positions,
                "detail": detail,
                "sparkline": sparkline,
                "sparkline_data": sparkline_data,
                "now": datetime.now(UTC),
                "hx_request": _is_hx_request(request),
            },
        )

    # ── View 2: /proposals ─────────────────────────────────────────────────

    @app.get("/proposals", response_class=HTMLResponse)
    async def proposals(request: Request) -> Any:
        # Phase 7.6e: window chip row drives every panel on this view.
        window_label, window_hours = _parse_window(
            request.query_params.get("window")
        )
        risk_filtered = await risk_filtered_proposals(
            session_factory,
            # Risk-filtered uses an int default; pass a large value
            # for "all" so we still capture everything in the window.
            window_hours=window_hours if window_hours is not None else 24 * 365,
        )
        kpi = await proposal_kpi_band(
            session_factory, window_hours=window_hours,
        )
        funnel = await proposal_funnel(
            session_factory, window_hours=window_hours,
        )
        reason_codes = await reason_code_frequencies(
            session_factory, window_hours=window_hours,
        )
        # Pre-shape chart data in Python so the Jinja templates only
        # have to dump JSON (Jinja's expression syntax doesn't support
        # multi-line dict literals inside list comprehensions cleanly).
        funnel_steps = [
            {"name": "LLM emitted", "count": funnel.llm_emitted},
            {"name": "Surfaced", "count": funnel.surfaced},
            {"name": "Approved", "count": funnel.approved},
            {"name": "Executed", "count": funnel.executed},
            {"name": "Closed", "count": funnel.closed},
        ]
        reason_code_data = {
            "codes": [r.reason_code for r in reason_codes],
            "counts": [r.count for r in reason_codes],
        }
        return templates.TemplateResponse(
            request, "proposals.html",
            {
                "active_view": "proposals",
                "active_window": window_label,
                "risk_filtered": risk_filtered,
                "kpi": kpi,
                "funnel": funnel,
                "reason_codes": reason_codes,
                "funnel_steps": funnel_steps,
                "reason_code_data": reason_code_data,
                "hx_request": _is_hx_request(request),
            },
        )

    # ── View 3: /equity ────────────────────────────────────────────────────

    @app.get("/equity", response_class=HTMLResponse)
    async def equity(request: Request) -> Any:
        window_label, window_hours = _parse_window(
            request.query_params.get("window")
        )
        agg = await equity_aggregate(
            session_factory, window_hours=window_hours,
        )
        ekpi = await equity_kpis(
            session_factory, window_hours=window_hours,
        )
        breakdowns = await equity_breakdowns(
            session_factory, window_hours=window_hours,
        )
        # Curve points: same equity_sparkline query, just over the
        # selected window. HWM points are derived from the curve so
        # the JS doesn't have to do another fetch.
        curve_points = await equity_sparkline(
            session_factory,
            window_hours=(
                window_hours if window_hours is not None else 24 * 365 * 10
            ),
            max_points=2000,
        )
        # Pre-shape for lightweight-charts: epoch seconds + value.
        # Doing this in Python avoids Jinja2 list-comprehension /
        # filter-pipe parsing gotchas in the template.
        curve_data = [
            {"time": int(p.ts.timestamp()), "value": p.equity}
            for p in curve_points
        ]
        hwm_points = _running_hwm(curve_points)
        breakdowns_data = {
            "strategies": [
                {
                    "name": s.strategy,
                    "count": s.trade_count,
                    "realized": s.realized_pnl_usd,
                }
                for s in breakdowns.by_strategy
            ],
            "tiers": [
                {
                    "label": t.tier_label,
                    "wins": t.win_count,
                    "losses": t.loss_count,
                    "realized": t.realized_pnl_usd,
                }
                for t in breakdowns.by_confidence_tier
            ],
        }
        return templates.TemplateResponse(
            request, "equity.html",
            {
                "active_view": "equity",
                "active_window": window_label,
                "agg": agg,
                "ekpi": ekpi,
                "breakdowns": breakdowns,
                "breakdowns_data": breakdowns_data,
                "curve_points": curve_points,
                "curve_data": curve_data,
                "hwm_points": hwm_points,
                "hx_request": _is_hx_request(request),
            },
        )

    # ── v2: single-page analyst console ───────────────────────────────────
    # Phase 7.6e v2. Standalone route; v1 (/live, /proposals, /equity) is
    # untouched and remains the default at / until operator sign-off
    # swaps it. The page is one Jinja template; section nav is anchor-only.

    @app.get("/v2", response_class=HTMLResponse)
    async def v2(request: Request) -> Any:
        # Mode toggle: ?mode=paper or ?mode=live, with the per-process
        # `DASHBOARD_MODE` env var as fallback default. Each dashboard
        # process is launched with DASHBOARD_MODE set to either "live"
        # (port 8080) or "paper" (port 8081) so opening the bare /v2
        # URL lands you on the right view for that database.
        env_default = (os.environ.get("DASHBOARD_MODE") or "paper").lower()
        env_default = env_default if env_default in ("paper", "live") else "paper"
        raw_mode = (request.query_params.get("mode") or env_default).lower()
        mode = raw_mode if raw_mode in ("paper", "live") else env_default
        # Starting equity used for the "since $X start" delta line.
        # Read from settings so paper/live can be parameterised
        # independently of any hardcoded $1,000.
        # Also pull the real Anthropic daily budget so the LLM-today
        # card uses the operator's configured cap, not a stale hardcode.
        hl_main_address = None
        hl_testnet = False
        strategies_config: list[dict[str, Any]] = []
        try:
            from thabrew.config.settings import get_settings
            _s = get_settings()
            paper_starting_equity = float(_s.paper_starting_equity_usd)
            llm_daily_budget_usd = float(_s.anthropic_daily_budget_usd)
            hl_main_address = _s.hyperliquid_main_address
            hl_testnet = bool(_s.hyperliquid_testnet)
            # Active-strategy config for the breakdown panel.
            strategies_config = [
                {
                    "name": "News event router",
                    "enabled": True,
                    "detail": (
                        f"every {int(_s.scanner_interval_seconds)}s · "
                        f"auto-exec ≥ {_s.live_auto_execute_confidence_floor:.2f} · "
                        f"multi-angle {'on' if _s.llm_enable_multi_angle else 'off'} · "
                        f"Opus verify ≥ {_s.llm_verification_threshold:.2f}"
                    ),
                },
                {
                    "name": "Proactive market sweep",
                    "enabled": bool(_s.market_sweep_enabled),
                    "detail": (
                        f"every {int(_s.market_sweep_interval_seconds)}s · "
                        f"{_s.market_sweep_symbols}"
                        if _s.market_sweep_enabled else
                        "disabled — enable in .env.live when ready"
                    ),
                },
            ]
        except Exception:
            paper_starting_equity = 1000.0
            llm_daily_budget_usd = 5.0
        account   = await account_summary(
            session_factory, daily_budget_usd=llm_daily_budget_usd,
        )
        positions = await open_positions(session_factory, mid_provider=mid_provider)
        detail    = await bot_status_detail(session_factory)
        ekpi_30d  = await equity_kpis(session_factory, window_hours=720)
        breakdowns = await equity_breakdowns(session_factory, window_hours=720)
        funnel    = await proposal_funnel(session_factory, window_hours=168)
        kpi       = await proposal_kpi_band(session_factory, window_hours=168)
        reasons   = await reason_code_frequencies(session_factory, window_hours=168)
        risk_rej  = await risk_filtered_proposals(session_factory, window_hours=168)
        # v2-specific.
        p9        = await phase9_progress(session_factory)
        events    = await event_log(session_factory)
        tfeed     = await trade_feed(session_factory, paper=(mode == "paper"))
        strat     = await strategy_attribution(session_factory, paper=(mode == "paper"))
        rn        = await right_now(session_factory)
        risk      = whats_at_risk(positions)
        curve     = await paper_equity_sparkline(
            session_factory, window_hours=720, paper=(mode == "paper"),
        )
        # Capital flows (deposits/withdrawals) — live HL ledger, cached.
        # Only meaningful for the live book; paper has no real deposits.
        from thabrew.dashboard.queries_capital import capital_flows
        if mode == "live":
            capital = await capital_flows(
                address=hl_main_address, testnet=hl_testnet,
            )
        else:
            from thabrew.dashboard.queries_capital import CapitalFlowSummary
            capital = CapitalFlowSummary(available=False)
        curve_data = [
            {"time": int(p.ts.timestamp()), "value": p.equity} for p in curve
        ]
        hwm_points = _running_hwm(curve)

        # ── Plain-English health summary (task #54) ──────────────────
        # Computed from data already fetched — no extra DB round-trip.
        # green = all good; amber = needs an eye; red = halted/down.
        snap_age_s: float | None = None
        if account.last_snapshot_at is not None:
            ref = account.last_snapshot_at
            if ref.tzinfo is None:
                ref = ref.replace(tzinfo=UTC)
            snap_age_s = (datetime.now(UTC) - ref).total_seconds()
        halted = detail.bot_status not in ("running", "not_started")
        not_started = detail.bot_status == "not_started"
        stale = snap_age_s is not None and snap_age_s > 180
        over_budget = account.llm_today_usd > llm_daily_budget_usd
        if halted:
            health = {"color": "red", "word": "Halted",
                      "line": f"Bot halted: {detail.bot_halt_reason or 'manual'}. "
                              "No new entries until you resume."}
        elif not_started or stale:
            health = {"color": "amber", "word": "Attention",
                      "line": "Bot state looks stale — it may have just "
                              "restarted or stopped writing. Check the feed below."}
        elif over_budget:
            health = {"color": "amber", "word": "Attention",
                      "line": "LLM spend is over today's budget — analysis "
                              "may pause until UTC midnight."}
        else:
            pos = account.live_position_count if mode == "live" else account.paper_position_count
            atrisk = abs(risk.worst_case_usd)
            health = {
                "color": "green", "word": "Healthy",
                "line": (
                    f"Bot running on {'Hyperliquid mainnet' if mode == 'live' else 'testnet (paper)'}. "
                    f"{pos} open position{'' if pos == 1 else 's'} · "
                    f"${atrisk:.2f} at risk · "
                    f"${account.llm_today_usd:.2f}/${llm_daily_budget_usd:.0f} LLM today."
                ),
            }

        # ── Risk rails — distance to each code-locked halt (task #56) ──
        day_open_eq = account.equity_usd - account.day_pnl_usd
        hwm = account.high_water_mark_usd or account.equity_usd
        # Daily-loss halt: -25% of day-start equity.
        dl_used_pct = max(0.0, -account.day_pnl_pct * 100.0)
        dl_room_pct = max(0.0, 25.0 - dl_used_pct)
        # Drawdown halt: -60% from high-water mark.
        dd_used_pct = max(0.0, -account.drawdown_pct * 100.0)
        risk_rails = {
            "daily_loss": {
                "used_pct": dl_used_pct, "limit_pct": 25.0,
                "fill_pct": min(100.0, (dl_used_pct / 25.0) * 100.0),
                "room_usd": (dl_room_pct / 100.0) * day_open_eq,
            },
            "drawdown": {
                "used_pct": dd_used_pct, "limit_pct": 60.0,
                "fill_pct": min(100.0, (dd_used_pct / 60.0) * 100.0),
                "room_usd": max(0.0, account.equity_usd - 0.40 * hwm),
            },
        }

        ctx = {
            "active_view": "v2",
            "mode": mode,
            "now": datetime.now(UTC),
            "x_api_today_usd": 0.0,  # not yet wired — see _X_API_DAILY_BUDGET_USD
            "x_api_budget_usd": _X_API_DAILY_BUDGET_USD,
            "account": account,
            "positions": positions,
            "detail": detail,
            "ekpi": ekpi_30d,
            "breakdowns": breakdowns,
            "funnel": funnel,
            "kpi": kpi,
            "reasons": reasons,
            "risk_rejected": risk_rej,
            "phase9": p9,
            "events": events,
            "right_now": rn,
            "risk": risk,
            "curve_data": curve_data,
            "hwm_points": hwm_points,
            "paper_starting_equity": paper_starting_equity,
            "llm_daily_budget_usd": llm_daily_budget_usd,
            "capital": capital,
            "trade_feed": tfeed,
            "health": health,
            "strategies_config": strategies_config,
            "strategy_stats": strat,
            "risk_rails": risk_rails,
            "hx_request": False,
        }

        # Pick the template by device. Phones get a purpose-built,
        # bottom-tab-navigation app (v2_mobile.html) — no WebGL, no
        # Tailwind CDN, no smooth-scroll lib, native scrolling. Desktop
        # keeps the immersive long-scroll. `?view=desktop|mobile`
        # overrides the auto-detection for testing.
        view = (request.query_params.get("view") or "").lower()
        ua = (request.headers.get("user-agent") or "").lower()
        is_mobile_ua = any(
            tok in ua for tok in ("iphone", "android", "ipod", "mobile")
        )
        use_mobile = view == "mobile" or (is_mobile_ua and view != "desktop")
        template = "v2_mobile.html" if use_mobile else "v2.html"
        return templates.TemplateResponse(request, template, ctx)

    # ── Control center (docs/09) — operator learning instrument ──────────
    @app.get("/cc/equity.json")
    async def cc_equity_json(request: Request) -> Any:
        """Time-ranged equity curve + trade markers for the Overview chart.
        The browser hits this when the operator taps a range filter
        (1D/1W/1M/3M/All). Registered before /cc/{tab} so the literal path
        wins over the tab catch-all."""
        from thabrew.dashboard.cc_queries import equity_series
        _mode, paper, start_equity = _cc_resolve_mode_start(request)
        rng = (request.query_params.get("range") or "all").lower()
        series = await equity_series(
            session_factory, paper=paper, start=start_equity, range_key=rng,
        )
        return JSONResponse(series.to_dict())

    @app.get("/cc", response_class=HTMLResponse)
    @app.get("/cc/{tab}", response_class=HTMLResponse)
    async def control_center(request: Request, tab: str = "overview") -> Any:
        """The learning-first control center. 5 tabs (Book/Brain/Playbook/
        Safety Net/Learn); The Book is built, the rest are staged. Reuses
        the per-trade story spine (docs/09)."""
        from thabrew.dashboard.story import (
            closed_trade_stories,
            open_trade_stories,
        )

        mode, paper, start_equity = _cc_resolve_mode_start(request)

        tab = (tab or "overview").lower()
        if tab not in ("overview", "trades", "guardrails", "usage", "playbook"):
            tab = "overview"

        # Venue toggle: the crypto book (Hyperliquid) vs the prediction-market
        # book (Polymarket). Default Hyperliquid — the only funded venue today.
        venue = (request.query_params.get("venue") or "hl").lower()
        venue = venue if venue in ("hl", "pm") else "hl"

        # Device selection: desktop gets the v2-styled single-page control
        # center (all pillars at once); phone keeps the bottom-tab app.
        # `?view=desktop|mobile` overrides for testing. (Operator decision
        # 2026-05-21: CC content on desktop wears v2's look; v2.html itself
        # stays untouched.)
        view = (request.query_params.get("view") or "").lower()
        ua = (request.headers.get("user-agent") or "").lower()
        is_mobile_ua = any(
            t in ua for t in ("iphone", "android", "ipod", "mobile")
        )
        use_mobile = view == "mobile" or (is_mobile_ua and view != "desktop")

        # Gather ALL pillar data. Desktop renders every section; the mobile
        # tab app reads only what its active tab needs. Low-traffic personal
        # dashboard, so the few extra read-only queries are immaterial.
        from thabrew.config.settings import get_settings
        from thabrew.dashboard.cc_queries import (
            brain_overview,
            build_safety_rails,
            calibration_board,
            confidence_ladder,
            equity_series,
            llm_cost_breakdown,
            polymarket_category_board,
            polymarket_overview,
            project_cost,
            scan_funnel,
        )
        from thabrew.risk.manager import RiskConfig

        try:
            _s = get_settings()
            llm_budget = float(_s.anthropic_daily_budget_usd)
        except Exception:
            _s = None
            llm_budget = 5.0

        account = await account_summary(session_factory)
        total_return = round(account.equity_usd - start_equity, 2)
        # Overview equity chart: full-history series as the initial payload
        # (default "All"); range taps re-query /cc/equity.json.
        equity_initial = (
            await equity_series(
                session_factory, paper=paper, start=start_equity,
                range_key="all",
            )
        ).to_dict()
        total_return_pct = (
            (total_return / start_equity) if start_equity else 0.0
        )
        open_stories = await open_trade_stories(
            session_factory, mid_provider=mid_provider,
        )
        closed_stories = await closed_trade_stories(
            session_factory, paper=paper,
        )
        book_kpi = {
            "count": len(open_stories),
            "pnl_now": round(sum(
                (s.current_pnl_usd or 0.0) for s in open_stories
            ), 2),
            "pnl_known": any(
                s.current_pnl_usd is not None for s in open_stories
            ),
            "at_risk": round(sum(s.max_loss_usd for s in open_stories), 2),
            "potential": round(sum(s.win_usd for s in open_stories), 2),
        }
        open_n = (
            account.paper_position_count if paper
            else account.live_position_count
        )
        safety_rails = build_safety_rails(
            equity=account.equity_usd,
            high_water_mark=account.high_water_mark_usd,
            day_pnl_pct=account.day_pnl_pct,
            open_positions=open_n,
            cfg=RiskConfig(),
        )
        brain = await brain_overview(
            session_factory, llm_budget=llm_budget, paper=paper,
        )
        cost = await llm_cost_breakdown(session_factory, budget=llm_budget)
        # Calibration is per-venue: the PM toggle shows the prediction book's
        # honesty, the HL toggle the perp book's. PM also gets a per-niche
        # breakdown (POLYMARKET-STRATEGY §2I).
        calib_venue = "polymarket" if venue == "pm" else "hyperliquid"
        calib = await calibration_board(
            session_factory, paper=paper, venue=calib_venue,
        )
        pm_categories = (
            await polymarket_category_board(session_factory, paper=paper)
            if venue == "pm" else []
        )
        funnel = await scan_funnel(session_factory, paper=paper)
        pm_creds = bool(
            _s is not None
            and _s.polymarket_private_key
            and _s.polymarket_proxy_address
        )
        pm = await polymarket_overview(
            session_factory, creds_present=pm_creds, paper=paper,
        )
        # Per-book cost panel (docs/COSTING.md): HL and PM have separate AI
        # budgets; X is a PM cost. Scoped to the active venue.
        pcost = await project_cost(
            session_factory, venue=venue, paper=paper,
            llm_today_usd=cost.today_usd,
            hl_ai_budget=float(getattr(_s, "anthropic_daily_budget_usd", 5.0)
                               if _s else 5.0),
            pm_ai_budget=float(
                getattr(_s, "anthropic_daily_budget_usd_polymarket", 5.0)
                if _s else 5.0),
            x_soft=float(getattr(_s, "x_daily_budget_usd", 5.0) if _s else 5.0),
            x_hard=float(getattr(_s, "x_daily_hard_cap_usd", 10.0) if _s else 10.0),
        )
        ladder = confidence_ladder()
        strategies_cc: list[dict[str, Any]] = []
        if _s is not None:
            strategies_cc = [
                {
                    "name": "News event router",
                    "on": True,
                    "detail": (
                        f"scans the news every {int(_s.scanner_interval_seconds)}s; "
                        + (
                            "every setup waits for your approval"
                            if _s.live_auto_execute_confidence_floor >= 1.0
                            else f"auto-takes setups it's ≥{_s.live_auto_execute_confidence_floor*100:.0f}% sure of"
                        )
                    ),
                },
                {
                    "name": "Proactive market sweep",
                    "on": bool(_s.market_sweep_enabled),
                    "detail": (
                        f"checks {_s.market_sweep_symbols} every "
                        f"{int(_s.market_sweep_interval_seconds)}s"
                        if _s.market_sweep_enabled
                        else "off — switch on in config when ready"
                    ),
                },
                {
                    "name": "Polymarket arbitrage",
                    "on": False,
                    "detail": "built; switches on once you fund Polymarket",
                },
            ]

        ctx: dict[str, Any] = {
            "mode": mode,
            "venue": venue,
            "pm": pm,
            "pm_categories": pm_categories,
            "project_cost": pcost,
            "active_tab": tab,
            "account": account,
            "open_stories": open_stories,
            "closed_stories": closed_stories,
            "start_equity": start_equity,
            "book_kpi": book_kpi,
            "safety_rails": safety_rails,
            "brain": brain,
            "ladder": ladder,
            "calib": calib,
            "funnel": funnel,
            "strategies_cc": strategies_cc,
            "llm_budget": llm_budget,
            "cost": cost,
            "equity_initial": equity_initial,
            "total_return": total_return,
            "total_return_pct": total_return_pct,
        }
        template = (
            "control_center.html" if use_mobile
            else "control_center_desktop.html"
        )
        return templates.TemplateResponse(request, template, ctx)

    return app


__all__ = ["create_app"]

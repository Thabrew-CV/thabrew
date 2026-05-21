"""Read-only DB query functions for the dashboard.

Each function maps to a single dashboard panel. Inputs are an async
session factory plus narrow per-panel parameters; outputs are
dataclasses the templates can iterate cleanly.

Phase 7.6 ships three representative queries for the layout-review
checkpoint:
  - `account_summary()` — View 1 / account panel
  - `risk_filtered_proposals()` — View 2 / "rejected by risk" panel
  - `equity_aggregate()` — View 3 / summary stats panel

The remaining queries land in step 6.6c after the layout is acked.
All queries are stateless; the dashboard re-runs them on every poll.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.storage.models import (
    BotState,
    EquitySnapshot,
    LLMCall,
    Position,
    Signal,
    SystemEvent,
    Trade,
)

# ────────────────────────────────────────────────────────────────────────────
# View 1 / Account summary
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class AccountSummary:
    """View 1 → top-right account panel.

    `bot_status` follows the BotStatus enum but adds a synthetic
    "not_started" value when no `bot_state` row exists yet (cold-boot
    case). The renderer styles it slate-tinted, visually distinct
    from RUNNING / HALTED states (operator refinement #6).

    `last_scan_at` and `llm_today_*` are the footer lines on the
    /live account card (operator refinement #5).
    """

    bot_status: str
    bot_halt_reason: str | None
    equity_usd: float
    day_pnl_usd: float
    day_pnl_pct: float
    high_water_mark_usd: float
    drawdown_pct: float
    drawdown_halt_threshold: float
    last_snapshot_at: datetime | None
    paper_position_count: int
    live_position_count: int
    # Footer lines:
    last_scan_at: datetime | None      # latest LLMCall.timestamp where purpose='event_analysis'
    llm_today_usd: float                # sum of today's UTC LLMCall costs
    llm_today_band: str                 # HEALTHY | APPROACHING | OVER | HALTED
    llm_today_call_count: int


async def account_summary(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
    drawdown_halt_threshold: float = -0.60,
    daily_budget_usd: float = 5.0,
    alert_threshold_pct: float = 0.80,
    halt_threshold_multiplier: float = 2.0,
) -> AccountSummary:
    """Build the account-summary card. Day P&L is current equity minus
    the equity at this UTC day's start; falls back to current equity
    when no morning snapshot exists yet."""
    t = now or datetime.now(UTC)
    day_start = t.replace(hour=0, minute=0, second=0, microsecond=0)
    next_day = day_start + timedelta(days=1)

    async with session_factory() as session:
        # Bot state. When no row exists we surface 'not_started' so
        # the renderer can distinguish cold-boot from running.
        bot_row = await session.get(BotState, 1)
        status = bot_row.status if bot_row else "not_started"
        halt_reason = bot_row.halt_reason if bot_row else None

        # Latest equity snapshot.
        latest = (
            await session.execute(
                select(EquitySnapshot)
                .order_by(desc(EquitySnapshot.timestamp))
                .limit(1)
            )
        ).scalar_one_or_none()
        # Earliest snapshot at-or-after start-of-day.
        day_open = (
            await session.execute(
                select(EquitySnapshot)
                .where(EquitySnapshot.timestamp >= day_start)
                .order_by(EquitySnapshot.timestamp)
                .limit(1)
            )
        ).scalar_one_or_none()

        # Position counts.
        paper_count = (
            await session.execute(
                select(func.count())
                .select_from(Position)
                .where(Position.paper.is_(True))
            )
        ).scalar_one()
        live_count = (
            await session.execute(
                select(func.count())
                .select_from(Position)
                .where(Position.paper.is_(False))
            )
        ).scalar_one()

        # Last event-scan: most recent LLMCall with the
        # event_analysis purpose. The scanner's per-tick proxy.
        last_scan_row = (
            await session.execute(
                select(LLMCall)
                .where(LLMCall.purpose == "event_analysis")
                .order_by(desc(LLMCall.timestamp))
                .limit(1)
            )
        ).scalar_one_or_none()

        # Today's LLM spend (mirrors LLMClient.daily_spend_usd).
        spent_today_raw = (
            await session.execute(
                select(func.coalesce(func.sum(LLMCall.cost_usd), 0.0))
                .where(LLMCall.timestamp >= day_start)
                .where(LLMCall.timestamp < next_day)
            )
        ).scalar_one()
        spent_today = float(spent_today_raw or 0.0)

        llm_call_count_today = (
            await session.execute(
                select(func.count())
                .select_from(LLMCall)
                .where(LLMCall.timestamp >= day_start)
                .where(LLMCall.timestamp < next_day)
            )
        ).scalar_one()

        # Today's realized P&L from trades CLOSED today. This is the
        # deposit/withdrawal-immune basis for "Today P&L": a capital
        # flow changes `equity` but creates no trade row, so it can
        # never masquerade as trading profit. (DB is mode-specific —
        # the live DB holds only live trades — so no paper filter.)
        realized_today_raw = (
            await session.execute(
                select(func.coalesce(func.sum(Trade.realized_pnl), 0.0))
                .where(Trade.exit_time >= day_start)
                .where(Trade.exit_time < next_day)
            )
        ).scalar_one()
        realized_today = float(realized_today_raw or 0.0)

    equity = float(latest.equity) if latest else 0.0
    hwm = float(latest.high_water_mark) if latest else equity
    day_open_equity = float(day_open.equity) if day_open else equity
    # Today P&L = realized P&L on trades closed today + current
    # unrealized P&L on open positions. NOT (equity - day_open), which
    # would count deposits/withdrawals as P&L. With no trades + no open
    # positions this is exactly $0, regardless of capital flows.
    unrealized_now = float(latest.unrealized_pnl) if latest else 0.0
    day_pnl = realized_today + unrealized_now
    # Percentage uses day-open equity as the capital base.
    day_pnl_pct = (day_pnl / day_open_equity) if day_open_equity > 0 else 0.0
    drawdown_pct = ((equity - hwm) / hwm) if hwm > 0 else 0.0
    band = _classify_band(
        spent_today,
        daily_budget_usd=daily_budget_usd,
        alert_pct=alert_threshold_pct,
        halt_multiplier=halt_threshold_multiplier,
    )

    return AccountSummary(
        bot_status=status,
        bot_halt_reason=halt_reason,
        equity_usd=equity,
        day_pnl_usd=day_pnl,
        day_pnl_pct=day_pnl_pct,
        high_water_mark_usd=hwm,
        drawdown_pct=drawdown_pct,
        drawdown_halt_threshold=drawdown_halt_threshold,
        last_snapshot_at=latest.timestamp if latest else None,
        paper_position_count=int(paper_count),
        live_position_count=int(live_count),
        last_scan_at=last_scan_row.timestamp if last_scan_row else None,
        llm_today_usd=spent_today,
        llm_today_band=band,
        llm_today_call_count=int(llm_call_count_today),
    )


def _classify_band(
    spent: float,
    *,
    daily_budget_usd: float,
    alert_pct: float,
    halt_multiplier: float,
) -> str:
    """Mirrors LLMClient._classify. Inline so the dashboard query
    layer doesn't pull in the live-client construction."""
    if spent >= daily_budget_usd * halt_multiplier:
        return "HALTED"
    if spent >= daily_budget_usd:
        return "OVER"
    if spent >= daily_budget_usd * alert_pct:
        return "APPROACHING"
    return "HEALTHY"


# ────────────────────────────────────────────────────────────────────────────
# View 2 / Risk-filtered proposals (the operator's diagnostic)
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class RiskFilteredProposal:
    """A single row of the diagnostic panel: LLM emitted this, the
    risk pre-check dropped it, the operator never saw it."""

    signal_id: str
    created_at: datetime
    venue: str
    symbol: str
    side: str
    confidence: float
    reason_code: str
    detail: str | None
    item_ids: list[str]
    thesis: str
    catalyst: str


async def risk_filtered_proposals(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    window_hours: int = 24,
    now: datetime | None = None,
    limit: int = 100,
) -> list[RiskFilteredProposal]:
    """Pull event proposals whose outcome is risk-rejected or
    no-state, within the last `window_hours`.

    Distinguishes:
      - `rejected_risk` — risk manager rejected (LOW_CONFIDENCE,
        INSUFFICIENT_RR, DIRECTIONAL_EXPOSURE_LIMIT, ...).
      - `no_perp_risk_state` — couldn't price the symbol; surfaced as
        rejected for operator visibility.
    """
    t = now or datetime.now(UTC)
    cutoff = t - timedelta(hours=window_hours)

    async with session_factory() as session:
        rows = (
            await session.execute(
                select(Signal)
                .where(Signal.source == "event")
                .where(Signal.created_at >= cutoff)
                .where(
                    Signal.outcome.in_((
                        "rejected_risk",
                        "no_perp_risk_state",
                    ))
                )
                .order_by(desc(Signal.created_at))
                .limit(limit)
            )
        ).scalars().all()

    out: list[RiskFilteredProposal] = []
    for row in rows:
        payload = _safe_payload(row.payload)
        reason = _extract_reason_code(row.outcome_reason, row.outcome)
        out.append(
            RiskFilteredProposal(
                signal_id=row.id,
                created_at=row.created_at,
                venue=row.venue,
                symbol=row.symbol,
                side=row.side,
                confidence=row.confidence,
                reason_code=reason,
                detail=row.outcome_reason,
                item_ids=list(payload.get("item_ids") or []),
                thesis=str(payload.get("thesis") or ""),
                catalyst=str(payload.get("catalyst") or ""),
            )
        )
    return out


# ────────────────────────────────────────────────────────────────────────────
# View 3 / Equity aggregate (summary stats)
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class EquityAggregate:
    """Top-left summary stats on View 3."""

    window_label: str
    trade_count: int
    win_count: int
    loss_count: int
    win_rate: float                 # 0..1
    avg_win_usd: float
    avg_loss_usd: float
    win_loss_ratio: float | None    # None when no losses (∞ in display)
    realized_pnl_usd: float
    drawdown_pct: float             # current dd from HWM


async def equity_aggregate(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    window_hours: int | None = 24,
    now: datetime | None = None,
) -> EquityAggregate:
    """Compute aggregate stats over closed trades in the window.

    `window_hours=None` means all-time. Window label is rendered for
    the panel title so the operator sees which span the stats cover.
    """
    t = now or datetime.now(UTC)
    if window_hours is None:
        cutoff = None
        label = "all"
    else:
        cutoff = t - timedelta(hours=window_hours)
        # Use the canonical dashboard vocabulary: 24h / 7d / 30d / all.
        # Mirrors the filter-pill labels in the header so the operator
        # never sees a "1d" vs "24h" mismatch.
        label = _canonical_window_label(window_hours)

    async with session_factory() as session:
        q = select(Trade)
        if cutoff is not None:
            q = q.where(Trade.exit_time >= cutoff)
        trades = (await session.execute(q)).scalars().all()

        latest_snap = (
            await session.execute(
                select(EquitySnapshot)
                .order_by(desc(EquitySnapshot.timestamp))
                .limit(1)
            )
        ).scalar_one_or_none()

    wins = [tr for tr in trades if tr.realized_pnl > 0]
    losses = [tr for tr in trades if tr.realized_pnl < 0]
    total_count = len(trades)
    win_count = len(wins)
    loss_count = len(losses)
    win_rate = (win_count / total_count) if total_count > 0 else 0.0
    avg_win = (sum(tr.realized_pnl for tr in wins) / win_count) if win_count else 0.0
    avg_loss = (
        sum(abs(tr.realized_pnl) for tr in losses) / loss_count
        if loss_count else 0.0
    )
    wl_ratio = (avg_win / avg_loss) if avg_loss > 0 else None
    realized = sum(tr.realized_pnl for tr in trades)
    dd = 0.0
    if latest_snap is not None and latest_snap.high_water_mark > 0:
        dd = (latest_snap.equity - latest_snap.high_water_mark) / latest_snap.high_water_mark

    return EquityAggregate(
        window_label=label,
        trade_count=total_count,
        win_count=win_count,
        loss_count=loss_count,
        win_rate=win_rate,
        avg_win_usd=avg_win,
        avg_loss_usd=avg_loss,
        win_loss_ratio=wl_ratio,
        realized_pnl_usd=realized,
        drawdown_pct=dd,
    )


# ────────────────────────────────────────────────────────────────────────────
# Helpers
# ────────────────────────────────────────────────────────────────────────────


def _safe_payload(payload: Any) -> dict[str, Any]:
    """Signal.payload is JSON-typed but SQLite stores it as a string.
    SQLAlchemy's JSON type handles the round-trip, but defensive
    parsing is cheap insurance against future schema drift."""
    if payload is None:
        return {}
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, str):
        try:
            return json.loads(payload)
        except json.JSONDecodeError:
            return {}
    return {}


def _extract_reason_code(
    outcome_reason: str | None, outcome: str,
) -> str:
    """Surface a tight reason code for the diagnostic panel. The risk
    manager's `outcome_reason` is formatted as `'<CODE>: <detail>'` —
    we split on the colon to get the code. Falls back to the outcome
    when no colon is present (e.g. 'no_perp_risk_state' entries)."""
    if not outcome_reason:
        return outcome.upper()
    code, sep, _detail = outcome_reason.partition(":")
    return code.strip() if sep else outcome.upper()


def _canonical_window_label(hours: int) -> str:
    """Single source of truth for window labels across the dashboard:
    24h / 7d / 30d / all (where 'all' is the no-cutoff case handled
    elsewhere). Anything that doesn't map to a canonical bucket
    falls back to "Xh"/"Xd" — but the UI only exposes the canonical
    set as filter chips, so callers should pass 24/168/720/None."""
    canonical = {24: "24h", 168: "7d", 720: "30d"}
    if hours in canonical:
        return canonical[hours]
    return f"{hours}h" if hours < 24 else f"{hours // 24}d"


# ────────────────────────────────────────────────────────────────────────────
# View 1 / Open positions (operator refinement #1 — wired into 7.6c)
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class OpenPositionRow:
    """One row on the /live open-positions table."""

    position_id: str
    venue: str
    symbol: str
    side: str
    quantity: float
    entry_price: float
    current_mark: float | None       # None when no mid is fetchable / no positions
    unrealized_pnl_usd: float
    unrealized_pnl_pct: float        # 0..1 relative to entry notional
    stop_price: float
    tp_price: float
    stop_distance_pct: float         # fractional distance from mark to stop (always positive)
    tp_distance_pct: float           # fractional distance from mark to tp (always positive)
    age_seconds: float
    leverage: float
    paper: bool
    # Phase 09 (control center): link back to the originating AI signal so
    # the per-trade story can show "why we entered". Defaulted for back-
    # compat with existing constructors/tests.
    signal_id: str | None = None


async def open_positions(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
    mid_provider: Any = None,
) -> list[OpenPositionRow]:
    """Read every open position with derived live-mark + P&L stats.

    `mid_provider` is optional: when provided (an object with
    `fetch_mid_prices(symbols) -> dict[str, float]`), the dashboard
    pulls current mark prices and computes unrealized P&L. When None
    or the call fails, rows carry `current_mark=None` and the
    template renders "—" for the derived cells.

    Synchronous queries only (read-only). The optional mid_provider
    call is async + best-effort: a failure produces a stale-mark
    view rather than failing the panel.
    """
    t = now or datetime.now(UTC)

    async with session_factory() as session:
        rows = (
            await session.execute(
                select(Position).order_by(Position.entry_time)
            )
        ).scalars().all()

    if not rows:
        return []

    mids: dict[str, float] = {}
    if mid_provider is not None:
        try:
            symbols = sorted({p.symbol for p in rows})
            mids = await mid_provider.fetch_mid_prices(symbols=symbols)
        except Exception:
            mids = {}

    out: list[OpenPositionRow] = []
    for p in rows:
        mark = mids.get(p.symbol)
        if mark is not None and mark > 0:
            if p.side == "long":
                u_pnl_usd = (mark - p.entry_price) * p.quantity
            else:
                u_pnl_usd = (p.entry_price - mark) * p.quantity
            notional = p.entry_price * p.quantity
            u_pnl_pct = (u_pnl_usd / notional) if notional > 0 else 0.0
            stop_dist = (
                abs(mark - p.current_stop_price) / mark if mark > 0 else 0.0
            )
            tp_dist = (
                abs(mark - p.current_tp_price) / mark if mark > 0 else 0.0
            )
        else:
            u_pnl_usd = 0.0
            u_pnl_pct = 0.0
            stop_dist = (
                abs(p.entry_price - p.current_stop_price) / p.entry_price
                if p.entry_price > 0 else 0.0
            )
            tp_dist = (
                abs(p.entry_price - p.current_tp_price) / p.entry_price
                if p.entry_price > 0 else 0.0
            )

        # Age relative to scan time. p.entry_time is tz-aware via
        # storage.models.UTCDateTime.
        age = (t - p.entry_time).total_seconds()
        out.append(
            OpenPositionRow(
                position_id=p.id,
                venue=p.venue,
                symbol=p.symbol,
                side=p.side,
                quantity=p.quantity,
                entry_price=p.entry_price,
                current_mark=mark,
                unrealized_pnl_usd=u_pnl_usd,
                unrealized_pnl_pct=u_pnl_pct,
                stop_price=p.current_stop_price,
                tp_price=p.current_tp_price,
                stop_distance_pct=stop_dist,
                tp_distance_pct=tp_dist,
                age_seconds=max(age, 0.0),
                leverage=p.leverage,
                paper=bool(p.paper),
                signal_id=p.signal_id,
            )
        )
    return out


# ────────────────────────────────────────────────────────────────────────────
# View 1 / Bot status detail (operator refinement #3)
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ReconciliationTick:
    """Latest reconciliation tick read from ``system_events``.

    Mirrors the payload schema produced by
    ``ReconciliationLoop._persist_tick`` so the template can render
    a tight summary line + a discrepancy list if any.
    """

    ts: datetime
    severity: str           # "info" | "warning"
    n_db: int
    n_exchange: int
    n_matched: int
    discrepancies: list[dict[str, Any]]


@dataclass(frozen=True)
class AlertRow:
    """One row of the recent-alerts list."""

    ts: datetime
    severity: str           # "info" | "warning" | "error"
    kind: str               # "alert" | "budget"
    message: str
    key: str | None


@dataclass(frozen=True)
class BotStatusDetail:
    """Operational-health single-pane on /live. Combines:
      - Bot status (running / halted_* / not_started)
      - Heartbeat proxy (latest cross-table activity timestamp)
      - Last reconciliation tick (Phase 7.6d, from system_events)
      - Last N alerts (Phase 7.6d, from system_events)
    """

    bot_status: str
    bot_halt_reason: str | None
    bot_halted_at: datetime | None
    last_activity_at: datetime | None  # heartbeat proxy
    last_activity_source: str | None   # "equity_snapshot" | "llm_call" | "position_sync" | "system_event"
    # Phase 7.6d:
    last_reconciliation: ReconciliationTick | None
    recent_alerts: list[AlertRow]


_RECENT_ALERTS_LIMIT = 5


async def bot_status_detail(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
) -> BotStatusDetail:
    """Build the operational-health panel.

    Phase 7.6d: reads the latest ``reconciliation`` row and the last
    ``_RECENT_ALERTS_LIMIT`` ``alert``/``budget`` rows from
    ``system_events``. Heartbeat is a proxy derived from the most
    recent write across ``equity_snapshots``, ``llm_calls``,
    ``positions.last_synced_at``, and ``system_events`` — so a recent
    reconciliation or alert tick counts as "the bot is alive".

    When ``system_events`` is empty (cold boot, or pre-7.6d data),
    ``last_reconciliation`` is None and ``recent_alerts`` is empty;
    the template renders "no events yet" copy.
    """
    _ = now  # reserved for future "Xm ago" computation in the query layer
    async with session_factory() as session:
        bot_row = await session.get(BotState, 1)
        status = bot_row.status if bot_row else "not_started"
        halt_reason = bot_row.halt_reason if bot_row else None
        halted_at = bot_row.halted_at if bot_row else None

        # Heartbeat candidates across the runtime tables.
        latest_snap_ts = (
            await session.execute(
                select(EquitySnapshot.timestamp)
                .order_by(desc(EquitySnapshot.timestamp))
                .limit(1)
            )
        ).scalar_one_or_none()
        latest_llm_ts = (
            await session.execute(
                select(LLMCall.timestamp)
                .order_by(desc(LLMCall.timestamp))
                .limit(1)
            )
        ).scalar_one_or_none()
        latest_pos_sync_ts = (
            await session.execute(
                select(Position.last_synced_at)
                .where(Position.last_synced_at.is_not(None))
                .order_by(desc(Position.last_synced_at))
                .limit(1)
            )
        ).scalar_one_or_none()
        latest_event_ts = (
            await session.execute(
                select(SystemEvent.ts)
                .order_by(desc(SystemEvent.ts))
                .limit(1)
            )
        ).scalar_one_or_none()

        # Latest reconciliation tick (Phase 7.6d).
        recon_row = (
            await session.execute(
                select(SystemEvent)
                .where(SystemEvent.kind == "reconciliation")
                .order_by(desc(SystemEvent.ts))
                .limit(1)
            )
        ).scalar_one_or_none()

        # Last N alert/budget rows (Phase 7.6d). We pull both kinds in
        # a single query so the panel renders a unified timeline; the
        # template can use the ``kind`` field to badge budget rows
        # distinctly if it wants to.
        alert_rows = (
            await session.execute(
                select(SystemEvent)
                .where(SystemEvent.kind.in_(("alert", "budget")))
                .order_by(desc(SystemEvent.ts))
                .limit(_RECENT_ALERTS_LIMIT)
            )
        ).scalars().all()

    candidates: list[tuple[datetime, str]] = []
    if latest_snap_ts is not None:
        candidates.append((latest_snap_ts, "equity_snapshot"))
    if latest_llm_ts is not None:
        candidates.append((latest_llm_ts, "llm_call"))
    if latest_pos_sync_ts is not None:
        candidates.append((latest_pos_sync_ts, "position_sync"))
    if latest_event_ts is not None:
        candidates.append((latest_event_ts, "system_event"))
    if candidates:
        last_at, last_source = max(candidates, key=lambda x: x[0])
    else:
        last_at, last_source = None, None

    last_recon: ReconciliationTick | None = None
    if recon_row is not None:
        payload = _safe_payload(recon_row.payload)
        last_recon = ReconciliationTick(
            ts=recon_row.ts,
            severity=recon_row.severity,
            n_db=int(payload.get("n_db") or 0),
            n_exchange=int(payload.get("n_exchange") or 0),
            n_matched=int(payload.get("n_matched") or 0),
            discrepancies=list(payload.get("discrepancies") or []),
        )

    recent_alerts: list[AlertRow] = []
    for row in alert_rows:
        payload = _safe_payload(row.payload)
        recent_alerts.append(
            AlertRow(
                ts=row.ts,
                severity=row.severity,
                kind=row.kind,
                message=str(payload.get("message") or ""),
                key=payload.get("key"),
            )
        )

    return BotStatusDetail(
        bot_status=status,
        bot_halt_reason=halt_reason,
        bot_halted_at=halted_at,
        last_activity_at=last_at,
        last_activity_source=last_source,
        last_reconciliation=last_recon,
        recent_alerts=recent_alerts,
    )


# ────────────────────────────────────────────────────────────────────────────
# Phase 7.6e — Equity sparkline (24h trajectory beneath /live hero stat)
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SparklinePoint:
    """One (ts, equity) sample for the hero-band sparkline."""
    ts: datetime
    equity: float


async def equity_sparkline(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    window_hours: int = 24,
    now: datetime | None = None,
    max_points: int = 200,
) -> list[SparklinePoint]:
    """Return ordered ``EquitySnapshot`` samples for the last
    ``window_hours``. Used by /live for the hero-stat sparklines.

    ``max_points`` caps the row count so a chatty 1-min-cadence
    sample doesn't ship thousands of points into the HTML payload —
    if there are more rows than the cap we take every N-th row to
    keep the curve shape recognisable.
    """
    t = now or datetime.now(UTC)
    cutoff = t - timedelta(hours=window_hours)
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(EquitySnapshot)
                .where(EquitySnapshot.timestamp >= cutoff)
                .order_by(EquitySnapshot.timestamp)
            )
        ).scalars().all()
    if len(rows) > max_points:
        stride = (len(rows) + max_points - 1) // max_points
        rows = list(rows)[::stride]
    return [SparklinePoint(ts=r.timestamp, equity=float(r.equity)) for r in rows]


# ────────────────────────────────────────────────────────────────────────────
# Phase 7.6e — Proposal funnel (LLM → surfaced → approved → executed → closed)
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ProposalFunnel:
    """Counts at each step of the event-proposal funnel for the
    /proposals hero chart. Steps are STRICTLY descending — each
    subsequent step is a subset of the prior one."""

    window_label: str
    llm_emitted: int        # every Signal(source='event') in the window
    surfaced: int           # outcome != 'rejected_risk' / 'no_perp_risk_state'
    approved: int           # outcome == 'executed' OR 'approval_rejected' had user action
    executed: int           # outcome == 'executed'
    closed: int             # signal_id appears in trades (closed round-trip)


async def proposal_funnel(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    window_hours: int | None = 24,
    now: datetime | None = None,
) -> ProposalFunnel:
    """Build the funnel for /proposals.

    Definitions (all gated on ``source == 'event'``):
      - llm_emitted: total event signals in the window.
      - surfaced: signals where outcome NOT IN ('rejected_risk',
        'no_perp_risk_state') — i.e. the proposal made it to the
        operator.
      - approved: signals with outcome 'executed' or 'approval_rejected'
        (operator acted; either path means surfaced + acted-on).
      - executed: outcome == 'executed'.
      - closed: executed signals whose linked trade has appeared in
        ``trades`` (round-trip complete).

    Cumulative counts: every step is a subset of the prior, no
    double-counting.
    """
    t = now or datetime.now(UTC)
    if window_hours is None:
        cutoff = None
        label = "all"
    else:
        cutoff = t - timedelta(hours=window_hours)
        label = _canonical_window_label(window_hours)

    async with session_factory() as session:
        q = select(Signal).where(Signal.source == "event")
        if cutoff is not None:
            q = q.where(Signal.created_at >= cutoff)
        rows = (await session.execute(q)).scalars().all()

        # Closed trades — match by signal_id presence in trades.
        signal_ids = {r.id for r in rows}
        if signal_ids:
            trade_q = select(Trade.signal_id).where(
                Trade.signal_id.in_(signal_ids)
            )
            closed_signal_ids = {
                sid for sid in (
                    await session.execute(trade_q)
                ).scalars().all()
                if sid is not None
            }
        else:
            closed_signal_ids = set()

    llm_emitted = len(rows)
    risk_filtered = {"rejected_risk", "no_perp_risk_state"}
    surfaced = sum(1 for r in rows if r.outcome not in risk_filtered)
    approved = sum(
        1 for r in rows
        if r.outcome in ("executed", "approval_rejected")
    )
    executed = sum(1 for r in rows if r.outcome == "executed")
    closed = sum(1 for r in rows if r.id in closed_signal_ids)

    return ProposalFunnel(
        window_label=label,
        llm_emitted=llm_emitted,
        surfaced=surfaced,
        approved=approved,
        executed=executed,
        closed=closed,
    )


# ────────────────────────────────────────────────────────────────────────────
# Phase 7.6e — Reason-code frequency (horizontal bar above risk-filtered table)
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ReasonCodeFrequency:
    """One row of the reason-code frequency chart."""
    reason_code: str
    count: int


async def reason_code_frequencies(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    window_hours: int | None = 24,
    now: datetime | None = None,
) -> list[ReasonCodeFrequency]:
    """Count occurrences of each risk-rejection reason code in the
    window. Sorted descending by count so the bar chart reads
    "most-common first" top-to-bottom."""
    t = now or datetime.now(UTC)
    cutoff = None if window_hours is None else t - timedelta(hours=window_hours)

    async with session_factory() as session:
        q = (
            select(Signal)
            .where(Signal.source == "event")
            .where(Signal.outcome.in_(
                ("rejected_risk", "no_perp_risk_state")
            ))
        )
        if cutoff is not None:
            q = q.where(Signal.created_at >= cutoff)
        rows = (await session.execute(q)).scalars().all()

    counts: dict[str, int] = {}
    for row in rows:
        code = _extract_reason_code(row.outcome_reason, row.outcome)
        counts[code] = counts.get(code, 0) + 1

    return [
        ReasonCodeFrequency(reason_code=code, count=n)
        for code, n in sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
    ]


# ────────────────────────────────────────────────────────────────────────────
# Phase 7.6e — KPI hero band for /proposals
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ProposalKPIBand:
    """Top-of-page KPI strip for /proposals.

    Window-scoped per the chip filter row.
    """
    window_label: str
    proposals_total: int
    surfaced_pct: float       # surfaced / llm_emitted
    approved_pct: float       # approved / surfaced (0 if no surfaced)
    executed_pct: float       # executed / approved (0 if no approved)
    win_rate: float           # closed-trade wins / total closed
    avg_confidence: float     # mean confidence across emitted signals
    realized_today_usd: float  # sum trade.realized_pnl for UTC-today


async def proposal_kpi_band(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    window_hours: int | None = 24,
    now: datetime | None = None,
) -> ProposalKPIBand:
    """One-stop summary band for /proposals. Pulls funnel counts +
    aggregate stats + today's realized P&L in a single pass."""
    t = now or datetime.now(UTC)
    day_start = t.replace(hour=0, minute=0, second=0, microsecond=0)
    next_day = day_start + timedelta(days=1)

    funnel = await proposal_funnel(
        session_factory, window_hours=window_hours, now=t,
    )

    cutoff = None if window_hours is None else t - timedelta(hours=window_hours)

    async with session_factory() as session:
        q = select(Signal).where(Signal.source == "event")
        if cutoff is not None:
            q = q.where(Signal.created_at >= cutoff)
        signal_rows = (await session.execute(q)).scalars().all()

        # Trades in the window.
        trade_q = select(Trade)
        if cutoff is not None:
            trade_q = trade_q.where(Trade.exit_time >= cutoff)
        trades = (await session.execute(trade_q)).scalars().all()

        # Today's realized P&L (UTC day).
        realized_today_raw = (
            await session.execute(
                select(func.coalesce(func.sum(Trade.realized_pnl), 0.0))
                .where(Trade.exit_time >= day_start)
                .where(Trade.exit_time < next_day)
            )
        ).scalar_one()

    avg_conf = (
        sum(s.confidence for s in signal_rows) / len(signal_rows)
        if signal_rows else 0.0
    )
    wins = sum(1 for tr in trades if tr.realized_pnl > 0)
    win_rate = (wins / len(trades)) if trades else 0.0

    surfaced_pct = (
        funnel.surfaced / funnel.llm_emitted if funnel.llm_emitted else 0.0
    )
    approved_pct = (
        funnel.approved / funnel.surfaced if funnel.surfaced else 0.0
    )
    executed_pct = (
        funnel.executed / funnel.approved if funnel.approved else 0.0
    )

    return ProposalKPIBand(
        window_label=funnel.window_label,
        proposals_total=funnel.llm_emitted,
        surfaced_pct=surfaced_pct,
        approved_pct=approved_pct,
        executed_pct=executed_pct,
        win_rate=win_rate,
        avg_confidence=avg_conf,
        realized_today_usd=float(realized_today_raw or 0.0),
    )


# ────────────────────────────────────────────────────────────────────────────
# Phase 7.6e — Breakdown charts for /equity
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class StrategyBreakdownSlice:
    """One slice of the per-strategy donut."""
    strategy: str          # "trend" | "event"
    trade_count: int
    realized_pnl_usd: float


@dataclass(frozen=True)
class ConfidenceTierBucket:
    """One bucket of the per-confidence-tier grouped bar."""
    tier_label: str        # "0.60-0.70" | "0.70-0.80" | "0.80-0.90" | "0.90+"
    win_count: int
    loss_count: int
    realized_pnl_usd: float


@dataclass(frozen=True)
class EquityBreakdowns:
    """Bundle for /equity attribution: per-strategy donut +
    per-confidence-tier grouped bar.

    Per-venue is intentionally absent from the dataclass — when only
    one venue is active the dashboard renders an info card explaining
    Polymarket lands in Phase 7.5 instead of a 100%-slice donut.
    """
    by_strategy: list[StrategyBreakdownSlice]
    by_confidence_tier: list[ConfidenceTierBucket]


_CONFIDENCE_TIERS = [
    (0.60, 0.70, "0.60-0.70"),
    (0.70, 0.80, "0.70-0.80"),
    (0.80, 0.90, "0.80-0.90"),
    (0.90, 1.01, "0.90+"),
]


async def equity_breakdowns(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    window_hours: int | None = 24,
    now: datetime | None = None,
) -> EquityBreakdowns:
    """Compute the per-strategy + per-confidence-tier breakdowns over
    closed trades in the window.

    Strategy comes from the signal's source: trades whose
    ``signal_id`` matches a Signal with ``source == 'trend'`` are
    bucketed as "trend"; ``source == 'event'`` → "event". Trades
    with no signal_id (e.g. manual closes via Telegram) bucket as
    "manual".
    """
    t = now or datetime.now(UTC)
    cutoff = None if window_hours is None else t - timedelta(hours=window_hours)

    async with session_factory() as session:
        trade_q = select(Trade)
        if cutoff is not None:
            trade_q = trade_q.where(Trade.exit_time >= cutoff)
        trades = (await session.execute(trade_q)).scalars().all()

        # Pull all referenced signals in one round trip.
        signal_ids = [tr.signal_id for tr in trades if tr.signal_id]
        signals_by_id: dict[str, Signal] = {}
        if signal_ids:
            sig_rows = (
                await session.execute(
                    select(Signal).where(Signal.id.in_(signal_ids))
                )
            ).scalars().all()
            signals_by_id = {s.id: s for s in sig_rows}

    # Per-strategy.
    by_strategy_raw: dict[str, dict[str, float]] = {}
    for tr in trades:
        if tr.signal_id and tr.signal_id in signals_by_id:
            strategy = signals_by_id[tr.signal_id].source
        else:
            strategy = "manual"
        bucket = by_strategy_raw.setdefault(
            strategy, {"trade_count": 0, "realized_pnl_usd": 0.0},
        )
        bucket["trade_count"] += 1
        bucket["realized_pnl_usd"] += tr.realized_pnl
    by_strategy = [
        StrategyBreakdownSlice(
            strategy=k,
            trade_count=int(v["trade_count"]),
            realized_pnl_usd=float(v["realized_pnl_usd"]),
        )
        for k, v in sorted(by_strategy_raw.items())
    ]

    # Per-confidence-tier — trades whose signal has a confidence in
    # the tier. Manual trades (no signal) are skipped here since
    # they have no LLM confidence to bucket on.
    by_tier: list[ConfidenceTierBucket] = []
    for lo, hi, label in _CONFIDENCE_TIERS:
        wins = 0
        losses = 0
        realized = 0.0
        for tr in trades:
            if not tr.signal_id or tr.signal_id not in signals_by_id:
                continue
            conf = signals_by_id[tr.signal_id].confidence
            if lo <= conf < hi:
                if tr.realized_pnl > 0:
                    wins += 1
                elif tr.realized_pnl < 0:
                    losses += 1
                realized += tr.realized_pnl
        by_tier.append(ConfidenceTierBucket(
            tier_label=label,
            win_count=wins,
            loss_count=losses,
            realized_pnl_usd=realized,
        ))

    return EquityBreakdowns(
        by_strategy=by_strategy,
        by_confidence_tier=by_tier,
    )


# ────────────────────────────────────────────────────────────────────────────
# Phase 7.6e — KPI hero band for /equity (parity with /proposals)
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class EquityKPIBand:
    """Top-of-page KPI strip for /equity. Eight primary statistics
    spanning the page above the TradingView curve.

    `sharpe` and `max_drawdown_pct` are derived from the
    equity-snapshot series in the window; the rest come from closed
    trades. All ratios are fractions (x100 for display)."""

    window_label: str
    total_return_pct: float    # (last_equity - first_equity) / first_equity
    sharpe: float | None       # annualised; None when <2 snapshots / zero vol
    max_drawdown_pct: float    # most negative peak-to-trough in the window
    win_rate: float            # wins / total closed (0..1)
    profit_factor: float | None  # gross profit / gross loss; None = no losses
    trade_count: int
    avg_win_usd: float
    avg_loss_usd: float        # positive magnitude


async def equity_kpis(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    window_hours: int | None = 24,
    now: datetime | None = None,
) -> EquityKPIBand:
    """Compute the eight /equity hero KPIs over the window.

    Sharpe is annualised from snapshot-to-snapshot simple returns:
    ``mean / stdev * sqrt(periods_per_year)`` where
    ``periods_per_year`` is inferred from the median spacing between
    snapshots (so it's correct whether snapshots are 1-min in prod
    or 1-hour in the demo seed). Returns None when there are fewer
    than two snapshots or volatility is zero (flat curve)."""
    import math
    import statistics

    t = now or datetime.now(UTC)
    if window_hours is None:
        cutoff = None
        label = "all"
    else:
        cutoff = t - timedelta(hours=window_hours)
        label = _canonical_window_label(window_hours)

    async with session_factory() as session:
        snap_q = select(EquitySnapshot).order_by(EquitySnapshot.timestamp)
        if cutoff is not None:
            snap_q = snap_q.where(EquitySnapshot.timestamp >= cutoff)
        snaps = (await session.execute(snap_q)).scalars().all()

        trade_q = select(Trade)
        if cutoff is not None:
            trade_q = trade_q.where(Trade.exit_time >= cutoff)
        trades = (await session.execute(trade_q)).scalars().all()

    # Total return + max drawdown from the equity series.
    total_return = 0.0
    max_dd = 0.0
    sharpe: float | None = None
    if len(snaps) >= 2:
        first_eq = float(snaps[0].equity)
        last_eq = float(snaps[-1].equity)
        if first_eq > 0:
            total_return = (last_eq - first_eq) / first_eq

        peak = float(snaps[0].equity)
        for s in snaps:
            eq = float(s.equity)
            if eq > peak:
                peak = eq
            if peak > 0:
                dd = (eq - peak) / peak
                if dd < max_dd:
                    max_dd = dd

        rets: list[float] = []
        for prev, cur in pairwise(snaps):
            pe = float(prev.equity)
            if pe > 0:
                rets.append((float(cur.equity) - pe) / pe)
        if len(rets) >= 2:
            mean_r = statistics.fmean(rets)
            stdev_r = statistics.pstdev(rets)
            if stdev_r > 0:
                deltas = [
                    (b.timestamp - a.timestamp).total_seconds()
                    for a, b in pairwise(snaps)
                ]
                med_delta = statistics.median(deltas) if deltas else 0.0
                if med_delta > 0:
                    periods_per_year = (365.0 * 24 * 3600) / med_delta
                    sharpe = (mean_r / stdev_r) * math.sqrt(periods_per_year)

    wins = [tr for tr in trades if tr.realized_pnl > 0]
    losses = [tr for tr in trades if tr.realized_pnl < 0]
    total_count = len(trades)
    win_rate = (len(wins) / total_count) if total_count else 0.0
    avg_win = (
        sum(tr.realized_pnl for tr in wins) / len(wins) if wins else 0.0
    )
    avg_loss = (
        sum(abs(tr.realized_pnl) for tr in losses) / len(losses)
        if losses else 0.0
    )
    gross_profit = sum(tr.realized_pnl for tr in wins)
    gross_loss = sum(abs(tr.realized_pnl) for tr in losses)
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else None

    return EquityKPIBand(
        window_label=label,
        total_return_pct=total_return,
        sharpe=sharpe,
        max_drawdown_pct=max_dd,
        win_rate=win_rate,
        profit_factor=profit_factor,
        trade_count=total_count,
        avg_win_usd=avg_win,
        avg_loss_usd=avg_loss,
    )


__all__ = [
    "AccountSummary",
    "AlertRow",
    "BotStatusDetail",
    "ConfidenceTierBucket",
    "EquityAggregate",
    "EquityBreakdowns",
    "EquityKPIBand",
    "OpenPositionRow",
    "ProposalFunnel",
    "ProposalKPIBand",
    "ReasonCodeFrequency",
    "ReconciliationTick",
    "RiskFilteredProposal",
    "SparklinePoint",
    "StrategyBreakdownSlice",
    "account_summary",
    "bot_status_detail",
    "equity_aggregate",
    "equity_breakdowns",
    "equity_kpis",
    "equity_sparkline",
    "open_positions",
    "proposal_funnel",
    "proposal_kpi_band",
    "reason_code_frequencies",
    "risk_filtered_proposals",
]

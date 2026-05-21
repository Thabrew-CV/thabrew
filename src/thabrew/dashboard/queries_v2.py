"""Read-only queries for the Phase 7.6e v2 dashboard.

Kept separate from ``queries.py`` so v1 stays untouched while v2 is in
flight. v2 reuses v1 queries where they already do the right thing; the
helpers here add the things v2 needs that v1 lacked:

  * paper-only filtering on the equity series (uses the new
    ``EquitySnapshot.paper`` column from migration a4f8e1c9d702).
  * a unified time-ordered ``event_log`` (signals, trades, system_events).
  * Phase-9 unlock progress (paper trade count + aggregate EV + risk-rail
    bypass count) — the visual heart of the LIVE column's gated panel.
  * pure ``whats_at_risk`` math (min/max if every open stop/TP fires).
  * a plain-English ``today_narrative`` summary line.

All functions are sync-pure or async-readonly. No mutations. Mirrors v1
patterns: dataclasses, optional ``now`` for testability, defensive
defaults.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.dashboard.queries import OpenPositionRow
from thabrew.storage.models import (
    EquitySnapshot,
    LLMCall,
    Position,
    Signal,
    SystemEvent,
    Trade,
)

# ────────────────────────────────────────────────────────────────────────────
# v2 § Paper-filtered equity sparkline
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PaperSparklinePoint:
    ts: datetime
    equity: float


async def paper_equity_sparkline(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    window_hours: int = 720,
    now: datetime | None = None,
    max_points: int = 500,
    paper: bool = True,
) -> list[PaperSparklinePoint]:
    """Equity series for the v2 equity curve, filtered by mode.

    `paper=True` (default) returns simulator snapshots; `paper=False`
    returns live-money snapshots. The /v2 view passes the flag matching
    the dashboard's mode so the live dashboard plots the live curve and
    the paper dashboard plots the paper curve. Before this was
    parameterised the function hardcoded `paper=True`, so the live
    dashboard's equity chart always rendered "No live equity yet" even
    when live snapshots existed.
    """
    t = now or datetime.now(UTC)
    cutoff = t - timedelta(hours=window_hours)
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(EquitySnapshot)
                .where(EquitySnapshot.timestamp >= cutoff)
                .where(EquitySnapshot.paper.is_(paper))
                .order_by(EquitySnapshot.timestamp)
            )
        ).scalars().all()
    if len(rows) > max_points:
        stride = (len(rows) + max_points - 1) // max_points
        rows = list(rows)[::stride]
    return [PaperSparklinePoint(ts=r.timestamp, equity=float(r.equity)) for r in rows]


# ────────────────────────────────────────────────────────────────────────────
# v2 § "What's at risk right now" — pure math over open positions
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class WhatsAtRisk:
    """Per-book worst/best case if every open position resolves at its
    pre-attached stop / take-profit today. Pure dollar amounts; the
    template renders the % of equity context."""

    worst_case_usd: float        # negative
    best_case_usd: float         # positive
    position_count: int


def whats_at_risk(positions: list[OpenPositionRow]) -> WhatsAtRisk:
    """Compute the symmetric "if all stops fire" / "if all TPs fire"
    dollar outcomes from the open-positions snapshot. Pure + sync, so
    it is fixture-unit-testable with zero DB.

    For each long position: worst = (stop - entry)*qty (negative if
    stop is below entry); best = (tp - entry)*qty (positive if tp is
    above entry). For shorts: stop is ABOVE entry so worst =
    (entry - stop)*qty (negative); tp is BELOW entry so best =
    (entry - tp)*qty (positive). This intentionally ignores fees — the
    venture book's dollar-edge math is robust to the fee margin at
    typical position sizes.
    """
    worst = 0.0
    best = 0.0
    for p in positions:
        if p.side == "long":
            worst += (p.stop_price - p.entry_price) * p.quantity
            best  += (p.tp_price   - p.entry_price) * p.quantity
        else:  # short
            worst += (p.entry_price - p.stop_price) * p.quantity
            best  += (p.entry_price - p.tp_price)   * p.quantity
    # worst should be negative-or-zero, best positive-or-zero; if a
    # position is already underwater past its stop the math reflects it.
    return WhatsAtRisk(
        worst_case_usd=round(worst, 4),
        best_case_usd=round(best, 4),
        position_count=len(positions),
    )


# ────────────────────────────────────────────────────────────────────────────
# v2 § Phase-9 unlock progress (LIVE-column visual hero)
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Phase9Progress:
    """Three gates that must clear before live trading unlocks.
    Mirrors the foundation charter §3 falsification bar + the v2
    mockup's visual unlock meter."""

    paper_trades_closed: int
    paper_trades_required: int          # 30 per docs/07 Phase 8 acceptance
    aggregate_ev_usd: float
    aggregate_ev_met: bool               # >= 0 over the window
    risk_bypass_count: int               # must remain 0
    risk_bypass_met: bool                # == 0

    @property
    def all_met(self) -> bool:
        return (
            self.paper_trades_closed >= self.paper_trades_required
            and self.aggregate_ev_met
            and self.risk_bypass_met
        )


_PAPER_TRADES_REQUIRED = 30  # docs/07 Phase 8 acceptance gate


async def phase9_progress(
    session_factory: async_sessionmaker[AsyncSession],
) -> Phase9Progress:
    """Read the three Phase-9 unlock gates.

    Paper trades closed: count of ``trades`` rows with ``paper=True``.
    Aggregate EV: sum of realized_pnl over those same rows.
    Risk-rail bypass: deliberately 0 for now. There is no dedicated
    'bypass' event kind in the codebase because the design forbids
    bypass branches outright (CLAUDE.md → Forbidden behaviors). If a
    future commit ever adds such a path it must also emit a
    ``kind='risk_bypass'`` SystemEvent; this query then becomes
    ``SystemEvent.kind == 'risk_bypass'``. Until then, 0 is correct.
    """
    async with session_factory() as session:
        paper_closed = (
            await session.execute(
                select(func.count())
                .select_from(Trade)
                .where(Trade.paper.is_(True))
            )
        ).scalar_one()

        agg_ev_raw = (
            await session.execute(
                select(func.coalesce(func.sum(Trade.realized_pnl), 0.0))
                .where(Trade.paper.is_(True))
            )
        ).scalar_one()

        bypass_count = (
            await session.execute(
                select(func.count())
                .select_from(SystemEvent)
                .where(SystemEvent.kind == "risk_bypass")
            )
        ).scalar_one()

    agg_ev = float(agg_ev_raw or 0.0)
    return Phase9Progress(
        paper_trades_closed=int(paper_closed),
        paper_trades_required=_PAPER_TRADES_REQUIRED,
        aggregate_ev_usd=agg_ev,
        aggregate_ev_met=(agg_ev >= 0.0),
        risk_bypass_count=int(bypass_count),
        risk_bypass_met=(int(bypass_count) == 0),
    )


# ────────────────────────────────────────────────────────────────────────────
# v2 § Unified event log — last N items across signals / trades / system
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class EventLogEntry:
    ts: datetime
    kind: str           # "scan" | "llm" | "position" | "trade" | "alert" | "reconcile"
    severity: str       # "info" | "warn" | "error"
    message: str


_EVENT_LOG_LIMIT = 10


async def event_log(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    limit: int = _EVENT_LOG_LIMIT,
) -> list[EventLogEntry]:
    """Merge the most recent items from ``system_events``,
    ``llm_calls``, and ``trades`` into one chronological feed.

    Deliberately lightweight — pulls ``limit`` from each source then
    sorts in Python so we avoid a UNION query and don't lock SQLite for
    long. Acceptable for the 'last 10' panel; if N grows past ~50 we'd
    push the merge to SQL.
    """
    async with session_factory() as session:
        sys_rows = (
            await session.execute(
                select(SystemEvent)
                .order_by(desc(SystemEvent.ts))
                .limit(limit)
            )
        ).scalars().all()
        llm_rows = (
            await session.execute(
                select(LLMCall)
                .order_by(desc(LLMCall.timestamp))
                .limit(limit)
            )
        ).scalars().all()
        trade_rows = (
            await session.execute(
                select(Trade)
                .order_by(desc(Trade.exit_time))
                .limit(limit)
            )
        ).scalars().all()

    merged: list[EventLogEntry] = []
    for r in sys_rows:
        payload = r.payload if isinstance(r.payload, dict) else {}
        msg = str(payload.get("message") or f"{r.kind} tick")
        merged.append(EventLogEntry(
            ts=r.ts, kind=r.kind, severity=r.severity, message=msg,
        ))
    for r in llm_rows:
        merged.append(EventLogEntry(
            ts=r.timestamp, kind="llm", severity="info",
            message=f"LLM call · ${float(r.cost_usd):.4f} · {r.purpose}",
        ))
    for r in trade_rows:
        sign = "+" if r.realized_pnl >= 0 else "-"
        merged.append(EventLogEntry(
            ts=r.exit_time, kind="trade", severity="info",
            message=(
                f"Trade closed · {r.symbol} {r.side} · {r.exit_reason} · "
                f"{sign}${abs(float(r.realized_pnl)):.2f}"
            ),
        ))
    merged.sort(key=lambda e: e.ts, reverse=True)
    return merged[:limit]


# ────────────────────────────────────────────────────────────────────────────
# v2 § Trade-activity feed — mirrors the Telegram trade notifications
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class TradeFeedEntry:
    """One Telegram-style trade-activity line for the dashboard feed."""

    ts: datetime
    icon: str            # emoji matching the Telegram style
    headline: str        # e.g. "Opened LONG BTC"
    detail: str          # e.g. "entry $80,150 · conf 0.82"
    tone: str            # "pos" | "neg" | "neutral"


async def trade_feed(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    paper: bool,
    limit: int = 20,
) -> list[TradeFeedEntry]:
    """Telegram-mirror feed: opens (current positions), closes (trades),
    and halt/auto-execute system events, newest first.

    `paper` selects the book so the live dashboard shows live trades and
    the paper dashboard shows paper trades.
    """
    entries: list[TradeFeedEntry] = []
    async with session_factory() as session:
        open_rows = (
            await session.execute(
                select(Position)
                .where(Position.paper.is_(paper))
                .order_by(desc(Position.entry_time))
                .limit(limit)
            )
        ).scalars().all()
        closed_rows = (
            await session.execute(
                select(Trade)
                .where(Trade.paper.is_(paper))
                .order_by(desc(Trade.exit_time))
                .limit(limit)
            )
        ).scalars().all()
        # Only genuine safety-halt events belong in the operator's trade
        # feed. Internal 'alert' chatter (approval_recheck_failed,
        # auto_executing pre-flight, budget warnings) is noise here —
        # actual executions surface as "Opened" rows from `positions`
        # and "Closed" rows from `trades`, which is the truthful source.
        sys_rows = (
            await session.execute(
                select(SystemEvent)
                .where(SystemEvent.kind.in_(("halt", "drawdown", "daily_loss")))
                .order_by(desc(SystemEvent.ts))
                .limit(limit)
            )
        ).scalars().all()

    for p in open_rows:
        side = str(p.side).upper()
        entries.append(TradeFeedEntry(
            ts=p.entry_time,
            icon="\U0001F7E2" if p.side == "long" else "\U0001F534",  # 🟢/🔴
            headline=f"Opened {side} {p.symbol}",
            detail=(
                f"entry ${float(p.entry_price):,.2f} · {float(p.leverage):.0f}x"
                f" · stop ${float(p.current_stop_price):,.2f}"
                if p.current_stop_price else
                f"entry ${float(p.entry_price):,.2f} · {float(p.leverage):.0f}x"
            ),
            tone="pos" if p.side == "long" else "neg",
        ))

    for t in closed_rows:
        pnl = float(t.realized_pnl or 0.0)
        sign = "+" if pnl >= 0 else "-"
        entries.append(TradeFeedEntry(
            ts=t.exit_time,
            icon="✅" if pnl >= 0 else "\U0001F6D1",  # ✅/🛑
            headline=f"Closed {t.symbol} {str(t.side).upper()}",
            detail=f"{t.exit_reason} · {sign}${abs(pnl):,.2f}",
            tone="pos" if pnl >= 0 else "neg",
        ))

    for s in sys_rows:
        payload = s.payload if isinstance(s.payload, dict) else {}
        msg = str(payload.get("message") or f"{s.kind}")
        entries.append(TradeFeedEntry(
            ts=s.ts,
            icon="⚠️",  # ⚠️
            headline=msg[:80],
            detail=s.kind,
            tone="neg" if s.severity == "error" else "neutral",
        ))

    entries.sort(key=lambda e: e.ts, reverse=True)
    return entries[:limit]


# ────────────────────────────────────────────────────────────────────────────
# v2 § Strategy attribution — per-strategy closed-trade P&L
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class StrategyStat:
    """Closed-trade aggregates for one strategy source."""

    source: str          # "event" | "market_sweep" | "trend" | ...
    label: str           # operator-facing name
    trades: int
    total_pnl_usd: float
    wins: int
    win_rate: float


# Map raw Signal.source tags to operator-facing strategy names.
_SOURCE_LABELS: dict[str, str] = {
    "event": "News event router",
    "market_sweep": "Proactive market sweep",
    "trend": "Trend bot (retired)",
}


async def strategy_attribution(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    paper: bool,
) -> list[StrategyStat]:
    """Per-strategy closed-trade P&L, by joining trades to their parent
    signal's `source`. Drives the "which engine makes money" panel —
    central to the capital-follows-proven-edge doctrine. Empty until
    trades close; structured so it populates automatically.
    """
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(Signal.source, Trade.realized_pnl)
                .join(Trade, Trade.signal_id == Signal.id)
                .where(Trade.paper.is_(paper))
            )
        ).all()

    agg: dict[str, dict[str, float]] = {}
    for source, pnl in rows:
        src = source or "unknown"
        bucket = agg.setdefault(src, {"trades": 0, "pnl": 0.0, "wins": 0})
        bucket["trades"] += 1
        bucket["pnl"] += float(pnl or 0.0)
        if (pnl or 0.0) > 0:
            bucket["wins"] += 1

    out: list[StrategyStat] = []
    for src, b in agg.items():
        trades = int(b["trades"])
        out.append(StrategyStat(
            source=src,
            label=_SOURCE_LABELS.get(src, src),
            trades=trades,
            total_pnl_usd=b["pnl"],
            wins=int(b["wins"]),
            win_rate=(b["wins"] / trades) if trades else 0.0,
        ))
    out.sort(key=lambda s: s.total_pnl_usd, reverse=True)
    return out


# ────────────────────────────────────────────────────────────────────────────
# v2 § "Right now" tile — current scan/LLM activity
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class RightNow:
    """The "what is the bot doing this very moment" tile."""

    last_scan_at: datetime | None
    last_scan_items_polled: int
    last_scan_items_kept: int
    last_llm_cost_usd: float
    last_llm_at: datetime | None


async def right_now(
    session_factory: async_sessionmaker[AsyncSession],
) -> RightNow:
    """Pulls the latest 'scanner' SystemEvent and the latest event_analysis
    LLMCall. When neither exists yet (cold boot), every field is None / 0
    — the template renders a friendly "no scans yet" copy."""
    async with session_factory() as session:
        scan_row = (
            await session.execute(
                select(SystemEvent)
                .where(SystemEvent.kind == "scanner")
                .order_by(desc(SystemEvent.ts))
                .limit(1)
            )
        ).scalar_one_or_none()
        llm_row = (
            await session.execute(
                select(LLMCall)
                .where(LLMCall.purpose == "event_analysis")
                .order_by(desc(LLMCall.timestamp))
                .limit(1)
            )
        ).scalar_one_or_none()

    polled = kept = 0
    last_at = None
    if scan_row is not None:
        payload = scan_row.payload if isinstance(scan_row.payload, dict) else {}
        polled = int(payload.get("items_polled") or 0)
        kept = int(payload.get("proposals_emitted") or 0)
        last_at = scan_row.ts

    return RightNow(
        last_scan_at=last_at,
        last_scan_items_polled=polled,
        last_scan_items_kept=kept,
        last_llm_cost_usd=float(llm_row.cost_usd) if llm_row else 0.0,
        last_llm_at=llm_row.timestamp if llm_row else None,
    )


__all__ = [
    "EventLogEntry",
    "PaperSparklinePoint",
    "Phase9Progress",
    "RightNow",
    "WhatsAtRisk",
    "event_log",
    "paper_equity_sparkline",
    "phase9_progress",
    "right_now",
    "whats_at_risk",
]

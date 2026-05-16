"""View-formatters for Telegram commands and the dashboard.

Each function takes a session factory + optional args and returns a
human-readable string. Pure async-IO — no Telegram or rich dependency.
The Telegram handlers and the dashboard both call these.

Keeping these as pure functions means we can unit-test the formatting
directly with DB fixtures, without spinning up Telegram in tests.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.storage.models import (
    BotState,
    BotStatus,
    EquitySnapshot,
    LLMCall,
    Position,
    Trade,
)

SessionFactory = async_sessionmaker[AsyncSession] | Callable[[], Any]


async def render_status(session_factory: SessionFactory) -> str:
    """`/status` — equity, position count, today's P&L, bot status."""
    async with session_factory() as session:
        # Latest equity snapshot.
        eq_row = (await session.execute(
            select(EquitySnapshot).order_by(desc(EquitySnapshot.timestamp)).limit(1)
        )).scalar_one_or_none()
        # Position count.
        pos_count = (await session.execute(
            select(func.count()).select_from(Position)
        )).scalar_one()
        # Today's realized P&L (sum of closed trades since UTC midnight).
        start_of_day = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        today_pnl = (await session.execute(
            select(func.coalesce(func.sum(Trade.realized_pnl), 0.0))
            .where(Trade.exit_time >= start_of_day)
        )).scalar_one()
        # Bot state.
        state = await session.get(BotState, 1)

    status_str = state.status if state else BotStatus.RUNNING.value
    halt_reason = f" ({state.halt_reason})" if state and state.halt_reason else ""
    today_pnl_str = _format_signed_dollars(today_pnl)
    if eq_row is None:
        return (
            "thabrew status\n"
            f"  bot:       {status_str}{halt_reason}\n"
            "  equity:    no snapshots yet\n"
            f"  positions: {pos_count} open\n"
            f"  today P&L: {today_pnl_str}"
        )
    return (
        "thabrew status\n"
        f"  bot:       {status_str}{halt_reason}\n"
        f"  equity:    ${eq_row.equity:,.2f} (avail ${eq_row.available_balance:,.2f})\n"
        f"  unrealised:{_format_signed_dollars(eq_row.unrealized_pnl)}\n"
        f"  HWM:       ${eq_row.high_water_mark:,.2f}\n"
        f"  positions: {pos_count} open\n"
        f"  today P&L: {today_pnl_str}"
    )


async def render_positions(session_factory: SessionFactory) -> str:
    """`/positions` — list open positions across venues."""
    async with session_factory() as session:
        rows = (await session.execute(
            select(Position).order_by(Position.venue, Position.symbol)
        )).scalars().all()

    if not rows:
        return "No open positions."

    lines = ["Open positions:"]
    for p in rows:
        notional = p.quantity * p.entry_price
        lines.append(
            f"  {p.venue:11} {p.symbol:10} {p.side:>5} "
            f"qty={p.quantity:.6g}  entry=${p.entry_price:,.4f}  "
            f"notional=${notional:,.2f}  lev={p.leverage:.1f}x  "
            f"stop=${p.current_stop_price:,.4f}  tp=${p.current_tp_price:,.4f}"
        )
    return "\n".join(lines)


async def render_pnl(
    session_factory: SessionFactory, window: str = "day"
) -> str:
    """`/pnl [day|week|month]` — realized P&L for the window."""
    if window not in ("day", "week", "month"):
        return f"unknown window {window!r}. use day | week | month."
    now = datetime.now(UTC)
    if window == "day":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    elif window == "week":
        start = now - timedelta(days=7)
    else:
        start = now - timedelta(days=30)

    async with session_factory() as session:
        agg = (await session.execute(
            select(
                func.count().label("n"),
                func.coalesce(func.sum(Trade.realized_pnl), 0.0).label("pnl"),
                func.coalesce(func.avg(Trade.realized_pnl), 0.0).label("avg"),
            ).where(Trade.exit_time >= start)
        )).one()

        wins = (await session.execute(
            select(func.count()).select_from(Trade)
            .where(Trade.exit_time >= start, Trade.realized_pnl > 0)
        )).scalar_one()

    n = agg.n
    if n == 0:
        return f"P&L ({window}): no closed trades in window since {start.date()}."
    win_rate = wins / n
    total_str = _format_signed_dollars(agg.pnl)
    avg_str = _format_signed_dollars(agg.avg)
    return (
        f"P&L ({window}, since {start.date()}):\n"
        f"  trades:   {n}\n"
        f"  total:    {total_str}\n"
        f"  avg/trade:{avg_str}\n"
        f"  win rate: {win_rate:.1%} ({wins}/{n})"
    )


def _format_signed_dollars(amount: float) -> str:
    """Format `+$25.00` / `-$5.00` (sign before the dollar)."""
    sign = "+" if amount >= 0 else "-"
    return f"{sign}${abs(amount):,.2f}"


async def render_trades(
    session_factory: SessionFactory, n: int = 10
) -> str:
    """`/trades [n]` — last N closed trades."""
    n = max(1, min(n, 50))
    async with session_factory() as session:
        rows = (await session.execute(
            select(Trade).order_by(desc(Trade.exit_time)).limit(n)
        )).scalars().all()

    if not rows:
        return "No closed trades yet."
    lines = [f"Last {len(rows)} trades:"]
    for t in rows:
        lines.append(
            f"  {t.exit_time.strftime('%Y-%m-%d %H:%M')}  "
            f"{t.venue:11} {t.symbol:10} {t.side:>5}  "
            f"{_format_signed_dollars(t.realized_pnl)}  ({t.exit_reason})"
        )
    return "\n".join(lines)


async def render_budget(session_factory: SessionFactory) -> str:
    """`/budget` — today's LLM API spend (Phase 7+; reports $0 until then)."""
    start_of_day = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    async with session_factory() as session:
        agg = (await session.execute(
            select(
                func.count().label("n"),
                func.coalesce(func.sum(LLMCall.cost_usd), 0.0).label("cost"),
            ).where(LLMCall.timestamp >= start_of_day)
        )).one()
    return (
        f"LLM budget (today, since {start_of_day.date()}):\n"
        f"  calls:    {agg.n}\n"
        f"  spend:    ${agg.cost:,.4f}"
    )


async def render_redemptions(session_factory: SessionFactory) -> str:
    """`/redemptions` — pending Polymarket redemptions. Phase 7.5+."""
    # Polymarket positions table doesn't exist yet (Phase 7.5). Until
    # then this command is a stub.
    return "Polymarket integration not yet active. Redemptions unavailable."


async def render_dashboard(session_factory: SessionFactory) -> str:
    """One-page snapshot for `python -m thabrew.monitoring.dashboard`."""
    sections = [
        await render_status(session_factory),
        "",
        await render_positions(session_factory),
        "",
        await render_pnl(session_factory, window="day"),
        "",
        await render_trades(session_factory, n=5),
    ]
    return "\n".join(sections)

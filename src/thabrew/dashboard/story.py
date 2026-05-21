"""Per-trade story — the spine of the operator learning instrument.

docs/09-control-center.md makes the *per-trade story* the primary way the
operator learns. Every trade (open or closed) is told as a 4-beat
narrative in plain English:

  1. WHY      — the AI's catalyst + thesis + confidence + what we risked
  2. THE BET  — if it wins +$X · most you can lose -$Y · where it is now
  3. WHAT     — (closed) thesis right/wrong, capped as planned
  4. TAKEAWAY — (closed) the one-line lesson

This module is the single source of those stories, reused by The Book,
The Brain, and The Learn journal. The beat-builders are PURE (plain
in/out, fixture-testable); the async fetchers join positions/trades to
their originating signal and assemble the stories.

No money path here — read-only narration.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.dashboard.queries import OpenPositionRow, open_positions
from thabrew.storage.models import Signal, Trade

# Operator-facing strategy names (mirrors queries_v2._SOURCE_LABELS).
_SOURCE_LABELS: dict[str, str] = {
    "event": "News event router",
    "market_sweep": "Proactive market sweep",
    "polymarket_arb": "Polymarket arbitrage",
    "trend": "Trend bot (retired)",
}


# ────────────────────────────────────────────────────────────────────────────
# Plain-language formatting helpers (pure)
# ────────────────────────────────────────────────────────────────────────────


def money(x: float) -> str:
    """USD with a real minus sign and thousands separators. -$1,234.56."""
    sign = "-" if x < 0 else ""
    return f"{sign}${abs(x):,.2f}"


def price(x: float) -> str:
    """Adaptive price formatting: big numbers lose decimals, small keep them."""
    ax = abs(x)
    if ax >= 1000:
        return f"${x:,.0f}"
    if ax >= 1:
        return f"${x:,.2f}"
    return f"${x:,.4f}"


def direction_plain(side: str) -> str:
    return "betting it goes UP" if side == "long" else "betting it goes DOWN"


def win_and_loss(
    side: str, entry: float, stop: float, tp: float, quantity: float,
) -> tuple[float, float]:
    """(win_usd, max_loss_usd) if TP / stop fires. max_loss is negative."""
    if side == "long":
        win = (tp - entry) * quantity
        loss = (stop - entry) * quantity
    else:
        win = (entry - tp) * quantity
        loss = (entry - stop) * quantity
    return round(win, 2), round(loss, 2)


def progress_to_tp(
    side: str, stop: float, tp: float, mark: float | None,
) -> float | None:
    """Where the live price sits on the stop->TP track, as 0..1.
    0.0 = sitting on the stop (danger), 1.0 = at the take-profit (win).
    Drives the glanceable gauge bar. None when no live mark."""
    if mark is None:
        return None
    if side == "long":
        denom = tp - stop
        p = (mark - stop) / denom if denom else 0.0
    else:
        denom = stop - tp
        p = (stop - mark) / denom if denom else 0.0
    return max(0.0, min(1.0, round(p, 4)))


# ────────────────────────────────────────────────────────────────────────────
# Story object
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class TradeStory:
    symbol: str
    venue: str
    direction: str               # "long" | "short"
    direction_plain: str         # "betting it goes UP"
    status: str                  # "open" | "closed"
    entry_price: float
    stop_price: float
    tp_price: float
    quantity: float
    win_usd: float               # +$ if TP fires
    max_loss_usd: float          # minus-$ if stop fires (negative)
    current_pnl_usd: float | None
    current_mark: float | None
    confidence: float | None
    strategy_label: str | None
    thesis: str | None
    catalyst: str | None
    beat_why: str
    beat_bet: str
    beat_outcome: str | None     # closed only
    beat_takeaway: str | None    # closed only
    when: datetime | None = None
    # Glanceable gauge: 0..1 along the stop->TP track (open positions).
    progress_to_tp: float | None = None


# ────────────────────────────────────────────────────────────────────────────
# Beat builders (pure)
# ────────────────────────────────────────────────────────────────────────────


def beat_why(
    *,
    symbol: str,
    side: str,
    thesis: str | None,
    catalyst: str | None,
    confidence: float | None,
    max_loss_usd: float,
) -> str:
    up_down = "UP" if side == "long" else "DOWN"
    conf = f"{confidence:.0%}" if confidence is not None else "an unstated"
    cat = (catalyst or "a market signal").strip().rstrip(".")
    th = (thesis or "the setup looked favourable").strip()
    if not th.endswith("."):
        th += "."
    return (
        f"The AI spotted {cat}. It bet {symbol} would go {up_down} because "
        f"{th} It was {conf} confident, risking up to {money(abs(max_loss_usd))}."
    )


def beat_bet(
    *,
    symbol: str,
    stop_price: float,
    tp_price: float,
    win_usd: float,
    max_loss_usd: float,
    current_pnl_usd: float | None,
) -> str:
    base = (
        f"If it wins ({symbol} reaches {price(tp_price)}) you make "
        f"+{money(win_usd)}. The most you can lose ({symbol} at "
        f"{price(stop_price)}) is {money(max_loss_usd)} — the bot exits "
        f"automatically. "
    )
    if current_pnl_usd is None:
        return base + "Live price isn't available this moment."
    word = "up" if current_pnl_usd >= 0 else "down"
    return base + f"Right now you're {word} {money(abs(current_pnl_usd))}."


def beat_outcome(*, symbol: str, realized_pnl: float, exit_reason: str) -> str:
    if realized_pnl >= 0:
        return (
            f"{symbol} closed in profit — the thesis played out. "
            f"You made +{money(realized_pnl)} ({exit_reason})."
        )
    return (
        f"{symbol} closed at a loss — the thesis didn't play out. "
        f"You lost {money(realized_pnl)}, capped as planned ({exit_reason}). "
        f"The safety net did its job."
    )


def beat_takeaway(*, realized_pnl: float, exit_reason: str) -> str:
    reason = (exit_reason or "").lower()
    if "tp" in reason or "take" in reason or realized_pnl >= 0:
        return "Lesson: the setup resolved in our favour — a win for the thesis."
    if "stop" in reason:
        return "Lesson: the stop capped the loss exactly as designed — no surprise damage."
    if "drawdown" in reason or "halt" in reason:
        return "Lesson: a safety halt closed this — protection over P&L."
    return "Lesson: every closed trade sharpens the edge — note what changed."


# ────────────────────────────────────────────────────────────────────────────
# Story assembly (pure, given the inputs)
# ────────────────────────────────────────────────────────────────────────────


def open_story_from_row(
    row: OpenPositionRow,
    *,
    thesis: str | None,
    catalyst: str | None,
    confidence: float | None,
    source: str | None,
) -> TradeStory:
    win, loss = win_and_loss(
        row.side, row.entry_price, row.stop_price, row.tp_price, row.quantity,
    )
    pnl = row.unrealized_pnl_usd if row.current_mark is not None else None
    return TradeStory(
        symbol=row.symbol,
        venue=row.venue,
        direction=row.side,
        direction_plain=direction_plain(row.side),
        status="open",
        entry_price=row.entry_price,
        stop_price=row.stop_price,
        tp_price=row.tp_price,
        quantity=row.quantity,
        win_usd=win,
        max_loss_usd=loss,
        current_pnl_usd=pnl,
        current_mark=row.current_mark,
        confidence=confidence,
        strategy_label=_SOURCE_LABELS.get(source or "", source),
        thesis=thesis,
        catalyst=catalyst,
        beat_why=beat_why(
            symbol=row.symbol, side=row.side, thesis=thesis, catalyst=catalyst,
            confidence=confidence, max_loss_usd=loss,
        ),
        beat_bet=beat_bet(
            symbol=row.symbol, stop_price=row.stop_price, tp_price=row.tp_price,
            win_usd=win, max_loss_usd=loss, current_pnl_usd=pnl,
        ),
        beat_outcome=None,
        beat_takeaway=None,
        progress_to_tp=progress_to_tp(
            row.side, row.stop_price, row.tp_price, row.current_mark,
        ),
    )


def closed_story_from_trade(
    trade: Trade,
    *,
    thesis: str | None,
    catalyst: str | None,
    confidence: float | None,
    source: str | None,
) -> TradeStory:
    win, loss = win_and_loss(
        trade.side, trade.entry_price, trade.entry_price, trade.exit_price,
        trade.quantity,
    )
    realized = float(trade.realized_pnl or 0.0)
    return TradeStory(
        symbol=trade.symbol,
        venue=trade.venue,
        direction=trade.side,
        direction_plain=direction_plain(trade.side),
        status="closed",
        entry_price=trade.entry_price,
        stop_price=trade.entry_price,   # historical stop not retained on Trade
        tp_price=trade.exit_price,
        quantity=trade.quantity,
        win_usd=win,
        max_loss_usd=loss,
        current_pnl_usd=realized,
        current_mark=trade.exit_price,
        confidence=confidence,
        strategy_label=_SOURCE_LABELS.get(source or "", source),
        thesis=thesis,
        catalyst=catalyst,
        beat_why=beat_why(
            symbol=trade.symbol, side=trade.side, thesis=thesis,
            catalyst=catalyst, confidence=confidence, max_loss_usd=loss,
        ),
        beat_bet=beat_bet(
            symbol=trade.symbol, stop_price=trade.entry_price,
            tp_price=trade.exit_price, win_usd=win, max_loss_usd=loss,
            current_pnl_usd=realized,
        ),
        beat_outcome=beat_outcome(
            symbol=trade.symbol, realized_pnl=realized,
            exit_reason=trade.exit_reason,
        ),
        beat_takeaway=beat_takeaway(
            realized_pnl=realized, exit_reason=trade.exit_reason,
        ),
        when=trade.exit_time,
    )


# ────────────────────────────────────────────────────────────────────────────
# Signal-payload helper
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _SignalInfo:
    thesis: str | None
    catalyst: str | None
    confidence: float | None
    source: str | None


def _parse_signal(sig: Signal | None) -> _SignalInfo:
    if sig is None:
        return _SignalInfo(None, None, None, None)
    payload: dict[str, Any] = {}
    raw = sig.payload
    if isinstance(raw, dict):
        payload = raw
    elif isinstance(raw, str):
        try:
            payload = json.loads(raw)
        except (ValueError, TypeError):
            payload = {}
    return _SignalInfo(
        thesis=payload.get("thesis"),
        catalyst=payload.get("catalyst"),
        confidence=float(sig.confidence) if sig.confidence is not None else None,
        source=sig.source,
    )


# ────────────────────────────────────────────────────────────────────────────
# Async fetchers — join positions/trades to their originating signal
# ────────────────────────────────────────────────────────────────────────────


async def _signals_by_id(
    session: AsyncSession, ids: list[str],
) -> dict[str, Signal]:
    if not ids:
        return {}
    rows = (
        await session.execute(select(Signal).where(Signal.id.in_(ids)))
    ).scalars().all()
    return {r.id: r for r in rows}


async def open_trade_stories(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    mid_provider: Any = None,
    now: datetime | None = None,
) -> list[TradeStory]:
    """All open positions as per-trade stories (newest first)."""
    rows = await open_positions(session_factory, now=now, mid_provider=mid_provider)
    sig_ids = [r.signal_id for r in rows if r.signal_id]
    async with session_factory() as session:
        sigs = await _signals_by_id(session, sig_ids)
    stories: list[TradeStory] = []
    for r in rows:
        info = _parse_signal(sigs.get(r.signal_id) if r.signal_id else None)
        stories.append(open_story_from_row(
            r, thesis=info.thesis, catalyst=info.catalyst,
            confidence=info.confidence, source=info.source,
        ))
    stories.reverse()  # open_positions is oldest-first; show newest first
    return stories


async def closed_trade_stories(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    paper: bool,
    limit: int = 50,
) -> list[TradeStory]:
    """Closed trades as per-trade stories (newest first) — the Learn journal."""
    async with session_factory() as session:
        trades = (
            await session.execute(
                select(Trade)
                .where(Trade.paper.is_(paper))
                .order_by(desc(Trade.exit_time))
                .limit(limit)
            )
        ).scalars().all()
        sig_ids = [t.signal_id for t in trades if t.signal_id]
        sigs = await _signals_by_id(session, sig_ids)
    stories: list[TradeStory] = []
    for t in trades:
        info = _parse_signal(sigs.get(t.signal_id) if t.signal_id else None)
        stories.append(closed_story_from_trade(
            t, thesis=info.thesis, catalyst=info.catalyst,
            confidence=info.confidence, source=info.source,
        ))
    return stories


__all__ = [
    "TradeStory",
    "beat_bet",
    "beat_outcome",
    "beat_takeaway",
    "beat_why",
    "closed_story_from_trade",
    "closed_trade_stories",
    "direction_plain",
    "money",
    "open_story_from_row",
    "open_trade_stories",
    "price",
    "progress_to_tp",
    "win_and_loss",
]

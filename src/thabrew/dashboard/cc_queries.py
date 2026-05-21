"""Control-center (docs/09) data helpers for the Safety Net, Brain, and
Playbook tabs. Read-only; pure helpers are fixture-testable.

Design rule (docs/09): numbers/gauges at a glance, plain-English meaning
on every item, explanations on demand. No money path here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.risk.manager import CONFIDENCE_TIERS, RiskConfig
from thabrew.storage.models import LLMCall, Position, Signal, Trade

# ────────────────────────────────────────────────────────────────────────────
# Safety Net — guardrails as "you're here / the limit's there" gauges
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SafetyRail:
    label: str            # "Drawdown"
    current_label: str    # "-5.7%"
    limit_label: str      # "halt at -60%"
    fill: float           # 0..1 — how far toward the limit (for the gauge)
    tone: str             # "ok" | "warn" | "danger" | "on"
    protects: str         # plain-English "this protects you from ___"
    kind: str             # "gauge" | "badge"


def _tone_for(fill: float) -> str:
    if fill >= 0.85:
        return "danger"
    if fill >= 0.6:
        return "warn"
    return "ok"


def build_safety_rails(
    *,
    equity: float,
    high_water_mark: float,
    day_pnl_pct: float,
    open_positions: int,
    cfg: RiskConfig | None = None,
) -> list[SafetyRail]:
    """Assemble the guardrail gauges from live account state + the risk
    config. Pure + sync → fixture-testable."""
    c = cfg or RiskConfig()
    rails: list[SafetyRail] = []

    # Drawdown vs the -60% halt.
    dd = ((equity - high_water_mark) / high_water_mark) if high_water_mark > 0 else 0.0
    dd_fill = min(max(dd / c.drawdown_halt, 0.0), 1.0) if c.drawdown_halt else 0.0
    rails.append(SafetyRail(
        label="Drawdown",
        current_label=f"{dd*100:.1f}%",
        limit_label=f"halt at {c.drawdown_halt*100:.0f}%",
        fill=round(dd_fill, 4), tone=_tone_for(dd_fill), kind="gauge",
        protects="halts everything if your losses snowball from the peak.",
    ))

    # Daily loss vs the -25% daily limit.
    dl_fill = (
        min(max(day_pnl_pct / c.daily_loss_limit, 0.0), 1.0)
        if c.daily_loss_limit else 0.0
    )
    rails.append(SafetyRail(
        label="Today's loss",
        current_label=f"{day_pnl_pct*100:.1f}%",
        limit_label=f"halt at {c.daily_loss_limit*100:.0f}%",
        fill=round(dl_fill, 4), tone=_tone_for(dl_fill), kind="gauge",
        protects="stops trading for the day if one day goes badly.",
    ))

    # Open positions vs the max-concurrent cap.
    pos_fill = (
        min(open_positions / c.max_concurrent_perp_positions, 1.0)
        if c.max_concurrent_perp_positions else 0.0
    )
    rails.append(SafetyRail(
        label="Open trades",
        current_label=f"{open_positions}",
        limit_label=f"max {c.max_concurrent_perp_positions}",
        fill=round(pos_fill, 4), tone=_tone_for(pos_fill), kind="gauge",
        protects="caps how many bets run at once, so no single day overwhelms you.",
    ))

    # Always-on protections (badges).
    rails.append(SafetyRail(
        label="Stop-loss on every trade", current_label="ON",
        limit_label="at entry", fill=1.0, tone="on", kind="badge",
        protects="every trade gets an automatic exit the moment it opens.",
    ))
    rails.append(SafetyRail(
        label="Isolated margin only", current_label="ON",
        limit_label="enforced", fill=1.0, tone="on", kind="badge",
        protects="one bad trade can never drain the whole account.",
    ))
    rails.append(SafetyRail(
        label="Liquidity floor", current_label="$10M+",
        limit_label="24h volume", fill=1.0, tone="on", kind="badge",
        protects="refuses thin markets you couldn't exit cleanly.",
    ))
    rails.append(SafetyRail(
        label="Leverage cap", current_label=f"{c.max_leverage:.0f}x",
        limit_label="max", fill=1.0, tone="on", kind="badge",
        protects="keeps borrowing within a survivable range.",
    ))
    return rails


# ────────────────────────────────────────────────────────────────────────────
# Playbook — confidence-to-size ladder (pure)
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SizeTier:
    band: str             # "60-70%"
    pct_label: str        # "5% of equity"


def confidence_ladder() -> list[SizeTier]:
    """The confidence-graded sizing tiers as operator-facing rows."""
    out: list[SizeTier] = []
    for lo, hi, pct in CONFIDENCE_TIERS:
        hi_disp = min(hi, 1.0)
        out.append(SizeTier(
            band=f"{lo*100:.0f}-{hi_disp*100:.0f}%",
            pct_label=f"{pct*100:.0f}% of equity",
        ))
    return out


# ────────────────────────────────────────────────────────────────────────────
# Brain — AI decision overview + recent decisions in plain English
# ────────────────────────────────────────────────────────────────────────────

# Risk reason-code -> plain English (mirrors the calm Telegram wording).
_REASON_PLAIN: dict[str, str] = {
    "DIRECTIONAL_EXPOSURE_LIMIT": "too many bets in the same direction",
    "INSUFFICIENT_LIQUIDITY": "market too thin to trade safely",
    "MAX_POSITIONS_REACHED": "already at the max number of trades",
    "NO_AVERAGING": "already holding this bet — won't double down",
    "LOW_CONFIDENCE": "the AI wasn't confident enough",
    "STOP_OUT_OF_RANGE": "the stop didn't fit safe limits",
    "INSUFFICIENT_RR": "reward vs risk too low",
    "SYMBOL_COOLDOWN": "cooling down after a recent trade on it",
    "BELOW_MIN_NOTIONAL": "position too small to place",
    "POLYMARKET_THIN_MARKET": "prediction market too thin",
    "POLYMARKET_RESOLUTION_OUT_OF_RANGE": "resolves too soon or too far out",
}


def plain_reason(code: str | None) -> str:
    if not code:
        return ""
    return _REASON_PLAIN.get(code, code.replace("_", " ").lower())


@dataclass(frozen=True)
class BrainDecision:
    when: datetime
    symbol: str
    headline: str         # "Took the trade" / "Skipped"
    reason: str           # plain-English
    tone: str             # "pos" | "neutral"


@dataclass(frozen=True)
class BrainOverview:
    proposals_today: int
    taken_today: int
    skipped_today: int
    llm_cost_today: float
    llm_budget: float
    decisions: list[BrainDecision] = field(default_factory=list)


def _is_taken(outcome: str | None, trade_id: str | None) -> bool:
    if trade_id:
        return True
    o = (outcome or "").lower()
    return "execut" in o or "approved" in o


def _is_skipped(outcome: str | None) -> bool:
    o = (outcome or "").lower()
    return any(t in o for t in ("fail", "reject", "deferr", "skip", "timeout"))


async def brain_overview(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    llm_budget: float,
    paper: bool = False,
    now: datetime | None = None,
    feed_limit: int = 12,
) -> BrainOverview:
    """Today's AI activity (proposals / taken / skipped / cost) + a recent
    decision feed in plain English. Empty-safe: zero rows -> zeroes.

    "Taken" is counted from the ground truth — actual positions opened +
    trades that opened today — NOT the signal.outcome field (auto-executed
    trades don't reliably stamp it), so the count never lies about what
    really happened.
    """
    t = now or datetime.now(UTC)
    day_start = t.replace(hour=0, minute=0, second=0, microsecond=0)

    async with session_factory() as session:
        today_rows = (
            await session.execute(
                select(Signal).where(Signal.created_at >= day_start)
            )
        ).scalars().all()
        recent = (
            await session.execute(
                select(Signal).order_by(desc(Signal.created_at)).limit(feed_limit)
            )
        ).scalars().all()
        cost_today = (
            await session.execute(
                select(func.coalesce(func.sum(LLMCall.cost_usd), 0.0))
                .where(LLMCall.timestamp >= day_start)
            )
        ).scalar_one()
        # Ground-truth "taken today": positions opened today + trades that
        # opened today, for this mode.
        pos_taken = (
            await session.execute(
                select(func.count()).select_from(Position)
                .where(Position.entry_time >= day_start)
                .where(Position.paper.is_(paper))
            )
        ).scalar_one()
        trade_taken = (
            await session.execute(
                select(func.count()).select_from(Trade)
                .where(Trade.entry_time >= day_start)
                .where(Trade.paper.is_(paper))
            )
        ).scalar_one()

    taken = int(pos_taken) + int(trade_taken)
    skipped = sum(1 for s in today_rows if _is_skipped(s.outcome))

    decisions: list[BrainDecision] = []
    for s in recent:
        if _is_taken(s.outcome, s.trade_id):
            decisions.append(BrainDecision(
                when=s.created_at, symbol=s.symbol, headline="Took the trade",
                reason=f"{round((s.confidence or 0)*100)}% confident",
                tone="pos",
            ))
        elif _is_skipped(s.outcome):
            decisions.append(BrainDecision(
                when=s.created_at, symbol=s.symbol, headline="Skipped",
                reason=plain_reason(s.outcome_reason) or "a safety rule",
                tone="neutral",
            ))
        else:
            decisions.append(BrainDecision(
                when=s.created_at, symbol=s.symbol, headline="Considered",
                reason=plain_reason(s.outcome_reason) or (s.outcome or "pending"),
                tone="neutral",
            ))

    return BrainOverview(
        proposals_today=len(today_rows),
        taken_today=taken,
        skipped_today=skipped,
        llm_cost_today=float(cost_today or 0.0),
        llm_budget=llm_budget,
        decisions=decisions,
    )


__all__ = [
    "BrainDecision",
    "BrainOverview",
    "SafetyRail",
    "SizeTier",
    "brain_overview",
    "build_safety_rails",
    "confidence_ladder",
    "plain_reason",
]

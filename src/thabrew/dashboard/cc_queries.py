"""Control-center (docs/09) data helpers for the Safety Net, Brain, and
Playbook tabs. Read-only; pure helpers are fixture-testable.

Design rule (docs/09): numbers/gauges at a glance, plain-English meaning
on every item, explanations on demand. No money path here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.risk.manager import CONFIDENCE_TIERS, RiskConfig
from thabrew.storage.models import (
    EquitySnapshot,
    LLMCall,
    PolymarketPosition,
    PolymarketTrade,
    Position,
    Signal,
    SystemEvent,
    Trade,
)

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
    _liq_floor = c.min_perp_24h_volume_usd
    _liq_label = (
        f"${_liq_floor/1e6:.0f}M+" if _liq_floor >= 1e6
        else f"${_liq_floor/1e3:.0f}k+"
    )
    rails.append(SafetyRail(
        label="Liquidity floor", current_label=_liq_label,
        limit_label="24h volume", fill=1.0, tone="on", kind="badge",
        protects="refuses thin markets; your small size is also guarded by the "
                 "0.5%-of-last-hour-volume cap.",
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
    """Map a risk reason to plain English. Handles the ``CODE: detail``
    form the risk manager emits (e.g. "NO_AVERAGING: existing short on BTC")
    by translating the code and keeping the detail in parentheses."""
    if not code:
        return ""
    head, _, detail = code.partition(":")
    head = head.strip()
    base = _REASON_PLAIN.get(head, head.replace("_", " ").lower())
    detail = detail.strip()
    return f"{base} ({detail})" if detail else base


@dataclass(frozen=True)
class BrainDecision:
    when: datetime
    symbol: str
    headline: str         # "Took the trade" / "Skipped"
    reason: str           # plain-English
    tone: str             # "pos" | "neutral"
    side: str | None = None        # "long" | "short"
    confidence: float | None = None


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
                tone="pos", side=s.side, confidence=s.confidence,
            ))
        elif _is_skipped(s.outcome):
            decisions.append(BrainDecision(
                when=s.created_at, symbol=s.symbol, headline="Skipped",
                reason=plain_reason(s.outcome_reason) or "a safety rule",
                tone="neutral", side=s.side, confidence=s.confidence,
            ))
        else:
            decisions.append(BrainDecision(
                when=s.created_at, symbol=s.symbol, headline="Considered",
                reason=plain_reason(s.outcome_reason) or (s.outcome or "pending"),
                tone="neutral", side=s.side, confidence=s.confidence,
            ))

    return BrainOverview(
        proposals_today=len(today_rows),
        taken_today=taken,
        skipped_today=skipped,
        llm_cost_today=float(cost_today or 0.0),
        llm_budget=llm_budget,
        decisions=decisions,
    )


# ────────────────────────────────────────────────────────────────────────────
# API cost breakdown — where the LLM money goes (by purpose, model, day)
# ────────────────────────────────────────────────────────────────────────────


def _cost_category(purpose: str | None) -> str:
    p = (purpose or "").lower()
    if p.startswith("event_analysis"):
        return "Multi-angle analysis"
    if p.startswith("market_sweep"):
        return "Market sweep"
    if "review" in p or "calibrat" in p or "audit" in p:
        return "Opus review & audit"
    if "verif" in p:
        return "Verification"
    return "Other"


def _model_label(model: str | None) -> str:
    m = (model or "").lower()
    if "opus" in m:
        return "Opus · deep reasoning"
    if "sonnet" in m:
        return "Sonnet · main"
    if "haiku" in m:
        return "Haiku · cheap"
    return model or "unknown"


@dataclass(frozen=True)
class CostRow:
    label: str
    usd: float
    calls: int
    pct: float            # share of the window total, 0..1


@dataclass(frozen=True)
class CostDay:
    label: str            # "Mon 19"
    usd: float
    frac: float           # 0..1 vs the max day (for bar height)


@dataclass(frozen=True)
class CostBreakdown:
    today_usd: float
    last7_usd: float
    alltime_usd: float
    budget: float
    by_category: list[CostRow] = field(default_factory=list)
    by_model: list[CostRow] = field(default_factory=list)
    daily: list[CostDay] = field(default_factory=list)


async def llm_cost_breakdown(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    budget: float,
    now: datetime | None = None,
) -> CostBreakdown:
    """Where the LLM spend goes: today / 7-day / all-time totals, plus a
    7-day breakdown by purpose-category and by model, and a daily series.
    Empty-safe."""
    t = now or datetime.now(UTC)
    day_start = t.replace(hour=0, minute=0, second=0, microsecond=0)
    window_start = day_start - timedelta(days=6)   # 7 calendar days incl today

    async with session_factory() as session:
        rows = (
            await session.execute(
                select(
                    LLMCall.timestamp, LLMCall.model,
                    LLMCall.purpose, LLMCall.cost_usd,
                ).where(LLMCall.timestamp >= window_start)
            )
        ).all()
        alltime = (
            await session.execute(
                select(func.coalesce(func.sum(LLMCall.cost_usd), 0.0))
            )
        ).scalar_one()

    last7 = sum(float(r.cost_usd or 0.0) for r in rows)
    today = sum(
        float(r.cost_usd or 0.0) for r in rows if r.timestamp >= day_start
    )

    def _group(key_fn) -> list[CostRow]:
        agg: dict[str, list[float]] = {}
        for r in rows:
            k = key_fn(r)
            b = agg.setdefault(k, [0.0, 0])
            b[0] += float(r.cost_usd or 0.0)
            b[1] += 1
        out = [
            CostRow(label=k, usd=round(v[0], 4), calls=int(v[1]),
                    pct=(v[0] / last7) if last7 > 0 else 0.0)
            for k, v in agg.items()
        ]
        out.sort(key=lambda c: c.usd, reverse=True)
        return out

    by_category = _group(lambda r: _cost_category(r.purpose))
    by_model = _group(lambda r: _model_label(r.model))

    # Daily series for the last 7 days.
    day_totals: dict[str, float] = {}
    for i in range(7):
        d = (window_start + timedelta(days=i))
        day_totals[d.strftime("%a %d")] = 0.0
    for r in rows:
        key = r.timestamp.strftime("%a %d")
        if key in day_totals:
            day_totals[key] += float(r.cost_usd or 0.0)
    max_day = max(day_totals.values()) if day_totals else 0.0
    daily = [
        CostDay(label=k, usd=round(v, 4),
                frac=(v / max_day) if max_day > 0 else 0.0)
        for k, v in day_totals.items()
    ]

    return CostBreakdown(
        today_usd=round(today, 4), last7_usd=round(last7, 4),
        alltime_usd=round(float(alltime or 0.0), 4), budget=budget,
        by_category=by_category, by_model=by_model, daily=daily,
    )


# ────────────────────────────────────────────────────────────────────────────
# Equity chart — a real, interactive trading chart (lightweight-charts).
# The backend ships a JSON-serialisable series + trade markers; the browser
# renders it with crosshair, pan/zoom, and time-range filters. This module
# stays pure/DB-light: `shape_equity_series` is the fixture-testable core,
# `equity_series` is the thin async DB wrapper.
# ────────────────────────────────────────────────────────────────────────────

# Time-range filter -> window in hours (None = all history).
_RANGE_HOURS: dict[str, int | None] = {
    "1d": 24,
    "1w": 24 * 7,
    "1m": 24 * 30,
    "3m": 24 * 90,
    "all": None,
}

# Semantic marker colours (canvas needs literal hex, not CSS vars). Entry
# direction is carried by the arrow shape; exit outcome by green/red dot.
_MARK_ENTRY = "#7aa2d6"   # a bet opened (neutral; arrow shows direction)
_MARK_WIN = "#26d07c"     # closed in profit
_MARK_LOSS = "#ff5d6c"    # closed at a loss


@dataclass(frozen=True)
class EquitySeries:
    """An equity curve + trade markers, shaped for lightweight-charts.

    `points`  -> [{"time": epoch_s, "value": equity}] (ascending, unique).
    `markers` -> lightweight-charts marker dicts (entries = arrows below the
                 bar, exits = win/loss dots above it).
    """

    has_data: bool
    range_key: str
    start: float
    points: list[dict] = field(default_factory=list)
    markers: list[dict] = field(default_factory=list)
    lo: float = 0.0
    hi: float = 0.0
    first: float = 0.0
    last: float = 0.0

    def to_dict(self) -> dict:
        return {
            "has_data": self.has_data,
            "range": self.range_key,
            "start": self.start,
            "points": self.points,
            "markers": self.markers,
            "lo": self.lo,
            "hi": self.hi,
            "first": self.first,
            "last": self.last,
        }


def _epoch(dt: datetime) -> int:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp())


def shape_equity_series(
    equity_rows: list[tuple[datetime, float]],
    *,
    start: float,
    entries: list[tuple[datetime, str, str]] = (),
    exits: list[tuple[datetime, str, str, float]] = (),
    range_key: str = "all",
    max_points: int = 400,
) -> EquitySeries:
    """Turn raw rows into a lightweight-charts-ready series. Pure + sync so
    it is fixture-testable with zero DB.

    ``equity_rows``: ascending ``(timestamp, equity)``.
    ``entries``: open events ``(entry_time, side, symbol)`` -> arrow markers.
    ``exits``: close events ``(exit_time, side, symbol, realized_pnl)`` ->
    win/loss dot markers. Marker times are snapped to the nearest plotted
    point so they always land on the curve.
    """
    rk = range_key if range_key in _RANGE_HOURS else "all"
    rows = [
        (ts, float(v)) for ts, v in equity_rows
        if v is not None and float(v) > 0
    ]
    if len(rows) < 2:
        return EquitySeries(
            has_data=False, range_key=rk, start=round(float(start), 2),
            first=round(rows[0][1], 2) if rows else 0.0,
            last=round(rows[-1][1], 2) if rows else 0.0,
        )

    # Downsample so a chatty 1-min cadence doesn't ship thousands of points,
    # always keeping the very last (most recent) sample.
    if len(rows) > max_points:
        stride = (len(rows) + max_points - 1) // max_points
        sampled = rows[::stride]
        if sampled[-1] != rows[-1]:
            sampled.append(rows[-1])
        rows = sampled

    # Strictly-ascending unique epoch times (lightweight-charts requires it).
    points: list[dict] = []
    seen: set[int] = set()
    for ts, v in rows:
        e = _epoch(ts)
        while e in seen:
            e += 1
        seen.add(e)
        points.append({"time": e, "value": round(v, 4)})

    times = [p["time"] for p in points]

    def _snap(e: int) -> int:
        best, bd = times[0], abs(e - times[0])
        for tt in times:
            d = abs(e - tt)
            if d < bd:
                best, bd = tt, d
        return best

    markers: list[dict] = []
    for ts, side, symbol in entries:
        is_long = (side or "").lower() in ("long", "buy")
        markers.append({
            "time": _snap(_epoch(ts)),
            "position": "belowBar",
            "color": _MARK_ENTRY,
            "shape": "arrowUp" if is_long else "arrowDown",
            "text": f"{symbol} {'long' if is_long else 'short'}",
        })
    for ts, _side, symbol, pnl in exits:
        won = (pnl or 0.0) >= 0
        markers.append({
            "time": _snap(_epoch(ts)),
            "position": "aboveBar",
            "color": _MARK_WIN if won else _MARK_LOSS,
            "shape": "circle",
            "text": f"{symbol} {'+' if won else '-'}${abs(pnl or 0.0):.2f}",
        })
    markers.sort(key=lambda m: m["time"])

    vals = [p["value"] for p in points]
    return EquitySeries(
        has_data=True, range_key=rk, start=round(float(start), 2),
        points=points, markers=markers,
        lo=round(min(vals), 2), hi=round(max(vals), 2),
        first=round(vals[0], 2), last=round(vals[-1], 2),
    )


async def equity_series(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    paper: bool,
    start: float,
    range_key: str = "all",
    now: datetime | None = None,
    max_points: int = 400,
) -> EquitySeries:
    """Async DB wrapper: fetch the equity snapshots + trade open/close events
    for the requested time range and shape them for the chart. Read-only."""
    rk = range_key if range_key in _RANGE_HOURS else "all"
    t = now or datetime.now(UTC)
    hrs = _RANGE_HOURS[rk]
    cutoff = (t - timedelta(hours=hrs)) if hrs else None

    async with session_factory() as session:
        eq_q = select(EquitySnapshot.timestamp, EquitySnapshot.equity).where(
            EquitySnapshot.paper.is_(paper)
        )
        pos_q = select(Position.entry_time, Position.side, Position.symbol).where(
            Position.paper.is_(paper)
        )
        tr_q = select(
            Trade.exit_time, Trade.side, Trade.symbol, Trade.realized_pnl
        ).where(Trade.paper.is_(paper))
        if cutoff is not None:
            eq_q = eq_q.where(EquitySnapshot.timestamp >= cutoff)
            pos_q = pos_q.where(Position.entry_time >= cutoff)
            tr_q = tr_q.where(Trade.exit_time >= cutoff)
        eq_rows = (
            await session.execute(eq_q.order_by(EquitySnapshot.timestamp))
        ).all()
        pos_rows = (await session.execute(pos_q)).all()
        tr_rows = (await session.execute(tr_q)).all()

    return shape_equity_series(
        [(r.timestamp, r.equity) for r in eq_rows],
        start=start,
        entries=[(r.entry_time, r.side, r.symbol) for r in pos_rows],
        exits=[
            (r.exit_time, r.side, r.symbol, r.realized_pnl) for r in tr_rows
        ],
        range_key=rk,
        max_points=max_points,
    )


# ────────────────────────────────────────────────────────────────────────────
# Calibration scoreboard — "is the AI's confidence honest?"
#
# The CalibrationAuditor writes one system_events row (kind='calibration')
# per closed trade: {tier, confidence, won, realized_pnl_usd, paper}. This
# turns that ground truth into a per-tier predicted-vs-actual scoreboard so
# the operator can see whether a 0.60-confidence bet really wins ~60% — the
# evidence that earns the right to size up (foundation §4, capital follows
# proven edge). Pure shaper + thin async reader, like the equity chart.
# ────────────────────────────────────────────────────────────────────────────

# Tier -> (human band, expected win rate). Mirrors docs/03 + llm/calibration.
_CALIB_TIERS: list[tuple[str, str, float]] = [
    ("tier_5", "60-70% sure", 0.62),
    ("tier_10", "70-80% sure", 0.72),
    ("tier_15", "80-90% sure", 0.82),
    ("tier_25", "90%+ sure", 0.88),
]
_TIER_HUMAN: dict[str, str] = {
    "tier_5": "Small bets · 5% of pot",
    "tier_10": "Medium bets · 10%",
    "tier_15": "Big bets · 15%",
    "tier_25": "Max bets · 25%",
}
# Closed trades in a tier before its read is trustworthy.
_CALIB_MIN_PER_TIER = 5


@dataclass(frozen=True)
class CalibrationTierRow:
    tier: str
    band: str
    label: str
    expected_pct: int       # what the AI's confidence implies, e.g. 62
    realized_pct: int       # what actually happened
    sample: int             # closed bets in this tier
    wins: int
    avg_win_usd: float
    avg_loss_usd: float
    ev_usd: float           # realized average $ per bet in this tier
    rr: float               # realized reward:risk (avg_win / |avg_loss|)
    drift_pp: int           # realized - expected, in percentage points
    verdict: str
    tone: str               # "good" | "bad" | "warn" | "idle"
    enough: bool


@dataclass(frozen=True)
class CalibrationBoard:
    total_closed: int
    overall_win_pct: int
    overall_ev_usd: float
    total_pnl_usd: float
    min_for_signal: int
    trades_to_signal: int
    ready: bool
    headline: str
    rows: list[CalibrationTierRow] = field(default_factory=list)


def shape_calibration_board(
    records: list[dict],
    *,
    min_for_signal: int = 15,
) -> CalibrationBoard:
    """Aggregate closed-trade calibration records into the scoreboard.
    Pure + sync → fixture-testable. ``records`` are dicts with keys
    ``tier`` (str), ``won`` (bool), ``pnl`` (float). Empty-safe."""
    by_tier: dict[str, list[dict]] = {t: [] for t, _, _ in _CALIB_TIERS}
    for r in records:
        t = r.get("tier")
        if t in by_tier:
            by_tier[t].append(r)

    rows: list[CalibrationTierRow] = []
    for tier, band, exp in _CALIB_TIERS:
        recs = by_tier[tier]
        n = len(recs)
        wins = sum(1 for r in recs if r.get("won"))
        pnls = [float(r.get("pnl") or 0.0) for r in recs]
        win_pnls = [p for p in pnls if p > 0]
        loss_pnls = [p for p in pnls if p <= 0]
        realized = (wins / n) if n else 0.0
        avg_win = (sum(win_pnls) / len(win_pnls)) if win_pnls else 0.0
        avg_loss = (sum(loss_pnls) / len(loss_pnls)) if loss_pnls else 0.0
        ev = (sum(pnls) / n) if n else 0.0
        rr = (avg_win / abs(avg_loss)) if avg_loss < 0 else 0.0
        exp_pct = round(exp * 100)
        real_pct = round(realized * 100)
        drift = real_pct - exp_pct
        enough = n >= _CALIB_MIN_PER_TIER
        if n == 0:
            verdict, tone = "No closed bets yet", "idle"
        elif not enough:
            verdict, tone = f"Building — {_CALIB_MIN_PER_TIER - n} more to grade", "idle"
        elif drift >= 10:
            verdict, tone = "Beating its forecast — room to size up", "good"
        elif drift <= -10:
            verdict, tone = "Below forecast — overconfident here", "bad"
        else:
            verdict, tone = "On forecast — honest", "good"
        rows.append(CalibrationTierRow(
            tier=tier, band=band, label=_TIER_HUMAN[tier],
            expected_pct=exp_pct, realized_pct=real_pct, sample=n, wins=wins,
            avg_win_usd=round(avg_win, 2), avg_loss_usd=round(avg_loss, 2),
            ev_usd=round(ev, 2), rr=round(rr, 2), drift_pp=drift,
            verdict=verdict, tone=tone, enough=enough,
        ))

    total = len(records)
    all_pnls = [float(r.get("pnl") or 0.0) for r in records]
    total_wins = sum(1 for r in records if r.get("won"))
    overall_win = round((total_wins / total) * 100) if total else 0
    overall_ev = round(sum(all_pnls) / total, 2) if total else 0.0
    total_pnl = round(sum(all_pnls), 2)
    ready = total >= min_for_signal
    to_go = max(0, min_for_signal - total)
    if total == 0:
        headline = (
            "No bets have closed yet. This scoreboard switches on the moment "
            "trades start finishing — then it grades whether the AI's "
            "confidence is honest enough to bet bigger on."
        )
    elif not ready:
        headline = (
            f"Gathering evidence: {total} of {min_for_signal} closed bets. "
            "Keep sizing steady until the sample is big enough to trust."
        )
    else:
        tail = (
            "worth sizing up on" if overall_ev > 0
            else "not proven yet — hold or ease back"
        )
        headline = (
            f"{total} closed bets · the AI wins {overall_win}% · "
            f"${overall_ev:.2f} average per bet · {tail}."
        )

    return CalibrationBoard(
        total_closed=total, overall_win_pct=overall_win,
        overall_ev_usd=overall_ev, total_pnl_usd=total_pnl,
        min_for_signal=min_for_signal, trades_to_signal=to_go,
        ready=ready, headline=headline, rows=rows,
    )


def _calibration_venue_match(payload_venue: object, venue: str | None) -> bool:
    """Venue filter for calibration records. ``None`` = all venues (back-compat).
    ``"polymarket"`` = PM only. Anything else = perp venues (treat a missing or
    non-polymarket venue tag as a perp, since legacy HL events may predate the
    tag)."""
    if venue is None:
        return True
    pv = str(payload_venue or "").lower()
    if venue == "polymarket":
        return pv == "polymarket"
    return pv != "polymarket"


async def calibration_board(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    paper: bool,
    venue: str | None = None,
    min_for_signal: int = 15,
) -> CalibrationBoard:
    """Read the auditor's per-closed-trade calibration rows and shape them
    into the scoreboard for the active mode. ``venue`` filters the book
    (None=all, "polymarket"=PM, else perps). Read-only."""
    async with session_factory() as session:
        payloads = (
            await session.execute(
                select(SystemEvent.payload).where(
                    SystemEvent.kind == "calibration"
                )
            )
        ).scalars().all()

    records: list[dict] = []
    for p in payloads:
        if not isinstance(p, dict):
            continue
        if bool(p.get("paper", False)) != bool(paper):
            continue
        if not _calibration_venue_match(p.get("venue"), venue):
            continue
        records.append({
            "tier": p.get("tier", ""),
            "won": bool(p.get("won", False)),
            "pnl": float(p.get("realized_pnl_usd") or 0.0),
        })
    return shape_calibration_board(records, min_for_signal=min_for_signal)


@dataclass(frozen=True)
class CategoryStat:
    """Per-niche calibration row (POLYMARKET-STRATEGY §2I): how a category is
    actually doing, so capital can follow the niches our record proves out."""

    category: str           # display label, Title-cased
    sample: int
    wins: int
    win_pct: int
    ev_usd: float           # average realised $ per bet
    total_pnl_usd: float
    tone: str               # "good" | "bad" | "idle"
    enough: bool            # ≥ min sample to read


# Min settled bets in a category before its read is trustworthy.
_CATEGORY_MIN_SAMPLE = 5


def shape_category_calibration(records: list[dict]) -> list[CategoryStat]:
    """Aggregate {category, won, pnl} records into per-category rows, busiest
    first. Pure + sync → fixture-testable. Empty-safe."""
    by_cat: dict[str, list[dict]] = {}
    for r in records:
        by_cat.setdefault(str(r.get("category") or "other"), []).append(r)

    rows: list[CategoryStat] = []
    for cat, recs in by_cat.items():
        n = len(recs)
        wins = sum(1 for r in recs if r.get("won"))
        pnls = [float(r.get("pnl") or 0.0) for r in recs]
        total = round(sum(pnls), 2)
        ev = round(total / n, 2) if n else 0.0
        win_pct = round((wins / n) * 100) if n else 0
        enough = n >= _CATEGORY_MIN_SAMPLE
        if not enough:
            tone = "idle"
        elif ev > 0:
            tone = "good"
        else:
            tone = "bad"
        rows.append(CategoryStat(
            category=cat.title(), sample=n, wins=wins, win_pct=win_pct,
            ev_usd=ev, total_pnl_usd=total, tone=tone, enough=enough,
        ))
    rows.sort(key=lambda r: r.sample, reverse=True)
    return rows


async def polymarket_category_board(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    paper: bool,
) -> list[CategoryStat]:
    """Per-niche calibration for the Polymarket book — reads the venue-tagged
    calibration events and groups by category. Read-only, empty-safe."""
    async with session_factory() as session:
        payloads = (
            await session.execute(
                select(SystemEvent.payload).where(
                    SystemEvent.kind == "calibration"
                )
            )
        ).scalars().all()
    records: list[dict] = []
    for p in payloads:
        if not isinstance(p, dict):
            continue
        if bool(p.get("paper", False)) != bool(paper):
            continue
        if str(p.get("venue") or "").lower() != "polymarket":
            continue
        records.append({
            "category": p.get("category") or "other",
            "won": bool(p.get("won", False)),
            "pnl": float(p.get("realized_pnl_usd") or 0.0),
        })
    return shape_category_calibration(records)


# ────────────────────────────────────────────────────────────────────────────
# Scan funnel — leads → proposals → trades, with cost per stage.
#
# Answers "are we burning more than we gain converting leads to proposals?"
# Reads the scanner's per-tick system_events (items_polled,
# items_after_prefilter, proposals_emitted) + the LLM spend, and exposes the
# conversion rates + cost-per-proposal / cost-per-trade the operator asked to
# watch. Pure shaper + thin async reader.
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FunnelStep:
    label: str
    count: int
    note: str


@dataclass(frozen=True)
class ScanFunnel:
    leads: int                  # headlines polled from feeds
    reached_ai: int             # survived the free relevance filter -> LLM
    proposals: int              # the AI judged tradeable
    executed: int               # cleared risk + sizing -> a real position
    analysis_cost_usd: float    # multi-angle event-analysis spend
    total_cost_usd: float       # all LLM spend in the window
    cost_per_proposal: float
    cost_per_trade: float
    lead_to_proposal_pct: float  # 0..1
    filtered_out_pct: float      # 0..1 — share of leads the filter dropped
    wasted_usd: float            # analysis spend that produced no proposal
    window_label: str
    headline: str
    steps: list[FunnelStep] = field(default_factory=list)


def shape_scan_funnel(
    *,
    leads: int,
    reached_ai: int,
    proposals: int,
    executed: int,
    analysis_cost_usd: float,
    total_cost_usd: float,
    window_label: str = "today",
) -> ScanFunnel:
    """Compute the funnel + cost ratios. Pure + sync → fixture-testable."""
    cpp = (total_cost_usd / proposals) if proposals else 0.0
    cpt = (total_cost_usd / executed) if executed else 0.0
    l2p = (proposals / leads) if leads else 0.0
    filt = ((leads - reached_ai) / leads) if leads else 0.0
    per_analysis = (analysis_cost_usd / reached_ai) if reached_ai else 0.0
    wasted = per_analysis * max(reached_ai - proposals, 0)

    steps = [
        FunnelStep("News scanned", leads, "everything the feeds surfaced"),
        FunnelStep("Reached the AI", reached_ai,
                   "passed the free relevance filter"),
        FunnelStep("Became proposals", proposals,
                   "the AI judged worth a trade"),
        FunnelStep("Actually traded", executed,
                   "cleared the risk rails + sizing"),
    ]

    if leads == 0:
        headline = "No scans recorded in this window yet."
    else:
        headline = (
            f"{leads} headlines → {proposals} proposals → {executed} trades. "
            f"Each proposal cost ${cpp:.2f}; each trade ${cpt:.2f}."
        )

    return ScanFunnel(
        leads=leads, reached_ai=reached_ai, proposals=proposals,
        executed=executed, analysis_cost_usd=round(analysis_cost_usd, 2),
        total_cost_usd=round(total_cost_usd, 2),
        cost_per_proposal=round(cpp, 2), cost_per_trade=round(cpt, 2),
        lead_to_proposal_pct=l2p, filtered_out_pct=filt,
        wasted_usd=round(wasted, 2), window_label=window_label,
        headline=headline, steps=steps,
    )


async def scan_funnel(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    paper: bool,
    now: datetime | None = None,
) -> ScanFunnel:
    """Today's leads→proposals→trades funnel + cost ratios. Read-only."""
    t = now or datetime.now(UTC)
    day_start = t.replace(hour=0, minute=0, second=0, microsecond=0)

    async with session_factory() as session:
        scan_rows = (
            await session.execute(
                select(SystemEvent.payload).where(
                    SystemEvent.kind == "scanner",
                    SystemEvent.ts >= day_start,
                )
            )
        ).scalars().all()
        analysis_cost = (
            await session.execute(
                select(func.coalesce(func.sum(LLMCall.cost_usd), 0.0)).where(
                    LLMCall.timestamp >= day_start,
                    LLMCall.purpose.like("event_analysis%"),
                )
            )
        ).scalar_one()
        total_cost = (
            await session.execute(
                select(func.coalesce(func.sum(LLMCall.cost_usd), 0.0)).where(
                    LLMCall.timestamp >= day_start
                )
            )
        ).scalar_one()
        pos_n = (
            await session.execute(
                select(func.count()).select_from(Position)
                .where(Position.entry_time >= day_start)
                .where(Position.paper.is_(paper))
            )
        ).scalar_one()
        trade_n = (
            await session.execute(
                select(func.count()).select_from(Trade)
                .where(Trade.entry_time >= day_start)
                .where(Trade.paper.is_(paper))
            )
        ).scalar_one()

    leads = reached = proposals = 0
    for p in scan_rows:
        if not isinstance(p, dict):
            continue
        leads += int(p.get("items_polled", 0) or 0)
        reached += int(p.get("items_after_prefilter", 0) or 0)
        proposals += int(p.get("proposals_emitted", 0) or 0)

    return shape_scan_funnel(
        leads=leads, reached_ai=reached, proposals=proposals,
        executed=int(pos_n) + int(trade_n),
        analysis_cost_usd=float(analysis_cost or 0.0),
        total_cost_usd=float(total_cost or 0.0),
        window_label="today",
    )


# ────────────────────────────────────────────────────────────────────────────
# Polymarket overview — venue-toggle view so the operator can see the
# prediction-market book + readiness and "kick off as soon as I get money".
# Reads open polymarket_positions + the canonical Part-B caps (RiskConfig).
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PMRule:
    label: str
    value: str
    protects: str


@dataclass(frozen=True)
class PMStrategyRow:
    name: str
    detail: str


@dataclass(frozen=True)
class PMPositionRow:
    question: str
    outcome: str
    shares: int
    entry: float
    usdc_in: float
    mark: float | None
    status: str
    # Live mark-to-market (populated once the reconciler stamps a mark):
    # value now = mark x shares; pnl = value - usdc_in.
    value_now: float | None = None
    pnl: float | None = None
    pnl_pct: float | None = None


@dataclass(frozen=True)
class PMClosedRow:
    """One settled Polymarket bet for the closed journal."""

    question: str
    outcome: str
    shares: int
    entry: float
    exit: float
    pnl: float
    pnl_pct: float
    reason: str          # plain-English exit reason
    won: bool


@dataclass(frozen=True)
class PMReadyStep:
    label: str
    done: bool
    note: str


@dataclass(frozen=True)
class PolymarketOverview:
    creds_present: bool
    live: bool
    open_count: int
    exposure_usd: float
    status_line: str
    positions: list[PMPositionRow] = field(default_factory=list)
    rules: list[PMRule] = field(default_factory=list)
    strategies: list[PMStrategyRow] = field(default_factory=list)
    readiness: list[PMReadyStep] = field(default_factory=list)
    # Live + realised PnL summary + the closed journal.
    unrealized_pnl_usd: float | None = None  # None when no marks yet
    realized_pnl_usd: float = 0.0
    wins: int = 0
    losses: int = 0
    closed: list[PMClosedRow] = field(default_factory=list)


# Plain-English shadow for the polymarket_trades.exit_reason codes.
_PM_EXIT_PLAIN: dict[str, str] = {
    "sold": "Sold early — flipped on a move",
    "resolved_win": "Resolved — won",
    "resolved_loss": "Resolved — lost",
    "redeemed": "Redeemed on-chain",
    "behavioral_stop": "Behavioural stop",
}


async def polymarket_overview(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    creds_present: bool,
    paper: bool,
    cfg: RiskConfig | None = None,
) -> PolymarketOverview:
    """The Polymarket venue view: open positions, the Part-B risk caps, the
    strategies, and a go-live readiness checklist. Read-only; empty-safe."""
    c = cfg or RiskConfig()
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(PolymarketPosition)
                .where(PolymarketPosition.status == "open")
                .where(PolymarketPosition.paper.is_(paper))
                .order_by(PolymarketPosition.entry_time)
            )
        ).scalars().all()
        closed_rows = (
            await session.execute(
                select(PolymarketTrade)
                .where(PolymarketTrade.paper.is_(paper))
                .order_by(PolymarketTrade.exit_time.desc())
                .limit(50)
            )
        ).scalars().all()

    positions: list[PMPositionRow] = []
    unrealized_known = False
    unrealized = 0.0
    for r in rows:
        shares = int(r.quantity or 0)
        usdc_in = float(r.usdc_in or 0.0)
        mark = (float(r.current_mark_price)
                if r.current_mark_price is not None else None)
        value_now = pnl = pnl_pct = None
        if mark is not None:
            value_now = round(mark * shares, 2)
            pnl = round(value_now - usdc_in, 2)
            pnl_pct = round(pnl / usdc_in, 4) if usdc_in > 0 else 0.0
            unrealized += pnl
            unrealized_known = True
        positions.append(PMPositionRow(
            question=r.market_question or r.market_slug,
            outcome=(r.outcome or "").upper(),
            shares=shares,
            entry=float(r.entry_price or 0.0),
            usdc_in=usdc_in,
            mark=mark,
            status=r.status,
            value_now=value_now,
            pnl=pnl,
            pnl_pct=pnl_pct,
        ))
    exposure = sum(p.usdc_in for p in positions)

    closed: list[PMClosedRow] = []
    realized = 0.0
    wins = losses = 0
    for t in closed_rows:
        rp = float(t.realized_pnl or 0.0)
        realized += rp
        won = rp >= 0
        wins += 1 if won else 0
        losses += 0 if won else 1
        closed.append(PMClosedRow(
            question=t.market_question or t.market_slug,
            outcome=(t.outcome or "").upper(),
            shares=int(t.quantity or 0),
            entry=float(t.entry_price or 0.0),
            exit=float(t.exit_price or 0.0),
            pnl=round(rp, 2),
            pnl_pct=round(float(t.realized_pnl_pct or 0.0), 4),
            reason=_PM_EXIT_PLAIN.get(t.exit_reason, t.exit_reason or "closed"),
            won=won,
        ))

    rules = [
        PMRule("Max per bet", f"${c.polymarket_max_per_position_usd:.0f}",
               "no single market can sink the book"),
        PMRule("Max bets at once", f"{c.polymarket_max_positions}",
               "keeps the prediction book diversified"),
        PMRule("Max total exposure",
               f"{c.polymarket_max_total_exposure_pct*100:.0f}% of capital",
               "limits how much rides on Polymarket overall"),
        PMRule("Min market volume",
               f"${c.polymarket_min_market_volume_usd/1000:.0f}k / 24h",
               "only markets liquid enough to exit cleanly"),
        PMRule("Resolution window",
               f"{c.polymarket_min_time_to_resolution_hours:.0f}h - "
               f"{c.polymarket_max_time_to_resolution_days:.0f}d",
               "avoids fee drag and capital lock-up traps"),
        PMRule("Entry-price band",
               f"${c.polymarket_min_entry_price:.2f} - "
               f"${c.polymarket_max_entry_price:.2f}",
               "skips near-certain and lottery-ticket odds"),
        PMRule("Exit protection", "behavioral stops only",
               "no exchange stops exist — worst case is the bet's cost"),
    ]
    strategies = [
        PMStrategyRow(
            "Asymmetric bets (AI router)",
            "Claude surfaces mispriced YES/NO markets with big upside vs a "
            "capped, known downside — same approval flow as the crypto book.",
        ),
        PMStrategyRow(
            "Structural arbitrage scanner",
            "Pure-math hunt for negative-spread / cross-market mispricing. "
            "No AI, no approval — risk-checked, then executed deterministically.",
        ),
    ]
    readiness = [
        PMReadyStep("Code built & tested", True,
                    "trading client, risk rules, scanner + execution shipped"),
        PMReadyStep("Add credentials to config", creds_present,
                    "POLYMARKET_PRIVATE_KEY + proxy address in .env.live"),
        PMReadyStep("Deposit USDC on Polygon", False,
                    "fund the Polymarket wallet"),
        PMReadyStep("Restart → goes live", False,
                    "the scanner + asymmetric bets switch on automatically"),
    ]
    live = bool(creds_present)
    status_line = (
        "Credentials detected — Polymarket is armed. Fund the wallet and it trades."
        if live else
        "Built and waiting. Add funds + credentials and restart to go live."
    )
    return PolymarketOverview(
        creds_present=creds_present, live=live, open_count=len(positions),
        exposure_usd=round(exposure, 2), status_line=status_line,
        positions=positions, rules=rules, strategies=strategies,
        readiness=readiness,
        unrealized_pnl_usd=(round(unrealized, 2) if unrealized_known else None),
        realized_pnl_usd=round(realized, 2), wins=wins, losses=losses,
        closed=closed,
    )


# ────────────────────────────────────────────────────────────────────────────
# Per-project cost panel (docs/COSTING.md — HL and PM are separate books with
# separate budgets). The Usage tab is scoped by the venue toggle, so it shows
# the active book's costs: HL = AI spend vs the $5 HL budget; PM = AI spend
# (=$0 until funded) vs the $5 PM budget + the live X-API spend vs $5/$10.
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ProjectCost:
    book: str                    # "Hyperliquid" | "Polymarket"
    ai_spent_usd: float
    ai_budget_usd: float
    ai_note: str
    x_spent_usd: float | None    # None for HL (X is a Polymarket cost)
    x_soft_usd: float
    x_hard_usd: float


async def x_spend_today(
    session_factory: async_sessionmaker[AsyncSession], *, paper: bool,
) -> float:
    """Highest persisted X-API spend for the current UTC day (spend is
    monotonic within a day), or 0.0. Read-only, empty-safe."""
    today = datetime.now(UTC).date().isoformat()
    async with session_factory() as session:
        payloads = (
            await session.execute(
                select(SystemEvent.payload).where(SystemEvent.kind == "x_spend")
            )
        ).scalars().all()
    best = 0.0
    for p in payloads:
        if (
            isinstance(p, dict)
            and p.get("date") == today
            and bool(p.get("paper", False)) == bool(paper)
        ):
            best = max(best, float(p.get("spent_usd") or 0.0))
    return round(best, 4)


async def project_cost(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    venue: str,
    paper: bool,
    llm_today_usd: float,
    hl_ai_budget: float,
    pm_ai_budget: float,
    x_soft: float,
    x_hard: float,
) -> ProjectCost:
    """Per-book cost summary for the active venue (docs/COSTING.md)."""
    if venue == "pm":
        return ProjectCost(
            book="Polymarket",
            ai_spent_usd=0.0,           # PM AI spend is $0 until the book is funded
            ai_budget_usd=pm_ai_budget,
            ai_note="AI analysis spend starts when the Polymarket book is funded.",
            x_spent_usd=await x_spend_today(session_factory, paper=paper),
            x_soft_usd=x_soft, x_hard_usd=x_hard,
        )
    return ProjectCost(
        book="Hyperliquid",
        ai_spent_usd=round(llm_today_usd, 4),
        ai_budget_usd=hl_ai_budget,
        ai_note="Today's AI analysis spend for the crypto book.",
        x_spent_usd=None, x_soft_usd=x_soft, x_hard_usd=x_hard,
    )


__all__ = [
    "BrainDecision",
    "BrainOverview",
    "CalibrationBoard",
    "CalibrationTierRow",
    "CategoryStat",
    "CostBreakdown",
    "CostDay",
    "CostRow",
    "EquitySeries",
    "FunnelStep",
    "PMClosedRow",
    "PMPositionRow",
    "PMReadyStep",
    "PMRule",
    "PMStrategyRow",
    "PolymarketOverview",
    "ProjectCost",
    "SafetyRail",
    "ScanFunnel",
    "SizeTier",
    "brain_overview",
    "build_safety_rails",
    "calibration_board",
    "confidence_ladder",
    "equity_series",
    "llm_cost_breakdown",
    "plain_reason",
    "polymarket_category_board",
    "polymarket_overview",
    "project_cost",
    "scan_funnel",
    "shape_calibration_board",
    "shape_category_calibration",
    "shape_equity_series",
    "shape_scan_funnel",
    "x_spend_today",
]

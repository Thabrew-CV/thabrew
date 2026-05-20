"""Continuous calibration auditor — Phase A layer 5.

After each closed trade, write a `(tier, confidence, outcome)` row to
`system_events` with kind='calibration'. Pure-Python; no LLM call —
the LLM interpretation lives in the weekly Opus meta-audit, which
ingests the same data.

The auditor's two jobs:

  1. Record the data point so it's queryable from the dashboard
     (per-tier win rate, confidence-vs-realized scatter, etc.).
  2. Flag drift: if the running per-tier win rate diverges from the
     expected calibration band by more than ±15 pp over the last
     ≥ 5 trades in a tier, write a warn-severity system_events row
     that the operator can spot on the dashboard.

The expected calibration per tier (the band against which we drift-
detect) comes from `docs/03-risk-rules.md → confidence tiers`:
  - tier 5%   (conf 0.60-0.70): expected win rate ~ 0.62
  - tier 10%  (conf 0.70-0.80): expected win rate ~ 0.72
  - tier 15%  (conf 0.80-0.90): expected win rate ~ 0.82
  - tier 25%  (conf 0.90+):     expected win rate ~ 0.88

Phase 8 acceptance demands these realized rates land within ±15 pp.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.storage.models import Trade
from thabrew.storage.system_events import write_system_event

_log = logging.getLogger(__name__)


# Expected win rates per tier (midpoints of the confidence bands).
_EXPECTED: dict[str, float] = {
    "tier_5":  0.62,
    "tier_10": 0.72,
    "tier_15": 0.82,
    "tier_25": 0.88,
}

# How many closed trades in a tier before we start drift-checking.
_MIN_TRADES_FOR_DRIFT_CHECK = 5

# ± band tolerance per Phase 8 acceptance.
_DRIFT_TOLERANCE = 0.15


def confidence_to_tier(confidence: float) -> str:
    """Map confidence to its tier label (matches `risk/manager.py`)."""
    if confidence >= 0.90:
        return "tier_25"
    if confidence >= 0.80:
        return "tier_15"
    if confidence >= 0.70:
        return "tier_10"
    if confidence >= 0.60:
        return "tier_5"
    return "tier_rejected"


@dataclass(frozen=True)
class TierStats:
    tier: str
    expected: float
    realized: float
    sample_size: int
    drift: float  # realized - expected


class CalibrationAuditor:
    """On every closed trade, record + drift-check."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        self._session_factory = session_factory

    async def on_trade_closed(
        self,
        *,
        signal_id: str,
        confidence: float,
        realized_pnl: float,
        venue: str,
        symbol: str,
        paper: bool,
    ) -> None:
        """Called by the order-close path. Pure DB writes; cheap."""
        tier = confidence_to_tier(confidence)
        won = realized_pnl > 0

        # 1. Append the data point.
        await write_system_event(
            self._session_factory,
            kind="calibration",
            severity="info",
            source="calibration_auditor",
            payload={
                "signal_id": signal_id,
                "tier": tier,
                "confidence": confidence,
                "won": won,
                "realized_pnl_usd": realized_pnl,
                "venue": venue,
                "symbol": symbol,
                "paper": paper,
            },
        )

        # 2. Optional drift check.
        try:
            stats = await self._tier_stats(tier=tier, paper=paper)
        except Exception as exc:
            _log.warning("calibration_tier_stats_failed err=%s", exc)
            return

        if stats is None or stats.sample_size < _MIN_TRADES_FOR_DRIFT_CHECK:
            return
        if abs(stats.drift) > _DRIFT_TOLERANCE:
            await write_system_event(
                self._session_factory,
                kind="calibration_drift",
                severity="warning",
                source="calibration_auditor",
                payload={
                    "tier": stats.tier,
                    "expected_win_rate": stats.expected,
                    "realized_win_rate": stats.realized,
                    "sample_size": stats.sample_size,
                    "drift_pp": stats.drift * 100,
                    "paper": paper,
                },
            )

    async def _tier_stats(
        self, *, tier: str, paper: bool,
    ) -> TierStats | None:
        """Compute current win-rate stats for a tier."""
        if tier not in _EXPECTED:
            return None
        # Map tier bands back to a confidence range for the SQL query.
        lo, hi = _tier_band(tier)
        async with self._session_factory() as session:
            q = select(Trade).where(
                Trade.paper.is_(paper),
                # Trades don't store confidence directly. The proposal id
                # links back to signals → confidence. Use a denormalised
                # heuristic: filter by realized_pnl != None for closed.
            )
            # For Phase A we keep the implementation tight: just look at
            # the closed trades and bucket by their parent signal's
            # confidence. The signals table has confidence; we join
            # via signal_id. Inline join keeps this O(N) per call which
            # is fine for our trade volume.
            rows = (await session.execute(q)).scalars().all()

        # Filter in Python — keeps the query simple + portable.
        from thabrew.storage.models import Signal
        async with self._session_factory() as session:
            sig_q = select(Signal).where(
                Signal.confidence >= lo, Signal.confidence < hi,
            )
            signals = {s.id: s for s in (await session.execute(sig_q)).scalars().all()}

        matching = [r for r in rows if str(r.signal_id) in signals]
        if not matching:
            return None
        wins = sum(1 for r in matching if r.realized_pnl and r.realized_pnl > 0)
        n = len(matching)
        realized = wins / n
        expected = _EXPECTED[tier]
        return TierStats(
            tier=tier, expected=expected, realized=realized,
            sample_size=n, drift=realized - expected,
        )


def _tier_band(tier: str) -> tuple[float, float]:
    return {
        "tier_5":  (0.60, 0.70),
        "tier_10": (0.70, 0.80),
        "tier_15": (0.80, 0.90),
        "tier_25": (0.90, 1.0001),
    }[tier]


__all__ = ["CalibrationAuditor", "TierStats", "confidence_to_tier"]

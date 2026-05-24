"""Polymarket reconciliation + exit + redemption (Phase 7.5 step 6 / task #64).

Polymarket has **no exchange stop and no exchange-side position state we can
stream** the way a perp venue does. Three jobs therefore live here, all driven
by a periodic loop and all idempotent:

1. **Mark-to-market** (`reconcile_marks`): for every open position, read the
   current per-share price and stamp `current_mark_price` + `last_synced_at`.
   This is what makes the dashboard's live mark + unrealized PnL real (the
   marks are stale until this runs).
2. **Behavioural exit** (`sell_position`): the §2B flip-on-catalyst — place a
   SELL at/above a limit, and on fill move the position into
   `polymarket_trades` as a closed round trip. (There are no exchange stops;
   this is the only intentional pre-resolution exit.)
3. **Settlement** (`settle_resolved`) + **redemption** (`redeem_and_settle`):
   when a market resolves, the winning shares pay $1 and losers $0. Settlement
   books the realised PnL into `polymarket_trades`; redemption additionally
   claims the on-chain USDC via the injected redeemer before booking.

Everything is paper-safe: in paper mode a SELL is simulated as an immediate
fill at the limit and no real client call is made. Closing **moves** the row
from `polymarket_positions` to `polymarket_trades` (the model's documented
lifecycle), so the open-positions view never shows a settled bet.

Design mirrors `polymarket_executor.py`: the risk/persistence logic lives in
ONE tested place; `main.py` only constructs this (credential-gated) and calls
the loop.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.data.market_category import classify_category
from thabrew.execution.protocol import PolymarketClient
from thabrew.llm.calibration import confidence_to_tier
from thabrew.storage.models import PolymarketPosition, PolymarketTrade
from thabrew.storage.schemas import OrderPlacementError
from thabrew.storage.system_events import write_system_event

_log = logging.getLogger(__name__)

AlertCallback = Callable[[str, dict[str, Any]], Awaitable[None]]


@dataclass(frozen=True)
class ReconcileSummary:
    """Outcome of one mark-to-market pass."""

    open_positions: int
    marks_updated: int
    mark_failures: int


@dataclass(frozen=True)
class CloseResult:
    """Outcome of a position close (sell / settle / redeem)."""

    position_id: str
    trade_id: str
    exit_reason: str
    exit_price: float
    usdc_in: float
    usdc_out: float
    realized_pnl: float
    realized_pnl_pct: float
    paper: bool


class PolymarketReconciler:
    """Mark-to-market + behavioural exit + settlement/redemption for the
    Polymarket book. Pure persistence + a thin client surface; no risk
    decisions (those happened at entry)."""

    def __init__(
        self,
        *,
        client: PolymarketClient,
        session_factory: async_sessionmaker[AsyncSession] | Callable[[], Any],
        paper: bool = False,
        alert: AlertCallback | None = None,
        time_provider: Callable[[], datetime] | None = None,
    ) -> None:
        self._client = client
        self._session_factory = session_factory
        self._paper = paper
        self._alert = alert
        self._now = time_provider or (lambda: datetime.now(UTC))

    # ── 1. Mark-to-market ───────────────────────────────────────────────────

    async def reconcile_marks(self) -> ReconcileSummary:
        """Stamp the current per-share mark on every open position.

        Reads rows, releases the session before the (network) price reads,
        then re-opens to write — so a session is never held across IO. A
        failed/zero price leaves the prior mark untouched (fail-safe).
        """
        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    select(PolymarketPosition).where(
                        PolymarketPosition.status == "open"
                    )
                )
            ).scalars().all()
            targets = [
                (r.id, r.market_slug, r.outcome) for r in rows
            ]

        marks: dict[str, float] = {}
        failures = 0
        for pid, slug, outcome in targets:
            try:
                price = await self._client.get_market_price(slug, outcome)
            except Exception as exc:  # pragma: no cover - defensive
                _log.warning(
                    "polymarket_mark_failed id=%s market=%s err=%s",
                    pid, slug, exc,
                )
                price = 0.0
            if price and price > 0.0:
                marks[pid] = price
            else:
                failures += 1

        if marks:
            now = self._now()
            async with self._session_factory() as session:
                for pid, price in marks.items():
                    row = await session.get(PolymarketPosition, pid)
                    if row is not None and row.status == "open":
                        row.current_mark_price = price
                        row.last_synced_at = now
                await session.commit()

        return ReconcileSummary(
            open_positions=len(targets),
            marks_updated=len(marks),
            mark_failures=failures,
        )

    # ── 2. Behavioural exit (flip-on-catalyst, §2B) ─────────────────────────

    async def sell_position(
        self, position_id: str, *, min_price: float,
    ) -> CloseResult | None:
        """Exit an open position by selling its shares at/above ``min_price``.

        Paper mode simulates an immediate fill at ``min_price`` (no client
        call). Returns None when the position is missing/already closed or the
        sell did not fill (the position is left open for the next pass)."""
        async with self._session_factory() as session:
            row = await session.get(PolymarketPosition, position_id)
            if row is None or row.status != "open":
                return None
            snap = _snapshot(row)

        if self._paper:
            filled_shares, fill_price = snap["quantity"], min_price
        else:
            try:
                result = await self._client.place_polymarket_sell(
                    market_slug=snap["market_slug"], outcome=snap["outcome"],
                    shares=snap["quantity"], min_price=min_price,
                    client_order_id=f"{position_id}:sell",
                )
            except OrderPlacementError as exc:
                _log.error(
                    "polymarket_sell_failed id=%s market=%s kind=%s err=%s",
                    position_id, snap["market_slug"], exc.kind, exc,
                )
                await self._safe_alert("polymarket_sell_failed", {
                    "market_slug": snap["market_slug"],
                    "outcome": snap["outcome"], "kind": exc.kind,
                    "detail": str(exc),
                })
                return None
            if result.status != "filled" or result.filled_shares <= 0:
                _log.info(
                    "polymarket_sell_resting id=%s order_id=%s",
                    position_id, result.order_id,
                )
                return None
            filled_shares, fill_price = result.filled_shares, result.avg_fill_price

        usdc_out = round(filled_shares * fill_price, 6)
        return await self._close_to_trade(
            position_id, exit_price=fill_price, usdc_out=usdc_out,
            exit_reason="sold", alert_event="polymarket_sold",
        )

    # ── 3. Settlement + redemption ──────────────────────────────────────────

    async def settle_resolved(
        self, position_id: str, *, won: bool,
    ) -> CloseResult | None:
        """Book a resolved market: winners pay $1/share, losers $0. Used in
        paper mode and as the booking step behind redemption."""
        exit_price = 1.0 if won else 0.0
        async with self._session_factory() as session:
            row = await session.get(PolymarketPosition, position_id)
            if row is None or row.status != "open":
                return None
            usdc_out = round(row.quantity * exit_price, 6)
        return await self._close_to_trade(
            position_id, exit_price=exit_price, usdc_out=usdc_out,
            exit_reason="resolved_win" if won else "resolved_loss",
            alert_event="polymarket_settled",
        )

    async def redeem_and_settle(
        self, position_id: str, *, won: bool,
    ) -> CloseResult | None:
        """Live path: claim the on-chain USDC for a resolved winner via the
        injected redeemer, then book the trade. A loser needs no on-chain
        redemption — it just settles at $0. In paper mode this is identical to
        ``settle_resolved`` (no chain call)."""
        if won and not self._paper:
            async with self._session_factory() as session:
                row = await session.get(PolymarketPosition, position_id)
                if row is None or row.status != "open":
                    return None
                condition_id = row.condition_id
            if condition_id:
                try:
                    await self._client.redeem_resolved(condition_id)
                except Exception as exc:
                    _log.error(
                        "polymarket_redeem_failed id=%s condition=%s err=%s",
                        position_id, condition_id, exc,
                    )
                    await self._safe_alert("polymarket_redeem_failed", {
                        "position_id": position_id,
                        "condition_id": condition_id, "detail": str(exc),
                    })
                    return None
        return await self.settle_resolved(position_id, won=won)

    # ── 3. Resolution detection (audit CR3) ─────────────────────────────────

    async def settle_resolved_positions(
        self,
        resolve_market: Callable[[str], Awaitable[Any]],
    ) -> int:
        """Detect resolved markets among open positions and book/redeem them.

        For each open position, fetch its market (incl. closed) via
        ``resolve_market``. When the market is closed with a decisive resolved
        split, determine whether OUR outcome won and call ``redeem_and_settle``
        — which claims the on-chain pUSD for a live winner and books the trade,
        freeing capital against the exposure cap. This is the pass that
        actually claims winnings over a multi-day run (the loop previously only
        marked-to-market). Returns the number of positions settled.
        """
        async with self._session_factory() as session:
            rows = (await session.execute(
                select(PolymarketPosition).where(
                    PolymarketPosition.status == "open"
                )
            )).scalars().all()
            targets = [(r.id, r.market_slug, r.outcome) for r in rows]

        settled = 0
        for pid, slug, outcome in targets:
            try:
                market = await resolve_market(slug)
            except Exception as exc:  # pragma: no cover - defensive
                _log.warning(
                    "polymarket_resolve_check_failed id=%s market=%s err=%s",
                    pid, slug, exc,
                )
                continue
            won = _resolved_winner(market, outcome)
            if won is None:
                continue  # not resolved / not a clean split -> leave open
            result = await self.redeem_and_settle(pid, won=won)
            if result is not None:
                settled += 1
                _log.info(
                    "polymarket_position_settled id=%s market=%s outcome=%s won=%s",
                    pid, slug, outcome, won,
                )
        return settled

    # ── shared close path ───────────────────────────────────────────────────

    async def _close_to_trade(
        self,
        position_id: str,
        *,
        exit_price: float,
        usdc_out: float,
        exit_reason: str,
        alert_event: str,
    ) -> CloseResult | None:
        """Move an open position into ``polymarket_trades`` (the documented
        lifecycle: the row *moves*). Idempotent: a second call finds the row
        already gone and returns None."""
        async with self._session_factory() as session:
            row = await session.get(PolymarketPosition, position_id)
            if row is None or row.status != "open":
                return None
            # Capture everything we need into locals while the row is still
            # attached — it is deleted below and read again after commit.
            signal_id = row.signal_id
            market_slug = row.market_slug
            market_question = row.market_question
            outcome = row.outcome
            confidence = row.confidence
            paper = bool(row.paper)
            usdc_in = float(row.usdc_in or 0.0)
            realized = round(usdc_out - usdc_in, 6)
            pnl_pct = round(realized / usdc_in, 6) if usdc_in > 0 else 0.0
            trade_id = str(uuid.uuid4())
            trade = PolymarketTrade(
                id=trade_id,
                signal_id=signal_id,
                market_slug=market_slug,
                market_question=market_question,
                outcome=row.outcome,
                condition_id=row.condition_id,
                token_id=row.token_id,
                entry_time=row.entry_time,
                entry_price=row.entry_price,
                exit_time=self._now(),
                exit_price=exit_price,
                quantity=row.quantity,
                usdc_in=usdc_in,
                usdc_out=usdc_out,
                realized_pnl=realized,
                realized_pnl_pct=pnl_pct,
                fees_paid=0.0,
                exit_reason=exit_reason,
                payload=None,
                confidence=confidence,
                paper=paper,
            )
            session.add(trade)
            await session.delete(row)
            await session.commit()
        result = CloseResult(
            position_id=position_id, trade_id=trade_id,
            exit_reason=exit_reason, exit_price=exit_price,
            usdc_in=usdc_in, usdc_out=usdc_out, realized_pnl=realized,
            realized_pnl_pct=pnl_pct, paper=paper,
        )
        # Calibration: record one data point per settled bet so the scoreboard
        # can grade per-niche honesty (POLYMARKET-STRATEGY §2I). Best-effort —
        # a calibration write must never break the close. Only graded bets
        # (known confidence) are recorded.
        if confidence is not None:
            await self._record_calibration(
                signal_id=signal_id, confidence=confidence,
                realized_pnl=realized, market_slug=market_slug,
                market_question=market_question, paper=paper,
            )
        _log.info(
            "polymarket_position_closed id=%s reason=%s exit_px=%.4f "
            "usdc_in=%.2f usdc_out=%.2f pnl=%.2f paper=%s",
            position_id, exit_reason, exit_price, result.usdc_in,
            result.usdc_out, result.realized_pnl, result.paper,
        )
        await self._safe_alert(alert_event, {
            "position_id": position_id,
            "market_slug": market_slug,
            "outcome": outcome,
            "exit_reason": exit_reason,
            "realized_pnl": result.realized_pnl,
            "paper": result.paper,
        })
        return result

    async def _record_calibration(
        self,
        *,
        signal_id: str | None,
        confidence: float,
        realized_pnl: float,
        market_slug: str,
        market_question: str | None,
        paper: bool,
    ) -> None:
        """Append one calibration data point for a settled Polymarket bet.

        Same payload shape the perp CalibrationAuditor writes (so the shared
        scoreboard reads both), tagged `venue="polymarket"` + the derived
        `category` for the per-niche breakdown. Best-effort: never raises into
        the close path."""
        try:
            category = classify_category(market_slug, market_question)
            await write_system_event(
                self._session_factory,
                kind="calibration",
                severity="info",
                source="polymarket_reconciler",
                payload={
                    "signal_id": signal_id,
                    "tier": confidence_to_tier(confidence),
                    "confidence": confidence,
                    "won": realized_pnl >= 0,
                    "realized_pnl_usd": realized_pnl,
                    "venue": "polymarket",
                    "category": category,
                    "symbol": market_slug,
                    "paper": paper,
                },
            )
        except Exception as exc:  # pragma: no cover - defensive
            _log.error("polymarket_calibration_write_failed err=%s", exc)

    async def _safe_alert(self, event: str, payload: dict[str, Any]) -> None:
        if self._alert is None:
            return
        try:
            await self._alert(event, payload)
        except Exception as exc:  # pragma: no cover - defensive
            _log.error("polymarket_alert_failed event=%s err=%s", event, exc)


def _resolved_winner(market: Any, outcome: str) -> bool | None:
    """Whether our ``outcome`` won a cleanly-resolved binary market.

    Returns True/False when ``market`` is closed with a decisive 1/0 split,
    or None when it is not resolved or the split is ambiguous (still trading,
    or a 50/50 void) — the caller then leaves the position open rather than
    mis-settling it. Duck-typed so a fake (or GammaMarket) both work.
    """
    if market is None or not getattr(market, "closed", False):
        return None
    prices = list(getattr(market, "outcome_prices", []) or [])
    if len(prices) < 2:
        return None
    yes_p, no_p = float(prices[0]), float(prices[1])
    decisive = (
        (yes_p >= 0.99 and no_p <= 0.01) or (no_p >= 0.99 and yes_p <= 0.01)
    )
    if not decisive:
        return None
    return prices[0 if outcome == "yes" else 1] >= 0.5


def _snapshot(row: PolymarketPosition) -> dict[str, Any]:
    """Plain-dict snapshot of the fields a close needs, captured while the
    row is still attached to its session."""
    return {
        "market_slug": row.market_slug,
        "outcome": row.outcome,
        "quantity": int(row.quantity or 0),
        "usdc_in": float(row.usdc_in or 0.0),
    }


__all__ = [
    "CloseResult",
    "PolymarketReconciler",
    "ReconcileSummary",
]

"""Polymarket execution path (Phase 7.5 step 5).

Self-contained, fully-testable core that turns a `ProposedPolymarketOrder`
into a live (or paper-simulated) position:

    proposed -> evaluate_polymarket_order (risk re-check)
             -> place (live CLOB GTC limit | paper immediate fill)
             -> persist a polymarket_positions row

Both the LLM event-router Polymarket path and the structural-arb scanner
route through here, so the risk gate and persistence live in ONE tested
place rather than being duplicated in the orchestrator and the scanner.
The `main.py` wiring only constructs this (credential-gated) and calls
`execute()`; it holds no Polymarket logic itself.

Paper mode is the simulator: a GTC limit at `max_entry_price` is assumed
to fill immediately at that price (Polymarket fills are taker-style when
priced at/above the ask). This satisfies the paper -> reconcile -> live
discipline (CLAUDE.md) without a separate paper-client class.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.execution.protocol import PolymarketClient
from thabrew.llm.schemas import LLMProposal
from thabrew.risk.manager import (
    REASON_CODES,
    RiskConfig,
    evaluate_polymarket_order,
    polymarket_event_size_usd,
)
from thabrew.storage.models import PolymarketPosition
from thabrew.storage.schemas import (
    ApprovedPolymarketOrder,
    OrderPlacementError,
    PolymarketAccountState,
    PolymarketOrderResult,
    ProposedPolymarketOrder,
    RejectedPolymarketOrder,
)

_log = logging.getLogger(__name__)

PolymarketAccountStateProvider = Callable[
    [ProposedPolymarketOrder], Awaitable[PolymarketAccountState | None]
]
AlertCallback = Callable[[str, dict[str, Any]], Awaitable[None]]


class PolymarketExecutor:
    """Risk-gate + place + persist for a single Polymarket leg."""

    def __init__(
        self,
        *,
        client: PolymarketClient,
        account_state_provider: PolymarketAccountStateProvider,
        session_factory: async_sessionmaker[AsyncSession] | Callable[[], Any],
        risk_config: RiskConfig | None = None,
        paper: bool = False,
        alert: AlertCallback | None = None,
        time_provider: Callable[[], datetime] | None = None,
    ) -> None:
        self._client = client
        self._account_state_provider = account_state_provider
        self._session_factory = session_factory
        self._cfg = risk_config or RiskConfig()
        self._paper = paper
        self._alert = alert
        self._now = time_provider or (lambda: datetime.now(UTC))

    async def execute(
        self, proposed: ProposedPolymarketOrder,
    ) -> ApprovedPolymarketOrder | RejectedPolymarketOrder | None:
        """Run the full path for one pre-sized leg (used by the arb
        scanner, whose legs are sized to equal shares). Returns the risk
        verdict, or None when account state is unavailable."""
        state = await self._account_state_provider(proposed)
        if state is None:
            await self._no_state(proposed)
            return None
        return await self._execute_with_state(proposed, state)

    async def execute_event_proposal(
        self, proposal: LLMProposal, signal_id: str,
    ) -> ApprovedPolymarketOrder | RejectedPolymarketOrder | None:
        """Entry point for an LLM event-router Polymarket proposal.

        Maps the LLMProposal -> ProposedPolymarketOrder, sizes the
        position via the confidence tier (capped at the per-position
        limit, which binds first for a small book — docs/03 Part B), then
        runs the standard risk -> place -> persist path.
        """
        if proposal.venue != "polymarket" or proposal.side not in ("yes", "no"):
            raise ValueError(
                f"not a polymarket proposal: venue={proposal.venue} "
                f"side={proposal.side}"
            )
        entry_price = float(proposal.polymarket_entry_price_max or 0.0)
        target_price = float(proposal.polymarket_target_price or 0.0)
        # A provisional order (placeholder size) so the account-state
        # provider can build market context; size doesn't affect that.
        provisional = ProposedPolymarketOrder(
            signal_id=signal_id,
            market_slug=proposal.symbol_or_market,
            outcome=proposal.side,
            max_entry_price=entry_price,
            target_exit_price=target_price,
            position_size_usd=self._cfg.polymarket_max_per_position_usd,
            source_strategy="event",
            confidence=proposal.confidence,
        )
        # Edge gate (POLYMARKET-STRATEGY §0/§2C). The fair-value target must
        # clear the entry by a minimum margin, else there is no/insufficient
        # edge — this is an *alpha* decision the executor makes before sizing,
        # distinct from the ruin-rail risk manager. Arb legs (execute()) are
        # exempt: their edge is structural, not directional.
        edge = target_price - entry_price
        if edge < self._cfg.polymarket_min_edge:
            return await self._reject_edge(provisional, edge)
        state = await self._account_state_provider(provisional)
        if state is None:
            await self._no_state(provisional)
            return None
        size = self._size_event_position(proposal.confidence, entry_price, state)
        proposed = provisional.model_copy(update={"position_size_usd": size})
        return await self._execute_with_state(proposed, state)

    def _size_event_position(
        self, confidence: float, entry_price: float,
        state: PolymarketAccountState,
    ) -> float:
        """Confidence-tier x convexity sizing for an event-router bet, capped
        at the per-position limit. The price-aware convexity multiplier sizes
        UP cheap convex entries and DOWN expensive ones (POLYMARKET-STRATEGY
        §2C); the per-position + exposure caps still bind on top."""
        return polymarket_event_size_usd(
            confidence, entry_price, state.active_capital_usd, self._cfg,
        )

    async def _reject_edge(
        self, proposed: ProposedPolymarketOrder, edge: float,
    ) -> RejectedPolymarketOrder:
        """Build + alert an insufficient-edge rejection (no order placed)."""
        detail = (
            f"edge={edge:.3f} (target {proposed.target_exit_price:.2f} - "
            f"entry {proposed.max_entry_price:.2f}) < min "
            f"{self._cfg.polymarket_min_edge:.3f}"
        )
        verdict = RejectedPolymarketOrder(
            proposed=proposed,
            reason=REASON_CODES["POLYMARKET_INSUFFICIENT_EDGE"],
            detail=detail,
        )
        _log.info(
            "polymarket_edge_rejected market=%s outcome=%s %s",
            proposed.market_slug, proposed.outcome, detail,
        )
        await self._safe_alert("polymarket_rejected", {
            "market_slug": proposed.market_slug,
            "outcome": proposed.outcome,
            "reason": verdict.reason,
            "detail": detail,
        })
        return verdict

    async def _no_state(self, proposed: ProposedPolymarketOrder) -> None:
        _log.error(
            "polymarket_execute_no_state market=%s outcome=%s",
            proposed.market_slug, proposed.outcome,
        )
        await self._safe_alert("polymarket_execute_failed", {
            "market_slug": proposed.market_slug,
            "outcome": proposed.outcome,
            "reason": "no_account_state",
        })

    async def _execute_with_state(
        self,
        proposed: ProposedPolymarketOrder,
        state: PolymarketAccountState,
    ) -> ApprovedPolymarketOrder | RejectedPolymarketOrder | None:
        verdict = evaluate_polymarket_order(proposed, state, self._cfg)
        if isinstance(verdict, RejectedPolymarketOrder):
            await self._safe_alert("polymarket_rejected", {
                "market_slug": proposed.market_slug,
                "outcome": proposed.outcome,
                "reason": verdict.reason,
                "detail": verdict.detail,
            })
            return verdict

        assert isinstance(verdict, ApprovedPolymarketOrder)
        result = await self._place(proposed, verdict)
        if result is None:
            return verdict  # placement failed; alert already fired

        # Only persist when the CLOB actually filled (or paper fill). A
        # resting GTC with no fill is left to the reconciliation loop.
        if result.status == "filled" and result.filled_shares > 0:
            await self._persist_position(proposed, verdict, result, state)
            await self._safe_alert("polymarket_executed", {
                "market_slug": proposed.market_slug,
                "outcome": proposed.outcome,
                "shares": result.filled_shares,
                "avg_price": result.avg_fill_price,
                "usdc_in": round(result.filled_shares * result.avg_fill_price, 4),
                "paper": self._paper,
            })
        else:
            _log.info(
                "polymarket_order_resting market=%s outcome=%s order_id=%s",
                proposed.market_slug, proposed.outcome, result.order_id,
            )
        return verdict

    async def _place(
        self,
        proposed: ProposedPolymarketOrder,
        verdict: ApprovedPolymarketOrder,
    ) -> PolymarketOrderResult | None:
        client_order_id = f"{proposed.signal_id}:{proposed.outcome}"
        if self._paper:
            # Simulator: a GTC limit at max_entry_price fills immediately
            # at that price (taker-style). No real order leaves the box.
            _log.info(
                "polymarket_paper_fill market=%s outcome=%s shares=%d px=%.4f",
                proposed.market_slug, proposed.outcome, verdict.shares,
                verdict.max_entry_price,
            )
            return PolymarketOrderResult(
                market_slug=proposed.market_slug,
                outcome=proposed.outcome,
                token_id=proposed.token_id,
                order_id=f"paper-{client_order_id}",
                status="filled",
                filled_shares=verdict.shares,
                avg_fill_price=verdict.max_entry_price,
                raw={"paper": True},
            )
        try:
            return await self._client.place_polymarket_limit(
                market_slug=proposed.market_slug,
                outcome=proposed.outcome,
                shares=verdict.shares,
                max_price=verdict.max_entry_price,
                client_order_id=client_order_id,
            )
        except OrderPlacementError as exc:
            _log.error(
                "polymarket_place_failed market=%s outcome=%s kind=%s err=%s",
                proposed.market_slug, proposed.outcome, exc.kind, exc,
            )
            await self._safe_alert("polymarket_place_failed", {
                "market_slug": proposed.market_slug,
                "outcome": proposed.outcome,
                "kind": exc.kind,
                "detail": str(exc),
            })
            return None

    async def _persist_position(
        self,
        proposed: ProposedPolymarketOrder,
        verdict: ApprovedPolymarketOrder,
        result: PolymarketOrderResult,
        state: PolymarketAccountState | None = None,
    ) -> None:
        usdc_in = round(result.filled_shares * result.avg_fill_price, 6)
        # Prefer the proposal's condition_id; fall back to the resolved market
        # context (Gamma) so resolved winners can be redeemed on-chain (CR4).
        condition_id = proposed.condition_id or (
            state.condition_id if state is not None else ""
        ) or None
        row = PolymarketPosition(
            id=str(uuid.uuid4()),
            signal_id=proposed.signal_id,
            market_slug=proposed.market_slug,
            market_question=proposed.market_question,
            outcome=proposed.outcome,
            condition_id=condition_id,
            token_id=proposed.token_id or result.token_id,
            entry_time=self._now(),
            entry_price=result.avg_fill_price,
            quantity=result.filled_shares,
            usdc_in=usdc_in,
            target_exit_price=proposed.target_exit_price,
            resolution_time=None,
            current_mark_price=result.avg_fill_price,
            status="open",
            realized_pnl=None,
            exchange_order_id=result.order_id,
            last_synced_at=self._now(),
            confidence=proposed.confidence,
            paper=self._paper,
        )
        async with self._session_factory() as session:
            session.add(row)
            await session.commit()
        _log.info(
            "polymarket_position_persisted id=%s market=%s outcome=%s "
            "shares=%d usdc_in=%.2f paper=%s",
            row.id, proposed.market_slug, proposed.outcome,
            result.filled_shares, usdc_in, self._paper,
        )

    async def _safe_alert(self, event: str, payload: dict[str, Any]) -> None:
        if self._alert is None:
            return
        try:
            await self._alert(event, payload)
        except Exception as exc:  # pragma: no cover - defensive
            _log.error("polymarket_alert_failed event=%s err=%s", event, exc)


__all__ = ["PolymarketAccountStateProvider", "PolymarketExecutor"]

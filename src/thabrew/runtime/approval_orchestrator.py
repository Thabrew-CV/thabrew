"""Approval orchestrator — Phase 7 step 6.

Wires the event scanner's `approval_submit` callback to the
`ApprovalManager` + execute path:

  scanner -> ApprovalOrchestrator.submit(proposal, card, signal_id)
    -> ApprovalManager.submit(...)        # Telegram card sent
    -> operator taps Approve in Telegram
    -> TelegramBot's CallbackQueryHandler invokes
       ApprovalManager.decide(signal_id, APPROVED)
    -> ApprovalManager fires the per-proposal on_decision callback
    -> _on_approved() runs the risk-manager RE-CHECK (belt-and-braces
       per Phase 7 decision (i)) + routes through VenueDispatcher
       for perp proposals. Polymarket / hedge proposals raise a
       clean "Phase 7.5 required" error that surfaces as a Telegram
       message.

The re-check is the gate that catches state-drift in the 15-min
approval window: by the time the operator taps Approve, bot_status
may have flipped to halted, equity may have moved, another position
on the same symbol may have opened. The re-check applies the same
risk rules to the live state.

The orchestrator is constructed once at runtime startup with all the
collaborators bound. The scanner only sees the `submit(...)`
callable.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.execution.order_manager import OrderManager
from thabrew.llm.schemas import LLMProposal
from thabrew.monitoring.approval import (
    ApprovalDecision,
    ApprovalManager,
    PendingApproval,
)
from thabrew.risk.manager import RiskConfig, evaluate_perp_order
from thabrew.runtime.dispatcher import UnknownVenue, VenueDispatcher
from thabrew.runtime.polymarket_executor import PolymarketExecutor
from thabrew.storage.models import Signal as SignalRow
from thabrew.storage.schemas import (
    AccountState,
    ApprovedOrder,
    OrderPlacementError,
    ProposedOrder,
    RejectedOrder,
)

_log = logging.getLogger(__name__)


AccountStateProvider = Callable[[ProposedOrder], Awaitable[AccountState | None]]
"""Same shape as the scanner's pre-check provider — reused so the
re-check sees the same state-building logic as the initial check."""


CurrentPriceProvider = Callable[[LLMProposal], Awaitable[float | None]]
"""Same shape as the scanner's price provider — used by the re-check
so the rebuilt `ProposedOrder.entry_price_ref` carries the live mid.
Without this the risk-manager re-check sizes against $1.0 and produces
nonsense stop / TP prices."""


AlertCallback = Callable[[str, dict[str, Any]], Awaitable[None]]
"""Surface decision-time events to the operator's alerting channel."""


class ApprovalOrchestrator:
    """Glue between the scanner and the execute path."""

    def __init__(
        self,
        *,
        approval_manager: ApprovalManager,
        dispatcher: VenueDispatcher | None,
        account_state_provider: AccountStateProvider,
        current_price_provider: CurrentPriceProvider | None = None,
        session_factory: async_sessionmaker[AsyncSession] | Callable[[], Any] | None = None,
        risk_config: RiskConfig | None = None,
        alert: AlertCallback | None = None,
        time_provider: Callable[[], datetime] | None = None,
        auto_execute_confidence_floor: float = 1.01,
        polymarket_executor: PolymarketExecutor | None = None,
    ) -> None:
        self._approvals = approval_manager
        self._dispatcher = dispatcher
        # Phase 7.5: when wired (POLYMARKET creds present), polymarket
        # proposals execute through here instead of being deferred.
        self._pm_executor = polymarket_executor
        self._account_state_provider = account_state_provider
        self._current_price_provider = current_price_provider
        # Optional session factory: when wired, every decision updates
        # the matching `signals` row so the dashboard can report
        # approved / rejected / timed-out outcomes alongside the
        # scanner's initial-outcome rows.
        self._session_factory = session_factory
        self._cfg = risk_config or RiskConfig()
        self._alert = alert
        self._now = time_provider or (lambda: datetime.now(UTC))
        # Phase A: auto-execute floor. When a proposal's confidence
        # meets or exceeds this, the orchestrator BYPASSES the Telegram
        # approval card and routes straight to _on_approved(). Operator
        # gets a "executed" notification, not an "approve?" card. Default
        # 1.01 = never auto-execute (preserves the pre-Phase-A behavior).
        # Only applies in live mode; paper has always auto-executed via
        # the existing scanner→dispatcher path even with this orchestrator.
        if not 0.0 <= auto_execute_confidence_floor <= 1.01:
            raise ValueError(
                f"auto_execute_confidence_floor must be in [0, 1.01], "
                f"got {auto_execute_confidence_floor!r}"
            )
        self._auto_execute_floor = auto_execute_confidence_floor

    # ── Public ─────────────────────────────────────────────────────────────

    async def submit(
        self, proposal: LLMProposal, card: str, signal_id: str,
    ) -> None:
        """Register the proposal with the ApprovalManager — OR auto-execute
        if confidence meets the auto-execute floor.

        Closes over `proposal` so the per-proposal decision callback
        has typed access to the full LLM emission, not just the dict
        round-trip through the ApprovalManager's `proposal` field.
        """
        # Phase A: confidence-floor short-circuit. If the operator has set
        # LIVE_AUTO_EXECUTE_CONFIDENCE_FLOOR (default 1.01 = disabled) below
        # the proposal's confidence, we bypass the Telegram approval card
        # and execute immediately. Risk floors all still apply via the
        # belt-and-braces re-check inside _on_approved.
        if proposal.confidence >= self._auto_execute_floor:
            _log.info(
                "auto_execute_engaged signal=%s venue=%s symbol=%s "
                "confidence=%.3f floor=%.3f",
                signal_id, proposal.venue, proposal.symbol_or_market,
                proposal.confidence, self._auto_execute_floor,
            )
            # Best-effort Telegram notification so the operator knows
            # something fired. Failure here MUST NOT block execution.
            if self._alert is not None:
                try:
                    await self._alert(
                        "auto_executing",
                        {
                            "signal_id": signal_id,
                            "venue": proposal.venue,
                            "symbol": proposal.symbol_or_market,
                            "side": proposal.side,
                            "confidence": proposal.confidence,
                            "card": card,
                        },
                    )
                except Exception as exc:
                    _log.warning(
                        "auto_execute_alert_failed signal=%s err=%s",
                        signal_id, exc,
                    )
            # Bypass ApprovalManager.submit; go straight to the
            # re-check + dispatch path.
            await self._on_approved(proposal, signal_id)
            return
        # Otherwise fall through to the original Telegram-approval flow.
        await self._approvals.submit(
            signal_id=signal_id,
            proposal=proposal.model_dump(mode="json"),
            message=card,
            on_decision=self._make_decision_handler(proposal),
        )

    # ── Decision callback factory ──────────────────────────────────────────

    def _make_decision_handler(
        self, proposal: LLMProposal,
    ) -> Callable[[PendingApproval, ApprovalDecision], Awaitable[None]]:
        """Build a closure over the typed proposal so on_decision can
        type-check the venue + side without re-parsing the dict."""

        async def handler(
            pa: PendingApproval, decision: ApprovalDecision,
        ) -> None:
            await self._handle_decision(proposal, pa, decision)

        return handler

    async def _handle_decision(
        self,
        proposal: LLMProposal,
        pa: PendingApproval,
        decision: ApprovalDecision,
    ) -> None:
        signal_id = pa.signal_id
        if decision == ApprovalDecision.APPROVED:
            await self._on_approved(proposal, signal_id)
        elif decision == ApprovalDecision.REJECTED:
            _log.info(
                "approval_rejected signal=%s venue=%s symbol=%s",
                signal_id, proposal.venue, proposal.symbol_or_market,
            )
            await self._update_signal_outcome(
                signal_id, "approval_rejected", "operator declined",
            )
        elif decision == ApprovalDecision.TIMEOUT:
            _log.info(
                "approval_timed_out signal=%s venue=%s symbol=%s sent_at=%s",
                signal_id, proposal.venue, proposal.symbol_or_market,
                pa.sent_at.isoformat(),
            )
            await self._update_signal_outcome(
                signal_id, "approval_timeout", "15min window elapsed",
            )
        else:
            # SNOOZED is handled inside ApprovalManager; not surfaced
            # here. Defensive log if a new decision type arrives.
            _log.warning(
                "approval_unknown_decision signal=%s decision=%s",
                signal_id, decision,
            )

    # ── Signal-row maintenance (dashboard feed) ────────────────────────────

    async def _update_signal_outcome(
        self, signal_id: str, outcome: str, reason: str | None,
    ) -> None:
        """Patch the signals row written by EventScanner with the
        post-decision outcome. No-op when no session_factory is wired."""
        if self._session_factory is None:
            return
        try:
            async with self._session_factory() as session:
                row = await session.get(SignalRow, signal_id)
                if row is None:
                    return
                row.outcome = outcome
                if reason:
                    row.outcome_reason = reason[:64]
                await session.commit()
        except Exception as exc:
            _log.error(
                "approval_signal_update_failed signal=%s outcome=%s err=%s",
                signal_id, outcome, exc,
            )

    # ── Execute path (APPROVED only) ───────────────────────────────────────

    async def _on_approved(
        self, proposal: LLMProposal, signal_id: str,
    ) -> None:
        """Re-check the proposal against current state, then route to
        the dispatcher (perp), the Polymarket executor (polymarket), or
        refuse with a clear message (hedge — still deferred)."""
        # Phase 7.5: polymarket proposals execute through the Polymarket
        # executor when it's wired (POLYMARKET creds present); otherwise
        # they fall through to the deferred-venue refusal below.
        if proposal.venue == "polymarket" and self._pm_executor is not None:
            verdict = await self._pm_executor.execute_event_proposal(
                proposal, signal_id,
            )
            outcome = (
                "approval_executed"
                if type(verdict).__name__ == "ApprovedPolymarketOrder"
                else "approval_recheck_failed"
            )
            await self._update_signal_outcome(
                signal_id, outcome, f"polymarket {proposal.symbol_or_market}",
            )
            return

        # Hedge legs (and polymarket when the executor isn't wired) are
        # still deferred: clean refusal, surfaced to alerts.
        if proposal.venue in ("polymarket", "hedge"):
            _log.info(
                "approval_routed_to_deferred_venue signal=%s venue=%s",
                signal_id, proposal.venue,
            )
            await self._update_signal_outcome(
                signal_id,
                "approval_deferred_phase_7_5",
                "operator approved but venue execution deferred",
            )
            await self._safe_alert(
                "approval_routed_to_deferred_venue",
                {
                    "signal_id": signal_id,
                    "venue": proposal.venue,
                    "symbol_or_market": proposal.symbol_or_market,
                    "message": (
                        f"Approved {proposal.venue} proposal but execution "
                        "is deferred to Phase 7.5 — no order placed."
                    ),
                },
            )
            return

        # Perp re-check. Pull a fresh mid so the rebuilt ProposedOrder
        # carries the live entry reference — state may have drifted
        # in the 15-min approval window and the original card's price
        # is stale by definition.
        entry_price_ref = await self._fetch_entry_ref(proposal)
        if entry_price_ref is None or entry_price_ref <= 0:
            _log.error(
                "approval_recheck_no_mid signal=%s symbol=%s",
                signal_id, proposal.symbol_or_market,
            )
            await self._safe_alert(
                "approval_recheck_failed",
                {
                    "signal_id": signal_id,
                    "reason": "no_current_price",
                    "venue": proposal.venue,
                    "symbol": proposal.symbol_or_market,
                },
            )
            return

        proposed = ProposedOrder(
            signal_id=signal_id,
            venue=proposal.venue,  # type: ignore[arg-type]
            symbol=proposal.symbol_or_market,
            side=proposal.side,  # type: ignore[arg-type]
            suggested_stop_pct=proposal.suggested_stop_pct or 0.0,
            suggested_tp_pct=proposal.suggested_tp_pct or 0.0,
            source_strategy="event",
            entry_price_ref=entry_price_ref,
            confidence=proposal.confidence,
        )
        state = await self._account_state_provider(proposed)
        if state is None:
            _log.error(
                "approval_recheck_no_state signal=%s symbol=%s",
                signal_id, proposed.symbol,
            )
            await self._safe_alert(
                "approval_recheck_failed",
                {
                    "signal_id": signal_id,
                    "reason": "no_account_state",
                    "venue": proposal.venue,
                    "symbol": proposed.symbol,
                },
            )
            return

        verdict = evaluate_perp_order(proposed, state, self._cfg)
        if isinstance(verdict, RejectedOrder):
            _log.warning(
                "approval_recheck_rejected signal=%s reason=%s detail=%s",
                signal_id, verdict.reason, verdict.detail,
            )
            await self._safe_alert(
                "approval_recheck_failed",
                {
                    "signal_id": signal_id,
                    "reason": verdict.reason,
                    "detail": verdict.detail,
                    "venue": proposal.venue,
                    "symbol": proposed.symbol,
                },
            )
            return

        assert isinstance(verdict, ApprovedOrder)
        if self._dispatcher is None:
            _log.error(
                "approval_no_dispatcher signal=%s venue=%s",
                signal_id, proposal.venue,
            )
            await self._safe_alert(
                "approval_no_dispatcher",
                {"signal_id": signal_id, "venue": proposal.venue},
            )
            return

        try:
            om: OrderManager = self._dispatcher.order_manager_for(proposal.venue)
        except UnknownVenue as exc:
            _log.error(
                "approval_unknown_venue signal=%s venue=%s err=%s",
                signal_id, proposal.venue, exc,
            )
            await self._safe_alert(
                "approval_unknown_venue",
                {"signal_id": signal_id, "venue": proposal.venue, "err": str(exc)},
            )
            return

        try:
            position = await om.place(verdict)
        except OrderPlacementError as exc:
            _log.error(
                "approval_place_failed signal=%s venue=%s symbol=%s kind=%s",
                signal_id, proposal.venue, proposed.symbol, exc.kind,
            )
            await self._safe_alert(
                "approval_place_failed",
                {
                    "signal_id": signal_id,
                    "venue": proposal.venue,
                    "symbol": proposed.symbol,
                    "kind": exc.kind,
                    "detail": str(exc),
                },
            )
            return

        # Report the ACTUAL filled notional (qty x entry), not the risk
        # manager's *intended* size. They diverge when the venue partially
        # fills a margin-starved order — e.g. risk sized $68 but only $0.09
        # filled. Showing the intended figure misled the operator about
        # real exposure. The filled position is the truth.
        actual_notional = position.quantity * position.entry_price
        _log.info(
            "approval_executed signal=%s venue=%s symbol=%s position_id=%s "
            "quantity=%.6f leverage=%.2f notional=%.2f intended_notional=%.2f",
            signal_id, proposal.venue, position.symbol, position.id,
            position.quantity, position.leverage,
            actual_notional, verdict.notional_usd,
        )
        await self._safe_alert(
            "approval_executed",
            {
                "signal_id": signal_id,
                "venue": proposal.venue,
                "symbol": position.symbol,
                "position_id": position.id,
                "quantity": position.quantity,
                "leverage": position.leverage,
                "notional_usd": actual_notional,
            },
        )

    # ── Internal ───────────────────────────────────────────────────────────

    async def _fetch_entry_ref(self, proposal: LLMProposal) -> float | None:
        """Pull the live mid for the proposal's symbol so the re-check
        sizes against current market state, not the original card's
        snapshot. None when no provider is wired or it fails."""
        if self._current_price_provider is None:
            return None
        try:
            return await self._current_price_provider(proposal)
        except Exception as exc:
            _log.warning(
                "approval_recheck_price_provider_failed symbol=%s err=%s",
                proposal.symbol_or_market, exc,
            )
            return None

    async def _safe_alert(self, event: str, payload: dict[str, Any]) -> None:
        if self._alert is None:
            return
        try:
            await self._alert(event, payload)
        except Exception as exc:  # pragma: no cover - defensive
            _log.error("approval_alert_failed event=%s err=%s", event, exc)


__all__ = [
    "AccountStateProvider",
    "AlertCallback",
    "ApprovalOrchestrator",
    "CurrentPriceProvider",
]

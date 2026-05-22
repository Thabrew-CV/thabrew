"""LLM event scanner — Phase 7 step 5.

Composes the upstream pieces built in steps 1-4 into a single
`scan_once()` orchestrator:

  1. Poll every configured feed concurrently → raw FeedItems.
  2. Pre-LLM filter: dedup against caller-supplied seen_ids, age cap,
     symbol relevance.
  3. Cap per-batch at 20; split into multiple sequential LLM calls
     when the surviving stream exceeds the batch size (per ambiguity #4
     from the Phase 7 kickoff).
  4. For each batch: render the prompt → LLMClient.call() →
     parse_llm_response() → collect proposals.
  5. Aggregate proposals across batches; cap to `max_proposals_per_scan`.
  6. For each proposal: run the risk-manager pre-check at emit time
     per approval-flow decision (i). Drops rejected proposals before
     the operator is pinged.
  7. Render the Telegram approval card and (in production) hand to
     `ApprovalManager.submit(...)`. The pre-check + render are the
     core of step 5; live Telegram wiring is exercised by step 6.

The scanner is independent of the runtime composer — `scan_once()` is
a one-shot async function callable from tests, from a CLI smoke
script, or from a TaskGroup that loops it at `scan_interval_s`.

Polymarket / hedge proposals: per ambiguity #1, these surface to
Telegram so the operator can see what the LLM found, but the
dispatcher's execute path raises a clear "Phase 7.5 required" error.
The approval card itself notes that — see `monitoring/approval_card.py`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Awaitable, Callable, Container, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.data.feeds.base import FeedClient
from thabrew.llm.client import LLMClient, LLMScannerHalted
from thabrew.llm.parser import parse_llm_response
from thabrew.llm.prefilter import RelevanceConfig, pre_filter_items
from thabrew.llm.prompts import EVENT_ANALYSIS_TOOL, render_event_analysis_prompt
from thabrew.llm.schemas import FeedItem, LLMProposal
from thabrew.monitoring.approval_card import render_approval_card
from thabrew.risk.manager import RiskConfig, evaluate_perp_order
from thabrew.storage.models import Signal as SignalRow
from thabrew.storage.schemas import (
    AccountState,
    ApprovedOrder,
    ProposedOrder,
    RejectedOrder,
)
from thabrew.storage.system_events import write_system_event

_log = logging.getLogger(__name__)


# Cadence + sizing defaults (spec: docs/02-strategies.md → Strategy 2).
_DEFAULT_SCAN_INTERVAL_S = 5 * 60.0
_DEFAULT_MAX_BATCH_SIZE = 20
_DEFAULT_MAX_PROPOSALS_PER_SCAN = 3


# ────────────────────────────────────────────────────────────────────────────
# Outcome shape.
# ────────────────────────────────────────────────────────────────────────────


_OutcomeStatus = Literal[
    "surfaced",           # passed risk pre-check + approval card rendered
    "rejected_risk",      # risk pre-check rejected (perp only — polymarket/
                          # hedge skip the perp risk manager)
    "skipped_execution",  # surfaced but execution path is deferred (polymarket / hedge)
    "no_perp_risk_state",  # caller didn't supply account state for risk pre-check
]


@dataclass(frozen=True)
class ScanProposalOutcome:
    """Per-proposal outcome from one `scan_once()` call.

    Used for tests, audit logging, and the step-5 smoke run that
    surfaces what the scanner would have sent to Telegram.
    """

    proposal: LLMProposal
    status: _OutcomeStatus
    detail: str | None = None
    approval_card: str | None = None  # populated when status in {surfaced, skipped_execution}
    signal_id: str | None = None


@dataclass(frozen=True)
class ScanResult:
    """Summary of one scan_once() pass."""

    items_polled: int
    items_after_prefilter: int
    llm_batches: int
    proposals_emitted: int
    outcomes: list[ScanProposalOutcome]
    # Phase 7.6e: items surviving the Haiku triage gate (== prefilter count
    # when triage is disabled). Defaults to 0 for legacy positional callers.
    items_after_triage: int = 0


# ────────────────────────────────────────────────────────────────────────────
# Callbacks the scanner invokes.
# ────────────────────────────────────────────────────────────────────────────


AccountStateProvider = Callable[[ProposedOrder], Awaitable[AccountState | None]]
"""Caller-supplied: build an `AccountState` for the proposed perp
order so the risk manager can pre-check. Returns None when the caller
can't (e.g. no market context for the symbol); the scanner treats
that as `no_perp_risk_state` — surface the proposal anyway."""


CurrentPriceProvider = Callable[[LLMProposal], Awaitable[float | None]]
"""Caller-supplied: return the current venue mid for a proposal so
the approval card can surface "BTC at $80,213 right now" context.
Returns None when no price is available (the card omits the line).
For perp proposals: underlying perp mid; for polymarket: YES/NO
share price for the proposed side."""


ApprovalSubmitFn = Callable[[LLMProposal, str, str], Awaitable[None]]
"""Caller-supplied: hand a surfaced proposal + rendered card body +
signal_id to the ApprovalManager. Optional; when None, the scanner
just records the rendered card on the outcome so a smoke run can
inspect it.

Signature: `(proposal, card, signal_id) -> None`. The signal_id is
the scanner's per-proposal uuid; the submit callback is expected to
forward it to `ApprovalManager.submit(signal_id=...)`."""


# ────────────────────────────────────────────────────────────────────────────
# EventScanner.
# ────────────────────────────────────────────────────────────────────────────


class EventScanner:
    """Phase-7 event-driven signal generator. One `scan_once()` =
    poll feeds + LLM call + risk pre-check + approval-card render."""

    def __init__(
        self,
        *,
        feeds: list[FeedClient],
        llm_client: LLMClient,
        account_state_provider: AccountStateProvider | None = None,
        current_price_provider: CurrentPriceProvider | None = None,
        approval_submit: ApprovalSubmitFn | None = None,
        session_factory: async_sessionmaker[AsyncSession] | Callable[[], Any] | None = None,
        relevance_config: RelevanceConfig | None = None,
        risk_config: RiskConfig | None = None,
        approval_window_minutes: int = 15,
        max_batch_size: int = _DEFAULT_MAX_BATCH_SIZE,
        max_proposals_per_scan: int = _DEFAULT_MAX_PROPOSALS_PER_SCAN,
        scan_interval_s: float = _DEFAULT_SCAN_INTERVAL_S,
        time_provider: Callable[[], datetime] | None = None,
        # Phase A — opt-in inference layers. When None, legacy single-call
        # path runs (existing tests cover that). When provided, replaces /
        # augments the LLM call surface.
        multi_angle: Any | None = None,
        verifier: Any | None = None,
        # Phase 7.6e — cheap Haiku triage gate. When provided, runs ONE
        # cheap call after the pre-filter to drop untradeable news before
        # the expensive multi-angle pass. None -> no triage (legacy).
        triage: Any | None = None,
    ) -> None:
        if not feeds:
            raise ValueError("EventScanner requires at least one feed")
        if max_batch_size <= 0:
            raise ValueError("max_batch_size must be > 0")
        if max_proposals_per_scan <= 0:
            raise ValueError("max_proposals_per_scan must be > 0")
        if scan_interval_s <= 0:
            raise ValueError("scan_interval_s must be > 0")
        if approval_window_minutes <= 0:
            raise ValueError("approval_window_minutes must be > 0")
        self._feeds = list(feeds)
        self._llm = llm_client
        self._account_state_provider = account_state_provider
        self._current_price_provider = current_price_provider
        self._approval_submit = approval_submit
        # Optional session factory: when wired, every per-proposal outcome
        # is persisted to the `signals` table so the dashboard's
        # "rejected by risk" diagnostic panel can surface them. When
        # None, scanner runs as before with no DB writes (test-friendly
        # default).
        self._session_factory = session_factory
        self._relevance_cfg = relevance_config or RelevanceConfig()
        self._risk_cfg = risk_config or RiskConfig()
        self._approval_window_minutes = approval_window_minutes
        self._max_batch_size = max_batch_size
        self._max_proposals_per_scan = max_proposals_per_scan
        self._scan_interval_s = scan_interval_s
        self._now = time_provider or (lambda: datetime.now(UTC))
        self._stop_event = asyncio.Event()
        # Phase A injection points.
        self._multi_angle = multi_angle
        self._verifier = verifier
        self._triage = triage

    @property
    def is_running(self) -> bool:
        return not self._stop_event.is_set()

    def request_stop(self) -> None:
        self._stop_event.set()

    # ── Public: one-shot + loop ────────────────────────────────────────────

    async def scan_once(
        self,
        *,
        seen_ids: Container[str],
        account_equity_usd: float,
        open_positions: list[dict[str, Any]] | None = None,
        recent_trades_24h: list[dict[str, Any]] | None = None,
        available_polymarket_markets: list[dict[str, Any]] | None = None,
    ) -> ScanResult:
        """One end-to-end pass. Returns a structured `ScanResult`.

        Args:
            seen_ids: caller-managed dedup container. The scanner does
                not mutate it; the caller records ids of surfaced
                proposals after the scan returns.
            account_equity_usd: current combined equity, threaded into
                both the LLM prompt and the approval card.
            open_positions / recent_trades_24h /
                available_polymarket_markets: optional context for the
                LLM prompt. Defaults to empty lists.
        """
        now = self._now()

        # 1. Poll all feeds concurrently.
        items = await self._poll_feeds()

        # 2. Pre-LLM filter (dedup + age + optional keyword relevance).
        filtered = pre_filter_items(
            items, seen_ids=seen_ids, now=now, config=self._relevance_cfg,
        )

        # 2.5. Haiku triage gate (Phase 7.6e). One cheap call narrows the
        # batch to genuinely-tradeable catalysts before the expensive
        # multi-angle pass — so junk no longer burns the Sonnet budget and
        # the bot stays awake longer. Disabled -> passthrough.
        triaged = filtered
        if self._triage is not None and filtered:
            triaged = await self._triage.select(filtered)

        # 3. Batch + 4. Call LLM per batch.
        proposals: list[LLMProposal] = []
        batches = list(_chunked(triaged, self._max_batch_size))
        for batch in batches:
            batch_proposals = await self._llm_call_for_batch(
                items=batch,
                account_equity_usd=account_equity_usd,
                open_positions=open_positions or [],
                recent_trades_24h=recent_trades_24h or [],
                available_polymarket_markets=available_polymarket_markets or [],
            )
            proposals.extend(batch_proposals)

        # 5. Cap proposals per scan.
        if len(proposals) > self._max_proposals_per_scan:
            _log.info(
                "event_scanner_cap_applied raw=%d cap=%d",
                len(proposals), self._max_proposals_per_scan,
            )
            proposals = proposals[: self._max_proposals_per_scan]

        # 6. Per-proposal: risk pre-check + render + (optional) submit.
        outcomes: list[ScanProposalOutcome] = []
        for proposal in proposals:
            outcome = await self._handle_proposal(
                proposal, account_equity_usd=account_equity_usd,
            )
            outcomes.append(outcome)

        result = ScanResult(
            items_polled=len(items),
            items_after_prefilter=len(filtered),
            llm_batches=len(batches),
            proposals_emitted=len(outcomes),
            outcomes=outcomes,
            items_after_triage=len(triaged),
        )

        # Phase 7.6d: persist a row per scan tick for the dashboard's
        # "Bot status detail" panel. Best-effort; failure does not abort
        # the scan.
        if self._session_factory is not None:
            await write_system_event(
                self._session_factory,
                kind="scanner",
                severity="info",
                source="event_scanner",
                payload={
                    "items_polled": result.items_polled,
                    "items_after_prefilter": result.items_after_prefilter,
                    "items_after_triage": result.items_after_triage,
                    "llm_batches": result.llm_batches,
                    "proposals_emitted": result.proposals_emitted,
                },
                ts=now,
                logger=_log,
            )

        return result

    async def run(
        self,
        *,
        seen_ids: Container[str],
        account_equity_usd: float,
    ) -> None:
        """Loop scan_once at `scan_interval_s` cadence until stop is
        requested. Surfaces LLMScannerHalted by logging + waiting for
        the next tick — the daily budget reset is what unblocks it,
        not the scanner."""
        _log.info(
            "event_scanner_starting feeds=%s interval_s=%.0f",
            [f.source for f in self._feeds], self._scan_interval_s,
        )
        self._stop_event.clear()
        while not self._stop_event.is_set():
            try:
                await self.scan_once(
                    seen_ids=seen_ids,
                    account_equity_usd=account_equity_usd,
                )
            except LLMScannerHalted as exc:
                _log.error("event_scanner_halted_budget: %s", exc)
            except Exception as exc:
                _log.error("event_scanner_tick_failed: %s", exc, exc_info=True)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self._scan_interval_s,
                )
        _log.info("event_scanner_stopped")

    # ── Internals ──────────────────────────────────────────────────────────

    async def _poll_feeds(self) -> list[FeedItem]:
        """Concurrently poll every feed. Per-feed failures are
        absorbed by the feed clients themselves (return [] + log)."""
        results = await asyncio.gather(
            *(f.poll() for f in self._feeds),
            return_exceptions=True,
        )
        items: list[FeedItem] = []
        for feed, result in zip(self._feeds, results, strict=True):
            if isinstance(result, BaseException):
                _log.error(
                    "event_scanner_feed_failed source=%s err=%s",
                    feed.source, result,
                )
                continue
            items.extend(result)
        return items

    async def _llm_call_for_batch(
        self,
        *,
        items: list[FeedItem],
        account_equity_usd: float,
        open_positions: list[dict[str, Any]],
        recent_trades_24h: list[dict[str, Any]],
        available_polymarket_markets: list[dict[str, Any]],
    ) -> list[LLMProposal]:
        if not items:
            # Per ambiguity #4: skip the LLM call entirely if zero
            # items survived pre-filtering.
            return []

        # Phase A: when MultiAngleAnalyzer is wired, delegate the LLM
        # call surface to it (3-pass bull/bear/synth). Legacy single-call
        # path runs unchanged when multi_angle is None — preserving every
        # existing test.
        if self._multi_angle is not None:
            proposals = await self._multi_angle.analyze(
                items=items,
                account_equity_usd=account_equity_usd,
                open_positions=open_positions,
                recent_trades_24h=recent_trades_24h,
                available_polymarket_markets=available_polymarket_markets,
            )
            _log.info(
                "event_scanner_batch_done_multi_angle items=%d proposals=%d",
                len(items), len(proposals),
            )
        else:
            system, user = render_event_analysis_prompt(
                items=items,
                account_equity_usd=account_equity_usd,
                open_positions=open_positions,
                recent_trades_24h=recent_trades_24h,
                available_polymarket_markets=available_polymarket_markets,
            )
            result = await self._llm.call(
                system_prompt=system,
                user_content=user,
                tool=EVENT_ANALYSIS_TOOL,
                purpose="event_analysis",
            )
            proposals = parse_llm_response(
                result.args, request_hash=result.llm_call_id,
            )
            _log.info(
                "event_scanner_batch_done items=%d proposals=%d model=%s cost=$%.6f",
                len(items), len(proposals), result.model_used, result.cost_usd,
            )

        # Phase A: Opus second-opinion verifier on high-conf proposals.
        # `maybe_verify` is a no-op below the threshold so this is cheap
        # when called on a mixed batch. Strong-disagreement → drops the
        # proposal entirely.
        if self._verifier is not None and proposals:
            verified: list[LLMProposal] = []
            for p in proposals:
                vr = await self._verifier.maybe_verify(p, items=items)
                if vr.verified is not None:
                    verified.append(vr.verified)
                _log.info(
                    "event_scanner_verifier signal_venue=%s symbol=%s "
                    "junior_conf=%.3f kept=%s notes=%s",
                    p.venue, p.symbol_or_market, p.confidence,
                    vr.verified is not None, vr.notes,
                )
            proposals = verified

        return proposals

    async def _handle_proposal(
        self, proposal: LLMProposal, *, account_equity_usd: float,
    ) -> ScanProposalOutcome:
        """Per-proposal: risk pre-check (perp only) + render card +
        optionally submit to ApprovalManager.

        Step 6: the risk pre-check returns an `ApprovedOrder` on PASS,
        which we thread into the approval card so the operator sees
        the actual sized notional + leverage. Polymarket + hedge skip
        the perp manager and render with `approved_order=None`.

        Phase 7.6: every outcome is persisted to the `signals` table
        when a `session_factory` is configured. The dashboard reads
        this to surface "filtered out by risk manager" diagnostics.
        """
        signal_id = str(uuid.uuid4())
        approved_order: ApprovedOrder | None = None

        current_price = await self._maybe_fetch_current_price(proposal)

        if proposal.venue in ("hyperliquid", "bybit"):
            terminal, approved_order = await self._perp_pre_check(
                proposal,
                signal_id=signal_id,
                account_equity_usd=account_equity_usd,
                entry_price_ref=current_price,
            )
            if terminal is not None:
                # Persist the terminal-outcome row so the diagnostic
                # panel can surface why the proposal was dropped.
                await self._persist_signal_row(
                    proposal=proposal,
                    signal_id=signal_id,
                    outcome=terminal.status,
                    outcome_reason=terminal.detail,
                )
                return terminal

        generated_at = self._now()
        card = render_approval_card(
            proposal,
            account_equity_usd=account_equity_usd,
            current_market_price=current_price,
            generated_at=generated_at,
            approval_window_minutes=self._approval_window_minutes,
            approved_order=approved_order,
        )

        if self._approval_submit is not None:
            try:
                await self._approval_submit(proposal, card, signal_id)
            except Exception as exc:
                _log.error(
                    "event_scanner_approval_submit_failed signal=%s: %s",
                    signal_id, exc,
                )
        status: _OutcomeStatus = (
            "skipped_execution" if proposal.venue in ("polymarket", "hedge")
            else "surfaced"
        )
        detail = (
            "polymarket/hedge execution deferred to Phase 7.5"
            if status == "skipped_execution" else None
        )
        # Persist the surfaced / skipped_execution outcome. The
        # ApprovalOrchestrator updates this row to outcome=executed /
        # approval_rejected / approval_timeout on the operator's
        # decision.
        await self._persist_signal_row(
            proposal=proposal,
            signal_id=signal_id,
            outcome=status,
            outcome_reason=detail,
        )
        return ScanProposalOutcome(
            proposal=proposal,
            status=status,
            detail=detail,
            approval_card=card,
            signal_id=signal_id,
        )

    async def _persist_signal_row(
        self,
        *,
        proposal: LLMProposal,
        signal_id: str,
        outcome: str,
        outcome_reason: str | None,
    ) -> None:
        """Write/upsert a Signal row capturing the proposal's lineage
        and outcome. No-op when the scanner wasn't constructed with a
        session_factory (test mode)."""
        if self._session_factory is None:
            return
        # Signal.side is String(8) so all four LLM sides fit (long, short,
        # yes, no). For hedge proposals (top-level side is None), use
        # 'long' as a placeholder — the payload preserves the real legs.
        side = proposal.side or "long"
        try:
            async with self._session_factory() as session:
                row = SignalRow(
                    id=signal_id,
                    created_at=self._now(),
                    source="event",
                    symbol=proposal.symbol_or_market,
                    venue=proposal.venue,
                    side=side,
                    confidence=proposal.confidence,
                    suggested_stop_pct=proposal.suggested_stop_pct or 0.0,
                    suggested_tp_pct=proposal.suggested_tp_pct or 0.0,
                    payload={
                        "thesis": proposal.thesis,
                        "catalyst": proposal.catalyst,
                        "item_ids": proposal.item_ids,
                        "time_horizon_hours": proposal.time_horizon_hours,
                        "risk_flags": list(proposal.risk_flags),
                        "polymarket_entry_price_max":
                            proposal.polymarket_entry_price_max,
                        "polymarket_target_price":
                            proposal.polymarket_target_price,
                        "hedge_legs": (
                            [leg.model_dump(mode="json")
                             for leg in (proposal.hedge_legs or [])]
                            if proposal.hedge_legs else None
                        ),
                    },
                    outcome=outcome,
                    outcome_reason=(outcome_reason or "")[:64] or None,
                )
                session.add(row)
                await session.commit()
        except Exception as exc:
            # DB write must never break the scan tick. Log loud and
            # continue — the proposal still surfaces (or doesn't) per
            # the outcome we already computed.
            _log.error(
                "event_scanner_persist_signal_failed signal=%s err=%s",
                signal_id, exc,
            )

    async def _maybe_fetch_current_price(
        self, proposal: LLMProposal,
    ) -> float | None:
        """Pull the venue mid for the card's context line. Best-effort:
        a provider error or None is silently swallowed (the card just
        omits the line)."""
        if self._current_price_provider is None:
            return None
        try:
            return await self._current_price_provider(proposal)
        except Exception as exc:
            _log.warning(
                "event_scanner_price_provider_failed symbol=%s err=%s",
                proposal.symbol_or_market, exc,
            )
            return None

    async def _perp_pre_check(
        self,
        proposal: LLMProposal,
        *,
        signal_id: str,
        account_equity_usd: float,
        entry_price_ref: float | None,
    ) -> tuple[ScanProposalOutcome | None, ApprovedOrder | None]:
        """Build a ProposedOrder + AccountState and evaluate.

        Returns a tuple `(terminal_outcome, approved_order)`:
          - terminal_outcome non-None: caller returns it as the final
            outcome (rejected_risk, no_perp_risk_state, or no live
            mid available).
          - terminal_outcome None, approved_order non-None: PASS.
            Caller proceeds to render with the approved order's
            sizing.
          - both None: pre-check disabled (no account_state_provider).
            Caller proceeds to render without an approved_order.
        """
        if self._account_state_provider is None:
            # Pre-check disabled — scanner still surfaces, card omits
            # the actual-sizing block (falls back to legacy phrasing).
            return None, None
        if entry_price_ref is None or entry_price_ref <= 0:
            _log.info(
                "event_scanner_no_mid_for_pre_check signal=%s symbol=%s",
                signal_id, proposal.symbol_or_market,
            )
            return (
                ScanProposalOutcome(
                    proposal=proposal,
                    status="no_perp_risk_state",
                    detail="current_price_provider returned no mid for symbol",
                    approval_card=None,
                    signal_id=signal_id,
                ),
                None,
            )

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
            _log.info(
                "event_scanner_no_account_state signal=%s symbol=%s",
                signal_id, proposed.symbol,
            )
            return (
                ScanProposalOutcome(
                    proposal=proposal,
                    status="no_perp_risk_state",
                    detail="account_state_provider returned None",
                    approval_card=None,
                    signal_id=signal_id,
                ),
                None,
            )
        verdict = evaluate_perp_order(proposed, state, self._risk_cfg)
        if isinstance(verdict, RejectedOrder):
            _log.info(
                "event_scanner_risk_rejected signal=%s reason=%s detail=%s",
                signal_id, verdict.reason, verdict.detail,
            )
            return (
                ScanProposalOutcome(
                    proposal=proposal,
                    status="rejected_risk",
                    detail=f"{verdict.reason}: {verdict.detail or ''}",
                    approval_card=None,
                    signal_id=signal_id,
                ),
                None,
            )
        assert isinstance(verdict, ApprovedOrder)
        return None, verdict


def _chunked(items: list[FeedItem], size: int) -> Iterable[list[FeedItem]]:
    """Yield successive `size`-length chunks of `items`."""
    for i in range(0, len(items), size):
        yield items[i : i + size]


__all__ = [
    "EventScanner",
    "ScanProposalOutcome",
    "ScanResult",
]

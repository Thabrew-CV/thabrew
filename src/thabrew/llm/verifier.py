"""Opus second-opinion verifier — Phase A layer 2.

For every synthesized proposal whose confidence meets the threshold
(default 0.75), call Opus 4.7 with a different framing — "you are a
senior risk manager; argue against this trade" — and reconcile.

Behavior matrix:

  | Opus stance          | Action                                     |
  |----------------------|--------------------------------------------|
  | Strongly agrees      | Pass-through, optionally bump confidence   |
  | Marginally agrees    | Pass-through with original confidence      |
  | Marginally disagrees | Tier-down: lower confidence by 0.10        |
  | Strongly disagrees   | Reject (return None)                       |

A "strong disagreement" is when Opus emits an OPPOSING-side proposal at
high confidence, or emits an empty list (no trade) when the synthesizer
wanted to trade. These are the cases where Opus's 5x cost premium over
Sonnet has a chance to earn its keep.

Below the threshold, this module is a no-op — proposals pass through
unchanged. The threshold exists because Opus is expensive and the
low-confidence tier doesn't risk enough capital to justify the call.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from thabrew.llm.client import LLMClient
from thabrew.llm.parser import parse_llm_response
from thabrew.llm.prompts.event_analysis import EVENT_ANALYSIS_TOOL
from thabrew.llm.schemas import FeedItem, LLMProposal

_log = logging.getLogger(__name__)


_VERIFIER_OVERLAY = """\
You are the SENIOR VERIFIER. A junior analyst has emitted the proposal
below after a bull/bear synthesis. Your job: independently re-evaluate
this proposal and emit YOUR OWN proposal list. You may agree, disagree,
or reject (empty list).

Calibration rules for your output:
  - If you agree with the side and thesis: emit a proposal with the
    SAME side and YOUR confidence estimate (it may be higher or lower
    than the junior's).
  - If you disagree on side (you think it's a short, they said long):
    emit your side at your confidence.
  - If you think there is no trade here: emit an empty proposal list.

You see fewer items than the bull/bear analysts — only the synthesized
proposal. Lean on the THESIS string and stated stops/TPs to make your
call.
""".strip()


@dataclass(frozen=True)
class VerificationResult:
    """Outcome of one verification pass.

    - `original`: the junior synthesizer's proposal (input).
    - `verified`: the proposal that survived verification (output to
      execution). `None` when Opus strongly disagreed.
    - `notes`: short human-readable diff (logged + dashboard surface).
    """

    original: LLMProposal
    verified: LLMProposal | None
    notes: str


class OpusVerifier:
    """Wraps an LLMClient configured to talk to Opus."""

    def __init__(
        self,
        *,
        client: LLMClient,
        threshold: float = 0.75,
        enabled: bool = True,
    ) -> None:
        if not 0.0 <= threshold <= 1.0:
            raise ValueError("threshold must be in [0, 1]")
        self._client = client
        self._threshold = threshold
        self._enabled = enabled

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def threshold(self) -> float:
        return self._threshold

    async def maybe_verify(
        self,
        proposal: LLMProposal,
        items: list[FeedItem] | None = None,
    ) -> VerificationResult:
        """Verify the proposal if eligible; pass through otherwise."""
        if not self._enabled or proposal.confidence < self._threshold:
            return VerificationResult(
                original=proposal,
                verified=proposal,
                notes="below_threshold" if self._enabled else "verifier_disabled",
            )

        user_block = self._build_user(proposal, items)
        try:
            result = await self._client.call(
                system_prompt=_VERIFIER_OVERLAY,
                user_content=user_block,
                tool=EVENT_ANALYSIS_TOOL,
                purpose="opus_verification",
            )
        except Exception as exc:
            _log.warning(
                "opus_verifier_call_failed signal_venue=%s symbol=%s err=%s "
                "passing through original",
                proposal.venue, proposal.symbol_or_market, exc,
            )
            return VerificationResult(
                original=proposal, verified=proposal,
                notes=f"verifier_call_failed:{exc}",
            )

        opus_proposals = parse_llm_response(
            result.args, request_hash=result.llm_call_id,
        )

        # Case 1: Opus rejects entirely (empty list).
        if not opus_proposals:
            _log.info(
                "opus_verifier_rejected_no_trade venue=%s symbol=%s "
                "junior_conf=%.3f",
                proposal.venue, proposal.symbol_or_market, proposal.confidence,
            )
            return VerificationResult(
                original=proposal, verified=None,
                notes="opus_rejected_no_trade",
            )

        # Pick the proposal that aligns with the same instrument.
        opus_match = next(
            (p for p in opus_proposals
             if p.venue == proposal.venue
             and p.symbol_or_market == proposal.symbol_or_market),
            None,
        )
        if opus_match is None:
            # Opus emitted proposals but for a different instrument.
            # Treat as no agreement on this trade.
            _log.info(
                "opus_verifier_no_match venue=%s symbol=%s",
                proposal.venue, proposal.symbol_or_market,
            )
            return VerificationResult(
                original=proposal, verified=None,
                notes="opus_emitted_different_trade",
            )

        # Case 2: side disagreement.
        if opus_match.side != proposal.side:
            if opus_match.confidence >= 0.70:
                _log.info(
                    "opus_verifier_strong_disagree venue=%s symbol=%s "
                    "junior_side=%s opus_side=%s opus_conf=%.3f",
                    proposal.venue, proposal.symbol_or_market,
                    proposal.side, opus_match.side, opus_match.confidence,
                )
                return VerificationResult(
                    original=proposal, verified=None,
                    notes=f"opus_opposite_side:{opus_match.side}@{opus_match.confidence:.2f}",
                )
            # Weak disagreement: tier down original.
            tiered = proposal.model_copy(
                update={"confidence": max(0.50, proposal.confidence - 0.10)},
            )
            return VerificationResult(
                original=proposal, verified=tiered,
                notes=f"opus_weak_disagree_tier_down:{tiered.confidence:.2f}",
            )

        # Case 3: same side. Average the two confidences (lean conservative).
        avg_conf = (proposal.confidence + opus_match.confidence) / 2.0
        verified = proposal.model_copy(update={"confidence": avg_conf})
        return VerificationResult(
            original=proposal, verified=verified,
            notes=(
                f"opus_agree:junior={proposal.confidence:.2f} "
                f"opus={opus_match.confidence:.2f} avg={avg_conf:.2f}"
            ),
        )

    def _build_user(
        self, proposal: LLMProposal, items: list[FeedItem] | None,
    ) -> str:
        items = items or []
        item_lines: list[str] = []
        for it in items[:8]:  # cap context — we just need the gist
            # FeedItem has no `title`; use a trimmed content snippet.
            snippet = " ".join((it.content or "").split())[:200]
            item_lines.append(f"- [{it.source}] {snippet}")
        items_block = (
            "\n".join(item_lines) if item_lines
            else "(no item context available)"
        )
        return (
            "ITEMS UNDER REVIEW:\n"
            f"{items_block}\n\n"
            "JUNIOR ANALYST PROPOSAL:\n"
            f"- venue: {proposal.venue}\n"
            f"- symbol/market: {proposal.symbol_or_market}\n"
            f"- side: {proposal.side}\n"
            f"- confidence: {proposal.confidence:.3f}\n"
            f"- stop %: {proposal.suggested_stop_pct}\n"
            f"- tp %: {proposal.suggested_tp_pct}\n"
            f"- thesis: {proposal.thesis}\n\n"
            "Per your system prompt, emit your independent proposal list."
        )


__all__ = ["OpusVerifier", "VerificationResult"]

"""Multi-angle event analysis — Phase A layer 1.

For each batch of items that survives the pre-filter, run THREE Sonnet
calls in parallel:

  1. BULL — "argue why this trade WILL work" (gives most-bullish setup)
  2. BEAR — "argue why this trade WON'T work" (gives most-bearish view)
  3. SYNTH — "given these two opposing views, what is the calibrated
            proposal?"  The synthesizer is the only call whose output we
            execute. When bull/bear disagree strongly (e.g. bull says
            confidence 0.85 long, bear says 0.80 short), the synthesizer
            is instructed to LOWER the final confidence — disagreement
            is information, not noise.

This is the single biggest quality jump in the Phase-A stack per
`docs/PRE-PAPER-AUDIT.md`. Cost: ~3x input tokens per event vs the
legacy single-call path, ~$1.35/day expected actual spend at typical
event flow. Still inside the $5/day cap with ~2.5x headroom.

The same `LLMProposals` schema is emitted; downstream code is unaware
multi-angle is running. Falls back to single-call behavior if
`enable_multi_angle=False` (legacy compatibility for tests).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence

from thabrew.llm.client import LLMClient, LLMResult
from thabrew.llm.parser import parse_llm_response
from thabrew.llm.prompts.event_analysis import (
    EVENT_ANALYSIS_TOOL,
    render_event_analysis_prompt,
)
from thabrew.llm.schemas import FeedItem, LLMProposal

_log = logging.getLogger(__name__)


# ────────────────────────────────────────────────────────────────────────────
# Bull / bear framing — same tool schema as the baseline, different system
# prompt overlay so the model is forced to make ONE side of the case.
# ────────────────────────────────────────────────────────────────────────────


_BULL_OVERLAY = """\
You are the BULLISH analyst. Your job: argue the strongest case FOR each
tradeable setup. Emit a proposal only when you'd genuinely take the trade.
You may emit confidence up to 0.95 when the bull case is strong, but
your confidence MUST reflect the bull case alone — do not pre-discount for
risk; the synthesizer step will handle that.
""".strip()


_BEAR_OVERLAY = """\
You are the BEARISH analyst. Your job: argue against each tradeable setup
the bullish analyst would propose. Emit a proposal in the OPPOSITE side
when the bear case is strong (e.g. if the news is bullish-looking but you
think the trade is actually a short, emit side='short' with bear-case
confidence). If the bear case crushes the bull thesis entirely (i.e. you
think there's NO trade), emit an empty proposal list.
""".strip()


_SYNTH_OVERLAY = """\
You are the SYNTHESIZER. You will receive:
  - the bull analyst's emitted proposals
  - the bear analyst's emitted proposals
Your job: emit the final calibrated proposal that goes to execution.

Calibration rules:
  - When bull and bear AGREE on side (both long, or both short), the
    final confidence is the AVERAGE of their two confidences. Strong
    agreement is the most positive signal in this pipeline.
  - When bull and bear DISAGREE on side (one long, one short), drop
    final confidence to MIN(bull_conf, bear_conf) - 0.10. Disagreement
    is information: the setup is not clean.
  - When bull says trade and bear says no trade (empty list), drop
    final confidence to bull_conf - 0.15.
  - When the resulting confidence falls below 0.60, emit empty list
    (the risk floor will reject anyway; saves a DB write).
The synthesizer's output is what gets executed. Be conservative.
""".strip()


# ────────────────────────────────────────────────────────────────────────────
# Multi-angle runner.
# ────────────────────────────────────────────────────────────────────────────


class MultiAngleAnalyzer:
    """Wraps an `LLMClient` and orchestrates the 3-pass workflow."""

    def __init__(
        self,
        *,
        client: LLMClient,
        enable: bool = True,
    ) -> None:
        self._client = client
        self._enable = enable

    @property
    def enabled(self) -> bool:
        return self._enable

    async def analyze(
        self,
        items: Sequence[FeedItem],
        *,
        account_equity_usd: float,
        open_positions: list[dict] | None = None,
        recent_trades_24h: list[dict] | None = None,
        available_polymarket_markets: list[dict] | None = None,
    ) -> list[LLMProposal]:
        """Run the 3-pass workflow and return the synthesizer's proposals.

        If `enable=False` (legacy compat / test default), falls through
        to a single Sonnet call. The output shape is identical so the
        scanner can call this without knowing which mode is active.
        """
        if not items:
            return []

        # Build the baseline system+user prompt once; bull/bear/synth
        # share the same item context, only the system overlay changes.
        base_system, user_content = render_event_analysis_prompt(
            items=items,
            account_equity_usd=account_equity_usd,
            open_positions=open_positions or [],
            recent_trades_24h=recent_trades_24h or [],
            available_polymarket_markets=available_polymarket_markets or [],
        )

        if not self._enable:
            # Single-call path (legacy, for tests + the LLM_ENABLE_MULTI_ANGLE=false case).
            result = await self._call(
                system=base_system, user=user_content, purpose="event_analysis",
            )
            return self._parse(result)

        # Multi-angle: bull + bear in parallel, then synthesizer.
        bull_task = self._call(
            system=f"{base_system}\n\n{_BULL_OVERLAY}",
            user=user_content, purpose="event_analysis_bull",
        )
        bear_task = self._call(
            system=f"{base_system}\n\n{_BEAR_OVERLAY}",
            user=user_content, purpose="event_analysis_bear",
        )
        bull_result, bear_result = await asyncio.gather(
            bull_task, bear_task, return_exceptions=True,
        )

        # Defensive: if either bull or bear raised, fall back to single-call.
        # We never let one half of the pipeline crash the whole pass.
        if isinstance(bull_result, BaseException):
            _log.warning("multi_angle_bull_failed err=%s falling-back", bull_result)
            result = await self._call(
                system=base_system, user=user_content, purpose="event_analysis",
            )
            return self._parse(result)
        if isinstance(bear_result, BaseException):
            _log.warning("multi_angle_bear_failed err=%s falling-back", bear_result)
            result = await self._call(
                system=base_system, user=user_content, purpose="event_analysis",
            )
            return self._parse(result)

        bull_props = self._parse(bull_result)
        bear_props = self._parse(bear_result)

        # Synthesizer sees both. Format the two outputs into the user prompt.
        synth_user = self._format_synth_input(
            user_content, bull_props, bear_props,
        )
        synth_result = await self._call(
            system=f"{base_system}\n\n{_SYNTH_OVERLAY}",
            user=synth_user, purpose="event_analysis_synth",
        )
        return self._parse(synth_result)

    # ── Internals ─────────────────────────────────────────────────────────

    async def _call(
        self, *, system: str, user: str, purpose: str,
    ) -> LLMResult:
        return await self._client.call(
            system_prompt=system,
            user_content=user,
            tool=EVENT_ANALYSIS_TOOL,
            purpose=purpose,
        )

    def _parse(self, result: LLMResult) -> list[LLMProposal]:
        return parse_llm_response(result.args, request_hash=result.llm_call_id)

    def _format_synth_input(
        self,
        original_user: str,
        bull: list[LLMProposal],
        bear: list[LLMProposal],
    ) -> str:
        bull_block = self._props_to_block("BULL", bull)
        bear_block = self._props_to_block("BEAR", bear)
        return (
            f"{original_user}\n\n"
            f"───── BULL ANALYST OUTPUT ─────\n{bull_block}\n\n"
            f"───── BEAR ANALYST OUTPUT ─────\n{bear_block}\n\n"
            f"Per the synthesis rules in your system prompt, emit the final "
            f"calibrated proposal list."
        )

    def _props_to_block(self, label: str, props: list[LLMProposal]) -> str:
        if not props:
            return f"({label} emitted NO proposals — no trade.)"
        lines = []
        for p in props:
            lines.append(
                f"- {p.venue} {p.symbol_or_market} {p.side} "
                f"conf={p.confidence:.2f} stop={p.suggested_stop_pct:.3f} "
                f"tp={p.suggested_tp_pct:.3f} :: {p.thesis[:120]}"
            )
        return "\n".join(lines)


__all__ = ["MultiAngleAnalyzer"]

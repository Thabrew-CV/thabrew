"""Haiku triage gate — cheap pre-screen before the expensive multi-angle pass.

Problem this solves (forensic finding, 2026-05-22): the event scanner ran
the full 3-Sonnet bull/bear/synth debate on every batch that survived the
crude keyword relevance filter. At ~$0.036/scan that burned the $5/day cap
by early afternoon, after which the bot went *blind* (budget OVER -> scans
skipped) for the rest of the day — so very few trades ever got generated.

The gate inserts ONE cheap Haiku call between the pre-filter and the
multi-angle analyzer:

  feeds -> dedup+age (pre_filter) -> [TRIAGE: Haiku] -> multi-angle (Sonnet)

Haiku reads the fresh-news batch and returns only the items that are a
genuine, specific, market-moving catalyst for a liquid, tradeable crypto
asset. Everything else is dropped for a fraction of a cent instead of a
full Sonnet debate. Two wins:

  1. **Stays awake longer.** Junk no longer consumes the Sonnet budget, so
     the bot keeps scanning deep into the day instead of going blind.
  2. **Smarter, wider intake.** Because Haiku judges *meaning* (not just a
     ticker substring), the upstream keyword relevance filter can be
     loosened (see main.py) so macro/indirect catalysts that never name a
     ticker still get a chance — Haiku, not a regex, decides relevance.

Safety:
  - The gate NEVER trades. It only narrows which items reach the analyzer.
    A Haiku false-positive just wastes one Sonnet debate; the bull/bear/
    synth step + the 0.60 confidence floor + the risk rails all still bind.
  - **Fail-closed.** On any error (LLM failure, malformed output) the gate
    returns an EMPTY list for that scan — we skip deep analysis this tick
    rather than risk a Sonnet storm on an unfiltered batch. One missed
    scan is cheap; a blown budget is not. The failure is logged loudly.
  - The triage call goes through the same budget-gated LLMClient, so the
    daily halt still applies and every call is metered + audited.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from thabrew.llm.schemas import FeedItem

_log = logging.getLogger(__name__)


# Per-item content snippet length in the triage prompt. Haiku needs only
# enough to judge "is this a real catalyst" — full bodies waste tokens.
_SNIPPET_CHARS = 280


TRIAGE_TOOL: dict[str, Any] = {
    "name": "select_tradeable",
    "description": (
        "From the numbered news items, return the indices of ONLY those "
        "that are a genuine, specific, market-moving catalyst for a liquid "
        "crypto asset that could be traded on a perp or prediction-market "
        "venue. Return an empty list if none qualify — do NOT keep items "
        "just to fill the response."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "keep_indices": {
                "type": "array",
                "items": {"type": "integer"},
                "description": (
                    "Indices (the [N] number) of items worth deep analysis. "
                    "Empty if nothing is genuinely tradeable."
                ),
            },
            "rationale": {
                "type": "string",
                "description": (
                    "One short line: why these were kept / why the rest "
                    "were dropped."
                ),
            },
        },
        "required": ["keep_indices"],
    },
}


_TRIAGE_SYSTEM = """\
You are the TRIAGE gate in front of an expensive trade-analysis pipeline.
You will receive a numbered list of fresh news items. Your ONLY job is to
decide which items deserve the expensive deep analysis that follows.

KEEP an item only if ALL of these hold:
  - It is a SPECIFIC, concrete event or development (not vague commentary,
    price-chatter, "X could go up", listicles, or recycled old news).
  - It is genuinely MARKET-MOVING — a real catalyst (regulatory action,
    exchange listing/delisting, hack/exploit, major partnership, protocol
    upgrade, ETF flow, macro print that clearly moves crypto, large
    on-chain/whale move, token unlock, etc.).
  - It plausibly concerns a LIQUID, tradeable crypto asset (a major coin,
    or a clearly identifiable token) — or a clearly framed yes/no event
    suitable for a prediction market.

DROP everything else: opinion pieces, generic market recaps, "top 5 coins"
content, sponsored posts, vague predictions, and news about illiquid or
unidentifiable assets.

Be selective. It is correct and expected to return an EMPTY list when a
batch contains nothing genuinely tradeable — most news is noise. Keeping
junk wastes money; missing a real catalyst is the only thing worse, so
when an item is a clear, specific catalyst, keep it.
""".strip()


def render_triage_prompt(items: Sequence[FeedItem]) -> str:
    """Build the compact user prompt: one numbered line per item."""
    lines: list[str] = []
    for i, item in enumerate(items):
        snippet = " ".join((item.content or "").split())[:_SNIPPET_CHARS]
        syms = ",".join(item.symbols) if item.symbols else "-"
        lines.append(
            f"[{i}] source={item.source} symbols={syms} type={item.type}\n"
            f"    {snippet}"
        )
    return (
        "Fresh news batch — select the indices worth deep analysis:\n\n"
        + "\n".join(lines)
    )


class TriageGate:
    """Cheap Haiku pre-screen. `select()` narrows a batch to the items
    worth the expensive multi-angle analysis."""

    def __init__(
        self,
        *,
        client: Any,           # LLMClient (duck-typed for testability)
        model: str,
        enable: bool = True,
        max_keep: int = 8,
    ) -> None:
        if max_keep <= 0:
            raise ValueError("max_keep must be > 0")
        self._client = client
        self._model = model
        self._enable = enable
        self._max_keep = max_keep

    @property
    def enabled(self) -> bool:
        return self._enable

    async def select(self, items: Sequence[FeedItem]) -> list[FeedItem]:
        """Return the subset of `items` worth deep analysis.

        - Disabled -> passthrough (returns all items unchanged).
        - Empty input -> empty output (no LLM call).
        - On any error -> empty list (fail-closed; skip this scan's deep
          analysis rather than risk an unfiltered Sonnet storm).
        """
        items = list(items)
        if not self._enable:
            return items
        if not items:
            return []

        try:
            result = await self._client.call(
                system_prompt=_TRIAGE_SYSTEM,
                user_content=render_triage_prompt(items),
                tool=TRIAGE_TOOL,
                purpose="triage",
                max_tokens=512,
                model_override=self._model,
            )
            raw = result.args.get("keep_indices", [])
        except Exception as exc:
            # Fail-closed: skip deep analysis this tick. Loud log so a
            # systematic triage outage is visible (it would show up as
            # zero trades + repeated errors).
            _log.error(
                "triage_failed_fail_closed n_items=%d err=%s",
                len(items), exc, exc_info=True,
            )
            return []

        keep = _coerce_indices(raw, n=len(items))
        kept = [items[i] for i in keep][: self._max_keep]
        _log.info(
            "triage_selected in=%d kept=%d model=%s",
            len(items), len(kept), self._model,
        )
        return kept


def _coerce_indices(raw: Any, *, n: int) -> list[int]:
    """Defensively turn the model's `keep_indices` into a sorted, unique,
    in-range index list. Anything unparseable is ignored."""
    out: set[int] = set()
    if isinstance(raw, list):
        for v in raw:
            try:
                idx = int(v)
            except (TypeError, ValueError):
                continue
            if 0 <= idx < n:
                out.add(idx)
    return sorted(out)


__all__ = ["TRIAGE_TOOL", "TriageGate", "render_triage_prompt"]

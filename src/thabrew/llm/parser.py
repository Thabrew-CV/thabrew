"""Parse LLM tool_use arguments into typed `LLMProposal` objects.

The LLM emits a `LLMProposals(proposals=[...])`-shaped dict via the
tool_use API. Per the venture-style risk policy (`docs/03-risk-rules.md`),
individual proposals must validate cleanly under our Pydantic schema —
confidence floor 0.60, venue-specific field combinations, etc.

Validation policy:

  * **Proposal-level isolation.** One bad proposal must NOT drop the
    whole batch. A 5-proposal response with one schema violation should
    produce 4 valid proposals + 1 structured log entry, not 0
    proposals.
  * **Loud drops.** Every dropped proposal logs: index in batch, the
    offending field path, the offending value, the symbol/market the
    proposal targeted, the parent `request_hash`, and a summary of
    total errors. Without this, we can't tell whether the LLM is
    consistently emitting bad fields and the prompt needs refinement.
  * **Envelope failures still drop the whole batch.** If `args` is not
    a dict, or `args["proposals"]` is not a list, we log + return [].
    These indicate the tool schema was violated at the structural
    level — not something prompt tuning can fix.
"""

from __future__ import annotations

import logging
from typing import Any

from pydantic import ValidationError

from thabrew.llm.schemas import LLMProposal

_log = logging.getLogger(__name__)

# Free-text field caps — mirror LLMProposal.Field(max_length=...). The
# LLM routinely writes a catalyst/thesis longer than these; rather than
# DROP an otherwise-valid trade idea on a length technicality, we clip
# the text to the cap before validation. (Observed in live logs:
# `llm_proposal_dropped field=catalyst` / `field=thesis` on real,
# tradeable HYPE/NVDA setups.)
_THESIS_MAX = 400
_CATALYST_MAX = 200


def _normalize_item(item: Any) -> Any:
    """Clip over-length free-text fields so verbose proposals survive.

    Only touches `thesis` and `catalyst` strings that exceed their cap;
    everything else passes through untouched for the schema to judge.
    """
    if not isinstance(item, dict):
        return item
    out = dict(item)
    for key, cap in (("thesis", _THESIS_MAX), ("catalyst", _CATALYST_MAX)):
        v = out.get(key)
        if isinstance(v, str) and len(v) > cap:
            out[key] = v[:cap].rstrip()
    return out


def parse_llm_response(
    args: Any,
    *,
    request_hash: str | None = None,
) -> list[LLMProposal]:
    """Validate + lift a raw tool_use input dict into typed proposals.

    Args:
        args: the `response.content[0].input` dict from the LLM client.
            Expected shape: `{"proposals": [<proposal dict>, ...]}`.
        request_hash: the parent `LLMCall.request_hash`, threaded through
            so dropped-proposal logs are correlatable with the originating
            call in the audit table.

    Returns:
        list of validated `LLMProposal`. Empty list when the LLM emitted
        no proposals OR when every proposal failed validation.
    """
    if not isinstance(args, dict):
        _log.error(
            "llm_parse_args_not_dict actual_type=%s request_hash=%s",
            type(args).__name__, request_hash,
        )
        return []

    raw_proposals = args.get("proposals")
    if not isinstance(raw_proposals, list):
        _log.error(
            "llm_parse_proposals_not_list actual_type=%s request_hash=%s",
            type(raw_proposals).__name__, request_hash,
        )
        return []

    out: list[LLMProposal] = []
    for index, item in enumerate(raw_proposals):
        try:
            out.append(LLMProposal.model_validate(_normalize_item(item)))
        except ValidationError as exc:
            _log_dropped_proposal(
                index=index, raw_item=item, exc=exc, request_hash=request_hash,
            )
        except Exception as exc:  # pragma: no cover - defensive
            # Catch-all so a malformed item (e.g. non-dict) doesn't take
            # down the batch. ValidationError covers the common case; this
            # is the belt-and-braces.
            _log.error(
                "llm_proposal_dropped_unexpected index=%d type=%s err=%s "
                "request_hash=%s",
                index, type(item).__name__, exc, request_hash,
            )
    return out


def _log_dropped_proposal(
    *,
    index: int,
    raw_item: Any,
    exc: ValidationError,
    request_hash: str | None,
) -> None:
    """Structured logging for a single dropped proposal.

    Pulls out the first ValidationError detail (field path + offending
    value + reason) for the log line headline, and includes the count
    of total errors so the operator knows whether to inspect deeper.
    """
    errors = exc.errors()
    first = errors[0] if errors else {}
    field_path = ".".join(str(p) for p in first.get("loc", ()))
    symbol = (
        raw_item.get("symbol_or_market")
        if isinstance(raw_item, dict)
        else None
    )
    _log.error(
        "llm_proposal_dropped index=%d symbol=%r field=%s value=%r "
        "error=%s total_errors=%d request_hash=%s",
        index,
        symbol,
        field_path or "(envelope)",
        first.get("input"),
        first.get("msg"),
        len(errors),
        request_hash,
    )


__all__ = ["parse_llm_response"]

"""Pre-LLM filter (Phase 7 step 4).

A pure function that takes the raw `FeedItem` stream coming out of the
feed clients and decides which items are worth presenting to the LLM.
The three filters, in order:

  1. **Dedup** — drop items whose `id` is in the caller-supplied
     `seen_ids` container. The container is duck-typed against
     `Container[str]` (anything with `__contains__`), so callers can
     pass a `set`, a `frozenset`, a `dict_keys` view, or even a custom
     wrapper around a DB query result. The filter never mutates the
     container; recording seen ids is the caller's responsibility.

  2. **Age** — drop items older than `config.max_age_minutes`. Items
     dated in the future (clock skew, malformed feed) are accepted —
     the scanner trusts the feed clients to surface what's worth
     seeing.

  3. **Relevance** — drop items that don't relate to a symbol in
     `config.universe_symbols`. Three pass paths:
       * `item.symbols` intersects the universe;
       * `item.content` contains a universe symbol (word-boundary,
         case-insensitive, with optional aliases like "Bitcoin" -> BTC);
       * the item's `type` is `polymarket_market` (these are candidate
         markets, not symbol-tagged news; they're always relevant when
         the asymmetric-bets sub-strategy is enabled).
     When `config.universe_symbols is None` (the default) the relevance
     filter is permissive: every item passes. This matches the spec
     constraint that the filter is "usable without configuration".

The function preserves input order. Capping to a max batch size is the
scanner's job (it splits oversize windows into multiple sequential LLM
calls per ambiguity #4 from the Phase 7 kickoff).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Container, Iterable
from datetime import datetime, timedelta

from pydantic import BaseModel, ConfigDict, Field

from thabrew.llm.schemas import FeedItem

_log = logging.getLogger(__name__)


# ────────────────────────────────────────────────────────────────────────────
# Config — sensible permissive defaults.
# ────────────────────────────────────────────────────────────────────────────


class RelevanceConfig(BaseModel):
    """Pre-LLM-filter configuration. All defaults are permissive — the
    filter is usable out of the box; tuning is opt-in via the optional
    fields below."""

    model_config = ConfigDict(frozen=True)

    # Hard age cap. The spec uses 60 minutes (`docs/02-strategies.md ->
    # Strategy 2 -> Pre-LLM filter`).
    max_age_minutes: float = Field(default=60.0, gt=0.0)

    # Trading universe. When None (default), the symbol-relevance check
    # is skipped and every item passes that gate. Pass an explicit set
    # to enforce relevance — usually the operator's current top-N
    # universe at scan time.
    universe_symbols: frozenset[str] | None = None

    # Aliases for content scanning: `{"BTC": ["Bitcoin"], "ETH": ["Ether",
    # "Ethereum"]}`. Helps catch news items whose source text uses the
    # common name rather than the ticker. Defaults to empty — ticker-only
    # matching. Aliases are matched case-insensitively with word
    # boundaries.
    symbol_aliases: dict[str, list[str]] = Field(default_factory=dict)

    # When True, items with type=polymarket_market always pass the
    # relevance check regardless of symbols/content (they're surfaced by
    # the Gamma feed as asymmetric-bet candidates and aren't symbol-
    # tagged in the usual way). Set False to disable the asymmetric-bets
    # path entirely.
    allow_polymarket_items: bool = True


# ────────────────────────────────────────────────────────────────────────────
# Public API.
# ────────────────────────────────────────────────────────────────────────────


def pre_filter_items(
    items: Iterable[FeedItem],
    *,
    seen_ids: Container[str],
    now: datetime,
    config: RelevanceConfig | None = None,
) -> list[FeedItem]:
    """Apply dedup + age + relevance filters in order.

    Args:
        items: incoming items from one or more feed clients. Iterable
            is consumed once; order is preserved on output.
        seen_ids: any container supporting `id in seen_ids`. The filter
            does NOT mutate it; callers record new ids after the LLM
            call succeeds.
        now: filter clock. The scanner injects its tick time so the
            filter is deterministic for tests.
        config: optional `RelevanceConfig`. None -> defaults (permissive).

    Returns:
        list of surviving FeedItems in input order.
    """
    cfg = config or RelevanceConfig()
    cutoff = now - timedelta(minutes=cfg.max_age_minutes)

    # Pre-compile the content regex once per call. Word-boundary,
    # case-insensitive. When universe_symbols is None we skip the
    # relevance check entirely and never build the regex.
    content_pattern = _build_content_pattern(cfg)
    universe = cfg.universe_symbols

    seen_count = 0
    stale_count = 0
    irrelevant_count = 0
    out: list[FeedItem] = []

    for item in items:
        if item.id in seen_ids:
            seen_count += 1
            continue
        if item.timestamp < cutoff:
            stale_count += 1
            continue
        if not _is_relevant(
            item,
            universe=universe,
            content_pattern=content_pattern,
            allow_polymarket_items=cfg.allow_polymarket_items,
        ):
            irrelevant_count += 1
            continue
        out.append(item)

    if seen_count or stale_count or irrelevant_count:
        _log.debug(
            "pre_filter_dropped seen=%d stale=%d irrelevant=%d kept=%d",
            seen_count, stale_count, irrelevant_count, len(out),
        )
    return out


# ────────────────────────────────────────────────────────────────────────────
# Internals.
# ────────────────────────────────────────────────────────────────────────────


def _build_content_pattern(cfg: RelevanceConfig) -> re.Pattern[str] | None:
    """Build a single regex matching any universe symbol or alias in
    content text. Returns None when the relevance check is disabled
    (universe_symbols is None)."""
    if cfg.universe_symbols is None:
        return None
    tokens: list[str] = []
    for sym in cfg.universe_symbols:
        if not sym:
            continue
        tokens.append(re.escape(sym))
        for alias in cfg.symbol_aliases.get(sym, ()):
            if alias:
                tokens.append(re.escape(alias))
    if not tokens:
        return None
    # Sort by length descending so multi-word aliases match before
    # their shorter substrings (`Ethereum` before `ETH`).
    tokens.sort(key=len, reverse=True)
    pattern = r"\b(?:" + "|".join(tokens) + r")\b"
    return re.compile(pattern, re.IGNORECASE)


def _is_relevant(
    item: FeedItem,
    *,
    universe: frozenset[str] | None,
    content_pattern: re.Pattern[str] | None,
    allow_polymarket_items: bool,
) -> bool:
    """Decide whether `item` should survive the relevance filter.

    Pass paths (any one suffices):
      - Polymarket-market items, when explicitly allowed.
      - No universe configured (permissive default).
      - item.symbols intersects the universe.
      - item.content matches the universe regex.
    """
    if item.type == "polymarket_market" and allow_polymarket_items:
        return True
    if universe is None:
        return True
    if any(sym in universe for sym in item.symbols):
        return True
    return bool(
        content_pattern is not None and content_pattern.search(item.content)
    )


__all__ = ["RelevanceConfig", "pre_filter_items"]

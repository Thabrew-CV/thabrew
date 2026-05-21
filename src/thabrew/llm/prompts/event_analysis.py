"""Event-analysis prompt template (Phase 7 step 2).

Builds `(system_prompt, user_content)` for the every-5-min LLM scan
call. The prompt encodes:

  - The venture-style risk philosophy from `docs/03-risk-rules.md` so
    the LLM understands sizing comes from its confidence emission.
  - The venue-selection heuristics from
    `docs/02-strategies.md -> Strategy 2 -> LLM prompt structure`.
  - A strict schema reference: the LLM must call the `propose_trades`
    tool whose JSON schema is derived from `LLMProposals` Pydantic.

The function is pure — same inputs always render to the same strings.
Golden-file tests pin both surfaces so prompt drift surfaces in PR
diff, not in production behaviour.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from thabrew.llm.schemas import FeedItem, LLMProposals

# ────────────────────────────────────────────────────────────────────────────
# Tool definition — JSON schema for the structured tool_use output.
# Single source of truth is the Pydantic model; we lift it at module
# load and freeze it so consumers always see the same dict.
# ────────────────────────────────────────────────────────────────────────────


def _build_tool_schema() -> dict[str, Any]:
    """Derive the tool input_schema from `LLMProposals`."""
    schema = LLMProposals.model_json_schema()
    return {
        "name": "propose_trades",
        "description": (
            "Emit a structured list of tradeable proposals based on the "
            "supplied items. Return an empty `proposals` list if no setup "
            "meets the confidence floor — do NOT invent proposals to fill "
            "the response."
        ),
        "input_schema": schema,
    }


EVENT_ANALYSIS_TOOL: dict[str, Any] = _build_tool_schema()


# ────────────────────────────────────────────────────────────────────────────
# System prompt — stable per-call instruction set.
# ────────────────────────────────────────────────────────────────────────────


_SYSTEM_PROMPT = """\
You are a multi-venue trading analyst inside the Thabrew system. Your job
is to evaluate a batch of recent market-relevant items and, for each
clearly tradeable setup, emit a structured proposal via the
`propose_trades` tool. You never execute trades; you propose. The
operator approves on Telegram before any order is placed.

# Risk philosophy

Thabrew runs a venture-style high-variance book. Position sizing is
confidence-graded:

  - confidence >= 0.90  ->  30% of equity at risk
  - 0.80 <= confidence < 0.90  ->  25%
  - 0.70 <= confidence < 0.80  ->  20%
  - 0.60 <= confidence < 0.70  ->  8%
  - confidence < 0.60  ->  rejected outright; do NOT propose

The confidence value you emit is the PRIMARY sizing input — it directly
sets the bet size, so it must reflect REAL conviction, not a default.
Use the FULL range honestly:

  - Do NOT cluster every call near the 0.60 floor. That wastes the
    strongest setups by under-sizing them.
  - Do NOT inflate either. A bigger number means a bigger bet with real
    money; only earn it with genuine edge.
  - Calibrate to base rates: 0.85 should mean ~85% of similar setups
    resolve favourably, not "I feel pretty good about this."

Spread your confidence to match conviction: a marginal, thin-evidence
setup belongs at 0.60-0.65 (or skip it); a solid, well-precedented one
earns 0.72-0.85. Reserve 0.90+ for the rare setup with overwhelming
base-rate precedent (e.g., ETF-approval news, FOMC decisions with clear
hawkish/dovish language, major exchange listings of known projects).

# Venue selection heuristics

  - Discrete binary outcome with a clean resolution date (Fed meeting,
    ETF decision, election, sports outcome) -> Polymarket if a market
    exists with sufficient 24h volume (>= $50k).
  - Expected directional crypto price reaction (post-CPI BTC move,
    momentum from breaking news, liquidation cascade) -> Hyperliquid
    perps.
  - Asymmetric Polymarket bet: market trades at 5%-20%, you estimate
    true probability at 30%+. Asymmetric Polymarket bets are the
    highest-EV slot in the book, but only when your probability
    estimate is genuinely well-founded. Information-driven edge — you
    read a specific news item the market hasn't priced in, or you
    have access to a base-rate reference the market is ignoring —
    supports higher confidence (0.80+). A general "this market seems
    mispriced" read without a specific information catalyst caps at
    confidence 0.65-0.75. Volume of opinion is not a substitute for
    specific information.

    Anti-anchoring rule for Polymarket: do NOT treat the current market
    price as evidence of true probability. The whole point of an
    asymmetric bet is finding markets where the price is wrong. Anchor
    your probability estimate in the underlying facts — catalyst
    credibility, time to resolution, base rates from comparable past
    events — then compare to the market price. If your probability
    estimate differs from the market price by less than 15 percentage
    points, skip the bet; that gap is not wide enough to overcome fees,
    slippage, and the noise in your own probability estimate.

  - You want both upside and downside protection -> emit a hedge
    proposal with TWO hedge_legs (one perp, one polymarket).
  - No suitable Polymarket market AND no clean directional read ->
    skip the item.

# Strict rules

  - Do NOT invent items or facts. Reason only from the supplied items.
  - Do NOT emit proposals with confidence < 0.60. Below the floor =
    skip.
  - The `thesis` field must describe what observable outcome would
    confirm or deny the setup within the time horizon. Vague phrasing
    like "bullish sentiment" or "market is positioning for X" is not
    acceptable. Be specific:
        OK:  "BTC trades above $82,000 by Friday close."
        OK:  "Polymarket 'Fed cuts June' YES resolves to $1.00."
        NOT: "Institutional flows are accelerating."
        NOT: "Sentiment turning positive on ETFs."
    Specificity at proposal time also makes post-trade evaluation
    possible: the operator audits later whether your theses actually
    resolved as stated.
  - For perp proposals: suggested_stop_pct must be between 0.003
    (0.3%) and 0.10 (10%). suggested_tp_pct between (stop * 1.2) and
    0.30. Tighter stops produce larger positions under the sizing
    math — do not cheat the system by emitting unrealistically tight
    stops.
  - For polymarket proposals: polymarket_target_price must be >
    polymarket_entry_price_max. Entry between $0.05 and $0.95.
  - For hedge proposals: emit two or more hedge_legs, each leg
    self-contained with its own venue + side + execution fields. Do
    not set top-level side / stop / TP / polymarket fields on a hedge
    proposal — only the legs.
  - Cap your output at 3 proposals per call. The pre-filter has
    already discarded noise; pick the top-3 if more than 3 setups
    look real.
  - Include `item_ids` for every proposal so the operator can audit
    the lineage.
  - Use `risk_flags` to surface caveats: thin order books, unusual
    funding regimes, dependency on assumed event timing, small
    historical-base-rate sample, etc.
  - When in doubt, skip. A missed opportunity costs nothing; a
    low-conviction proposal costs the operator's attention and may
    lead to a 5-15% equity loss if approved. Default to silence over
    noise.
"""


# ────────────────────────────────────────────────────────────────────────────
# User content — per-call dynamic context.
# ────────────────────────────────────────────────────────────────────────────


def render_event_analysis_prompt(
    *,
    items: Sequence[FeedItem],
    account_equity_usd: float,
    open_positions: Sequence[dict[str, Any]] | None = None,
    recent_trades_24h: Sequence[dict[str, Any]] | None = None,
    available_polymarket_markets: Sequence[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """Return `(system_prompt, user_content)` for one LLM scan call.

    Pure function — same inputs always render to the same strings.

    Args:
        items: FeedItems surviving the pre-LLM filter (max 20, batch
            size enforced upstream).
        account_equity_usd: current combined-portfolio equity.
        open_positions: serialised view of currently-open positions
            across all venues. List of dicts with at least keys
            `venue`, `symbol`, `side`, `quantity`, `entry_price`,
            `unrealized_pnl`. Empty list when no positions.
        recent_trades_24h: closed trades in the last 24h for context.
            Same dict shape as `open_positions` plus `realized_pnl`,
            `exit_reason`. Empty list when none.
        available_polymarket_markets: Gamma-feed surfacing of
            low-priced markets the LLM can choose from for asymmetric
            bets. Empty list disables the asymmetric-bets path for
            this call.
    """
    open_positions = list(open_positions or [])
    recent_trades_24h = list(recent_trades_24h or [])
    available_polymarket_markets = list(available_polymarket_markets or [])

    parts: list[str] = []

    # ── Context block ───────────────────────────────────────────────────
    parts.append("# Context")
    parts.append(f"Account equity (combined, USD): {account_equity_usd:,.2f}")
    parts.append("")
    parts.append("## Open positions")
    if open_positions:
        for p in open_positions:
            parts.append(_format_position(p))
    else:
        parts.append("(none)")
    parts.append("")
    parts.append("## Closed trades (last 24h)")
    if recent_trades_24h:
        for t in recent_trades_24h:
            parts.append(_format_recent_trade(t))
    else:
        parts.append("(none)")
    parts.append("")

    # ── Available Polymarket markets ────────────────────────────────────
    parts.append("## Available Polymarket markets (asymmetric-bet candidates)")
    if available_polymarket_markets:
        for m in available_polymarket_markets:
            parts.append(_format_polymarket_market(m))
    else:
        parts.append("(none surfaced this scan)")
    parts.append("")

    # ── Items to evaluate ───────────────────────────────────────────────
    parts.append("# Items to evaluate")
    if not items:
        parts.append("(none — emit an empty proposals list)")
    else:
        for item in items:
            parts.append(_format_item(item))
    parts.append("")

    # ── Closing instruction ─────────────────────────────────────────────
    parts.append("# Task")
    parts.append(
        "Evaluate the items above. For each tradeable setup at confidence >= 0.60, "
        "emit one proposal via `propose_trades`. Skip silently when no setup "
        "meets the bar — do not pad the response. Max 3 proposals."
    )

    user_content = "\n".join(parts)
    return _SYSTEM_PROMPT, user_content


# ────────────────────────────────────────────────────────────────────────────
# Item / position / market formatters.
# These are intentionally simple — operator-readable, diffable, and stable
# so golden-file tests don't churn on cosmetic changes.
# ────────────────────────────────────────────────────────────────────────────


def _format_item(item: FeedItem) -> str:
    ts = item.timestamp.isoformat()
    syms = ",".join(item.symbols) if item.symbols else "(none)"
    extra = ""
    if item.polymarket_meta:
        extra = f"\n  polymarket_meta: {_format_polymarket_meta(item.polymarket_meta)}"
    url_line = f"\n  url: {item.url}" if item.url else ""
    return (
        f"- id={item.id}\n"
        f"  type={item.type} source={item.source} timestamp={ts}\n"
        f"  symbols={syms}\n"
        f"  content: {item.content}"
        f"{url_line}"
        f"{extra}"
    )


def _format_polymarket_meta(meta: dict[str, Any]) -> str:
    keys = ("slug", "yes_price", "no_price", "volume_24h_usd", "resolves_at")
    parts = []
    for k in keys:
        if k in meta:
            parts.append(f"{k}={meta[k]}")
    return " ".join(parts) if parts else str(meta)


def _format_position(p: dict[str, Any]) -> str:
    return (
        f"- {p.get('venue', '?')}:{p.get('symbol', '?')} "
        f"side={p.get('side', '?')} "
        f"qty={p.get('quantity', 0):.6f} "
        f"entry={p.get('entry_price', 0):.4f} "
        f"unrealized_pnl={p.get('unrealized_pnl', 0):.4f}"
    )


def _format_recent_trade(t: dict[str, Any]) -> str:
    return (
        f"- {t.get('venue', '?')}:{t.get('symbol', '?')} "
        f"side={t.get('side', '?')} "
        f"realized_pnl={t.get('realized_pnl', 0):.4f} "
        f"exit_reason={t.get('exit_reason', '?')}"
    )


def _format_polymarket_market(m: dict[str, Any]) -> str:
    return (
        f"- slug={m.get('slug', '?')} "
        f"yes={m.get('yes_price', '?')} no={m.get('no_price', '?')} "
        f"vol_24h={m.get('volume_24h_usd', '?')} "
        f"resolves_at={m.get('resolves_at', '?')} "
        f"title={m.get('title', '?')!r}"
    )


__all__ = ["EVENT_ANALYSIS_TOOL", "render_event_analysis_prompt"]

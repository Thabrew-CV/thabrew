"""Render an `LLMProposal` into the Telegram approval-card message body.

Pure function: proposal in, string out. The string is what the
`ApprovalManager.submit(message=...)` parameter expects.

Step-6 refinements layered on top of the step-5 base:

  1. `current_market_price` — when provided, surfaces the venue's mid
     price at proposal time so the operator can evaluate thesis
     distance ("BTC at $80,213 right now").
  2. `generated_at` + `approval_window_minutes` — when generated_at is
     provided, render a "Generated HH:MM UTC . expires HH:MM" line so a
     stale proposal feels visually different from a fresh one.
  3. `approved_order` — when the scanner's risk pre-check produced an
     ApprovedOrder, the card renders the actual notional + leverage
     from the sizing math, with a clamped-vs-uncamped phrasing
     ("$150 risk -> would size to $5,000 notional, but margin cap
     reduces to $3,000 at 15.0x leverage").

All four are optional; when omitted the card falls back to the legacy
step-5 phrasing so older callers (and the existing test goldens for
non-perp paths) keep rendering without churn.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from thabrew.llm.schemas import LLMProposal
from thabrew.storage.schemas import ApprovedOrder

# Default Telegram-approval timeout matches `ApprovalManager` default
# (15 min). Override per-call if a different timeout is configured.
_DEFAULT_APPROVAL_WINDOW_MIN = 15


def render_approval_card(
    proposal: LLMProposal,
    *,
    account_equity_usd: float,
    current_market_price: float | None = None,
    generated_at: datetime | None = None,
    approval_window_minutes: int = _DEFAULT_APPROVAL_WINDOW_MIN,
    approved_order: ApprovedOrder | None = None,
) -> str:
    """Render the human-readable message body sent to Telegram.

    Args:
        proposal: validated LLM proposal.
        account_equity_usd: current combined-portfolio equity. Drives
            the tier-budget display.
        current_market_price: optional venue mid at proposal time. For
            perps this is the underlying perp mid; for polymarket it
            is the YES (or NO, depending on side) market price.
            Surfacing it lets the operator gauge the thesis distance
            against the live market without leaving Telegram.
        generated_at: optional UTC timestamp. When provided the card
            shows "Generated ... . expires ..." so freshness is
            visible.
        approval_window_minutes: minutes the proposal stays
            actionable. Used only to render the expiry hint; the real
            timeout lives in `ApprovalManager`.
        approved_order: optional output of the scanner's risk
            pre-check. When provided, the card renders the actual
            sizing (notional, leverage, clamped vs uncamped) rather
            than the legacy "clamped by leverage + margin caps"
            heuristic.
    """
    if proposal.venue in ("hyperliquid", "bybit"):
        return _render_perp(
            proposal, account_equity_usd,
            current_market_price=current_market_price,
            generated_at=generated_at,
            approval_window_minutes=approval_window_minutes,
            approved_order=approved_order,
        )
    if proposal.venue == "polymarket":
        return _render_polymarket(
            proposal, account_equity_usd,
            current_market_price=current_market_price,
            generated_at=generated_at,
            approval_window_minutes=approval_window_minutes,
        )
    if proposal.venue == "hedge":
        return _render_hedge(
            proposal, account_equity_usd,
            generated_at=generated_at,
            approval_window_minutes=approval_window_minutes,
        )
    # Unreachable: schema Literal bounds this.
    raise ValueError(f"unknown venue {proposal.venue!r}")  # pragma: no cover


# ────────────────────────────────────────────────────────────────────────────
# Per-venue renderers
# ────────────────────────────────────────────────────────────────────────────


def _render_perp(
    p: LLMProposal,
    equity_usd: float,
    *,
    current_market_price: float | None,
    generated_at: datetime | None,
    approval_window_minutes: int,
    approved_order: ApprovedOrder | None,
) -> str:
    tier_pct = _tier_pct(p.confidence)
    risk_dollars = equity_usd * tier_pct
    venue_label = p.venue.capitalize()
    direction = (p.side or "?").upper()
    lines = [
        f"🎯 Event Setup — {p.symbol_or_market} {direction} ({venue_label})",
        f"Confidence: {p.confidence:.2f} → {int(tier_pct * 100)}% tier",
    ]
    _maybe_append_freshness(lines, generated_at, approval_window_minutes)
    _maybe_append_current_price(
        lines, p.symbol_or_market, current_market_price, side=p.side,
    )
    lines.extend([
        f"Catalyst: {p.catalyst}",
        f"Thesis: {p.thesis}",
        f"Suggested: stop {_pct(p.suggested_stop_pct)}, "
        f"TP {_pct(p.suggested_tp_pct)}",
        f"Horizon: ~{p.time_horizon_hours}h",
    ])
    lines.append(
        _render_perp_sizing(
            risk_dollars=risk_dollars,
            tier_pct=tier_pct,
            equity_usd=equity_usd,
            stop_pct=p.suggested_stop_pct or 0.0,
            approved_order=approved_order,
        )
    )
    _append_risk_flags(lines, p)
    _append_item_lineage(lines, p)
    lines.append("")
    lines.append("[ Approve ] [ Reject ] [ Snooze 30m ]")
    return "\n".join(lines)


def _render_polymarket(
    p: LLMProposal,
    equity_usd: float,
    *,
    current_market_price: float | None,
    generated_at: datetime | None,
    approval_window_minutes: int,
) -> str:
    tier_pct = _tier_pct(p.confidence)
    risk_dollars = equity_usd * tier_pct
    entry = p.polymarket_entry_price_max or 0.0
    target = p.polymarket_target_price or 0.0
    capped_position = min(risk_dollars, 100.0)  # per-position cap default
    estimated_shares = int(capped_position / entry) if entry > 0 else 0
    upside = target - entry
    direction = (p.side or "?").upper()
    lines = [
        f"🎯 Asymmetric Bet — {p.symbol_or_market} {direction} (Polymarket)",
        f"Confidence: {p.confidence:.2f} → {int(tier_pct * 100)}% tier "
        f"(clamped to ${capped_position:.0f} per-position cap)",
    ]
    _maybe_append_freshness(lines, generated_at, approval_window_minutes)
    # For polymarket, current_market_price represents the share-price
    # mid for the proposed side. Compute edge vs the operator's
    # implied probability target (target price ≈ true-prob estimate).
    if current_market_price is not None:
        edge_pp = (target - current_market_price) * 100
        lines.append(
            f"Current market: ${current_market_price:.2f}/share "
            f"(target ${target:.2f} -> ~{edge_pp:+.0f}pp edge)"
        )
    lines.extend([
        f"Catalyst: {p.catalyst}",
        f"Thesis: {p.thesis}",
        f"Max entry: ${entry:.2f}/share",
        f"Target exit: ${target:.2f}/share "
        f"(~${upside:.2f}/share upside) or hold to resolution",
        f"Position: ${capped_position:.0f} ≈ {estimated_shares} shares "
        f"at ${entry:.2f}",
        f"Horizon: ~{p.time_horizon_hours}h",
        f"Worst case: -${capped_position:.0f} if {direction} loses",
    ])
    _append_risk_flags(lines, p)
    _append_item_lineage(lines, p)
    lines.append("")
    lines.append(
        "⚠ Polymarket execution lands in Phase 7.5 — approval will be "
        "logged but the dispatcher rejects polymarket venue until then."
    )
    lines.append("")
    lines.append("[ Approve ] [ Reject ] [ Snooze 30m ]")
    return "\n".join(lines)


def _render_hedge(
    p: LLMProposal,
    equity_usd: float,
    *,
    generated_at: datetime | None,
    approval_window_minutes: int,
) -> str:
    tier_pct = _tier_pct(p.confidence)
    risk_dollars = equity_usd * tier_pct
    lines = [
        f"🎯 Hedge Setup — {p.symbol_or_market}",
        f"Confidence: {p.confidence:.2f} → {int(tier_pct * 100)}% tier "
        f"(${risk_dollars:,.2f} total risk budget across legs)",
    ]
    _maybe_append_freshness(lines, generated_at, approval_window_minutes)
    lines.extend([
        f"Catalyst: {p.catalyst}",
        f"Thesis: {p.thesis}",
        f"Horizon: ~{p.time_horizon_hours}h",
        "",
        "Legs:",
    ])
    legs = p.hedge_legs or []
    for i, leg in enumerate(legs, start=1):
        if leg.venue in ("hyperliquid", "bybit"):
            lines.append(
                f"  {i}. {leg.symbol_or_market} {leg.side.upper()} "
                f"on {leg.venue.capitalize()}; "
                f"stop {_pct(leg.suggested_stop_pct)}, "
                f"TP {_pct(leg.suggested_tp_pct)}"
            )
        else:  # polymarket
            lines.append(
                f"  {i}. {leg.symbol_or_market} {leg.side.upper()} on "
                f"Polymarket; max ${leg.polymarket_entry_price_max:.2f}/share, "
                f"target ${leg.polymarket_target_price:.2f}"
            )
    _append_risk_flags(lines, p)
    _append_item_lineage(lines, p)
    lines.append("")
    lines.append(
        "⚠ Hedge execution requires both legs — Polymarket leg blocked "
        "until Phase 7.5 lands. Approval logged for visibility."
    )
    lines.append("")
    lines.append("[ Approve ] [ Reject ] [ Snooze 30m ]")
    return "\n".join(lines)


# ────────────────────────────────────────────────────────────────────────────
# Helpers
# ────────────────────────────────────────────────────────────────────────────


def _tier_pct(confidence: float) -> float:
    # Mirrors thabrew.risk.manager.CONFIDENCE_TIERS without importing
    # to avoid the render layer pulling in the risk manager. Update both
    # together if the tier table changes.
    if confidence >= 0.90:
        return 0.25
    if confidence >= 0.80:
        return 0.15
    if confidence >= 0.70:
        return 0.10
    return 0.05  # 0.60 - 0.70 (anything below 0.60 won't reach this renderer)


def _pct(x: float | None) -> str:
    if x is None:
        return "n/a"
    return f"{x * 100:.2f}%"


def _maybe_append_freshness(
    lines: list[str],
    generated_at: datetime | None,
    approval_window_minutes: int,
) -> None:
    """Render "Generated 14:32 UTC . expires 14:47" when a timestamp is
    supplied. Operator sees freshness against the 15-min window."""
    if generated_at is None:
        return
    if generated_at.tzinfo is None:
        # Coerce naive to UTC defensively; the scanner always passes
        # tz-aware but we don't want a None.utcoffset() crash.
        generated_at = generated_at.replace(tzinfo=UTC)
    gen = generated_at.astimezone(UTC)
    expiry = gen + timedelta(minutes=approval_window_minutes)
    lines.append(
        f"Generated {gen.strftime('%Y-%m-%d %H:%M')} UTC "
        f"· expires {expiry.strftime('%H:%M')} ({approval_window_minutes}m window)"
    )


def _maybe_append_current_price(
    lines: list[str],
    symbol: str,
    current_market_price: float | None,
    *,
    side: str | None,
) -> None:
    """For perp proposals, surface the current mid + suggest the
    operator measure thesis distance against it.

    Note: we don't attempt to parse a price target out of the
    free-form `thesis` text — the falsifiability rule (system prompt)
    requires the thesis to be specific, so the operator can read the
    target directly and compare to the current_market_price line. We
    still report the current price prominently."""
    if current_market_price is None:
        return
    direction = (side or "").lower()
    arrow = "↑" if direction == "long" else "↓" if direction == "short" else ""
    lines.append(
        f"Current {symbol} mid: ${current_market_price:,.2f} "
        f"{arrow} (compare to thesis target)".rstrip()
    )


def _render_perp_sizing(
    *,
    risk_dollars: float,
    tier_pct: float,
    equity_usd: float,
    stop_pct: float,
    approved_order: ApprovedOrder | None,
) -> str:
    """Render the sizing line.

    When `approved_order` is supplied (scanner's risk pre-check passed),
    we render the actual notional + leverage and detect clamp by
    comparing to the natural (uncapped) notional:

        natural_notional = risk_dollars / stop_pct

    Clamped: "$150 risk -> would size to $5,000 notional, but margin
              cap reduces to $3,000 at 15.0x leverage"
    Uncamped: "$150 risk -> $5,000 notional at 5.0x leverage
               (comfortably under caps)"

    When no approved_order is supplied, fall back to the legacy step-5
    phrasing.
    """
    if approved_order is None:
        return (
            f"Risk budget: ${risk_dollars:,.2f} "
            f"({tier_pct * 100:.0f}% of ${equity_usd:,.2f}). "
            f"Final sizing clamped by leverage + margin caps."
        )
    actual_notional = approved_order.notional_usd
    actual_lev = approved_order.leverage
    natural_notional = risk_dollars / stop_pct if stop_pct > 0 else actual_notional
    # Consider it clamped when the actual notional is materially below
    # the natural notional. 0.5% slack absorbs floating-point noise.
    clamped = actual_notional < natural_notional * 0.995
    if clamped:
        return (
            f"Sizing: ${risk_dollars:,.2f} risk → would size to "
            f"${natural_notional:,.2f} notional, but caps reduce to "
            f"${actual_notional:,.2f} at {actual_lev:.1f}x leverage."
        )
    return (
        f"Sizing: ${risk_dollars:,.2f} risk → ${actual_notional:,.2f} "
        f"notional at {actual_lev:.1f}x leverage (comfortably under caps)."
    )


def _append_risk_flags(lines: list[str], p: LLMProposal) -> None:
    if not p.risk_flags:
        return
    lines.append("")
    lines.append("Risk flags:")
    for flag in p.risk_flags:
        lines.append(f"  - {flag}")


def _append_item_lineage(lines: list[str], p: LLMProposal) -> None:
    if not p.item_ids:
        return
    lines.append(f"Lineage (feed item ids): {', '.join(p.item_ids)}")


__all__ = ["render_approval_card"]

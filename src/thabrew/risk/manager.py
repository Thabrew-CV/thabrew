"""Risk manager — pure synchronous function gating every order.

Spec: docs/03-risk-rules.md.

This module is the single most consequential piece of code in the repo:
every order placed by Thabrew passes through `evaluate_perp_order()`
before it can reach the execution layer. There is no override path.

The function is intentionally:
  - **Synchronous.** No IO. Caller gathers state from the DB / venue
    asynchronously and hands the assembled `AccountState` in.
  - **Pure.** Only side effect is structured logging.
  - **Fail-closed.** If a check is ambiguous or any input is missing,
    we reject. Better to skip a trade than fund a bad one.

Polymarket-specific checks (rules 11-14 in CLAUDE.md / Part B in
docs/03-risk-rules.md) are stubbed at Phase 3 and will be filled in at
Phase 7.5; the public API will gain `evaluate_polymarket_order()` then.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import UTC
from typing import Final

from thabrew.storage.schemas import (
    AccountState,
    ApprovedOrder,
    ApprovedPolymarketOrder,
    OpenPositionView,
    PolymarketAccountState,
    ProposedOrder,
    ProposedPolymarketOrder,
    RejectedOrder,
    RejectedPolymarketOrder,
)

_log = logging.getLogger(__name__)


# ────────────────────────────────────────────────────────────────────────────
# Reason codes (docs/03-risk-rules.md). Defined as a frozen mapping so callers
# can match against constants rather than free strings.
# ────────────────────────────────────────────────────────────────────────────

REASON_CODES: Final = {
    # Global state
    "BOT_HALTED": "BOT_HALTED",
    "DRAWDOWN_LIMIT_REACHED": "DRAWDOWN_LIMIT_REACHED",
    "DAILY_LOSS_LIMIT_REACHED": "DAILY_LOSS_LIMIT_REACHED",
    # Proposal sanity
    "LOW_CONFIDENCE": "LOW_CONFIDENCE",
    # Portfolio
    "MAX_POSITIONS_REACHED": "MAX_POSITIONS_REACHED",
    "NO_AVERAGING": "NO_AVERAGING",
    "DIRECTIONAL_EXPOSURE_LIMIT": "DIRECTIONAL_EXPOSURE_LIMIT",
    "SYMBOL_COOLDOWN": "SYMBOL_COOLDOWN",
    # Position-level
    "STOP_OUT_OF_RANGE": "STOP_OUT_OF_RANGE",
    "INSUFFICIENT_RR": "INSUFFICIENT_RR",
    "INSUFFICIENT_LIQUIDITY": "INSUFFICIENT_LIQUIDITY",
    # Sizing
    "BELOW_MIN_NOTIONAL": "BELOW_MIN_NOTIONAL",
    "ZERO_SIZE": "ZERO_SIZE",
    # Polymarket (docs/03-risk-rules.md Part B). Global-state + LOW_CONFIDENCE
    # are shared with perps above; these are the venue-specific codes.
    "POLYMARKET_MAX_POSITIONS": "POLYMARKET_MAX_POSITIONS",
    "POLYMARKET_EXPOSURE_LIMIT": "POLYMARKET_EXPOSURE_LIMIT",
    "POLYMARKET_DUPLICATE": "POLYMARKET_DUPLICATE",
    "POLYMARKET_SELF_HEDGE": "POLYMARKET_SELF_HEDGE",
    "POLYMARKET_THIN_MARKET": "POLYMARKET_THIN_MARKET",
    "POLYMARKET_RESOLUTION_OUT_OF_RANGE": "POLYMARKET_RESOLUTION_OUT_OF_RANGE",
    "POLYMARKET_INSUFFICIENT_LIQUIDITY": "POLYMARKET_INSUFFICIENT_LIQUIDITY",
    "POLYMARKET_PRICE_OUT_OF_RANGE": "POLYMARKET_PRICE_OUT_OF_RANGE",
    "POLYMARKET_POSITION_TOO_LARGE": "POLYMARKET_POSITION_TOO_LARGE",
    "POLYMARKET_BELOW_MIN_SHARES": "POLYMARKET_BELOW_MIN_SHARES",
    # Edge gate — alpha decision applied by the event executor (not the
    # ruin-rail risk manager): the fair-value target must clear the entry
    # price by a minimum margin, else the bet has no/insufficient edge.
    # See docs/POLYMARKET-STRATEGY.md §0 + §2C.
    "POLYMARKET_INSUFFICIENT_EDGE": "POLYMARKET_INSUFFICIENT_EDGE",
}


# ────────────────────────────────────────────────────────────────────────────
# Confidence tier table — single source of truth.
#
# Maps confidence ∈ [0, 1] → equity_pct_at_risk for the sizing math.
# See docs/03-risk-rules.md → "Confidence-graded sizing".
# Tiers are half-open `[lo, hi)`; we treat 1.0 inclusively in
# `tier_for_confidence` so a perfect-score signal still gets a tier.
# ────────────────────────────────────────────────────────────────────────────

CONFIDENCE_TIERS: Final[tuple[tuple[float, float, float], ...]] = (
    (0.60, 0.70, 0.08),
    (0.70, 0.80, 0.20),
    (0.80, 0.90, 0.25),
    (0.90, 1.0 + 1e-9, 0.30),  # 0.90 → 30% tier, inclusive of 1.0
)

# Default minimum confidence for entry. RiskConfig can lower this only
# down to the hard floor in RISK_HARD_CAPS["min_confidence_floor"].
_DEFAULT_MIN_CONFIDENCE = 0.60


def tier_for_confidence(confidence: float) -> float | None:
    """Return equity-at-risk fraction for a confidence value, or None when
    the value falls below the entry floor.

    Outside [0, 1] (caller's bug — Pydantic enforces the bound) we
    fail-closed by returning None.
    """
    if confidence < 0.0 or confidence > 1.0:
        return None
    if confidence < _DEFAULT_MIN_CONFIDENCE:
        return None
    for lo, hi, pct in CONFIDENCE_TIERS:
        if lo <= confidence < hi:
            return pct
    return None  # pragma: no cover — table covers [0.60, 1.0+ε)


# ────────────────────────────────────────────────────────────────────────────
# Polymarket convexity-aware sizing (docs/POLYMARKET-STRATEGY.md §2C).
#
# Confidence says *how sure*; the entry price says the *payoff shape*. On a
# no-stop venue we deliberately size UP on cheap convex entries (a full-stake
# loss is small in absolute terms, the upside is 10-50x) and DOWN on expensive
# non-convex entries (paying $0.70 to make ~12% with full-loss risk is bad
# asymmetry even at high confidence). Both confidence and price drive size.
#
# The multiplier is a pure, bounded, monotonic function of entry price:
#   price → 0           : boost_max   (cheapest = most convex)
#   price = cheap_thr    : 1.0
#   cheap..expensive     : 1.0        (neutral mid-band)
#   price = expensive_thr: 1.0
#   price → 1.0          : damp_min   (most expensive = least convex)
# Caps (per-position $ + total-exposure %) still bind on top in the risk
# manager, so boosting can never breach ruin control. ¼-Kelly on
# (our_prob vs price) is the documented v2 — only after calibration proves
# our probabilities are honest (never before).
# ────────────────────────────────────────────────────────────────────────────


def convexity_multiplier(entry_price: float, cfg: RiskConfig | None = None) -> float:
    """Size scalar for a Polymarket event bet given its entry price.

    Returns a bounded multiplier in [damp_min, boost_max]. Pure function;
    fail-safe: a non-finite or out-of-(0,1) price returns 1.0 (neutral) so
    a bad input never amplifies a stake.
    """
    cfg = cfg or RiskConfig()
    if not cfg.polymarket_convexity_sizing_enabled:
        return 1.0
    if not (0.0 < entry_price < 1.0):
        return 1.0
    cheap = cfg.polymarket_cheap_entry_threshold
    expensive = cfg.polymarket_expensive_entry_threshold
    boost = cfg.polymarket_convexity_boost_max
    damp = cfg.polymarket_convexity_damp_min
    if entry_price <= cheap:
        # Linear: boost at price→0, down to 1.0 at the cheap threshold.
        frac = entry_price / cheap if cheap > 0 else 1.0
        return boost - (boost - 1.0) * frac
    if entry_price >= expensive:
        # Linear: 1.0 at the expensive threshold, down to damp at price→1.0.
        span = 1.0 - expensive
        frac = (entry_price - expensive) / span if span > 0 else 1.0
        return 1.0 - (1.0 - damp) * min(frac, 1.0)
    return 1.0  # neutral mid-band


def polymarket_event_size_usd(
    confidence: float,
    entry_price: float,
    active_capital_usd: float,
    cfg: RiskConfig | None = None,
) -> float:
    """USD to stake on an LLM event-router Polymarket bet (the §2C v1 rule).

    `confidence-tier % x active capital x convexity multiplier`, then capped
    at the per-position limit (which binds first on a small book). Returns
    0.0 for a sub-floor confidence (the caller should skip). The risk
    manager's exposure cap binds again on top.
    """
    cfg = cfg or RiskConfig()
    tier = tier_for_confidence(confidence)
    if tier is None:
        return 0.0
    raw = tier * active_capital_usd * convexity_multiplier(entry_price, cfg)
    return round(min(raw, cfg.polymarket_max_per_position_usd), 6)


# ────────────────────────────────────────────────────────────────────────────
# Hard caps — code-only constants. Loosening past these requires a code
# change AND a Telegram confirmation at bot startup (docs/03-risk-rules.md
# → "Tightening vs loosening"). The bot refuses to start if a runtime
# RiskConfig field would exceed these.
#
# Updated 2026-05 for the venture-style risk philosophy. The old
# `max_pct_per_trade` cap is removed entirely (replaced by the
# confidence-tier table above). The new `max_single_position_margin_pct`
# is the binding constraint under isolated margin: worst-case
# single-position loss = margin posted ≤ cap * equity.
# ────────────────────────────────────────────────────────────────────────────

RISK_HARD_CAPS: Final = {
    "min_confidence_floor": 0.50,         # operator may not lower below this
    "max_single_position_margin_pct": 0.50,
    "max_concurrent_perp_positions": 7,
    "max_leverage": 25.0,
    # 1000% directional. A single max-sized venture position (40% margin
    # x 20x leverage = 800% notional) must fit under the cap; the hard
    # cap leaves 200pp of headroom for the default.
    "max_directional_exposure": 10.0,
    "daily_loss_limit": -0.30,            # -30% of starting-day equity
    "drawdown_halt": -0.70,               # -70% from high-water mark
    # Polymarket hard caps (docs/03-risk-rules.md Part B).
    "polymarket_max_per_position_usd": 200.0,
    "polymarket_max_total_exposure_pct": 0.50,
    "polymarket_max_positions": 10,
}


# ────────────────────────────────────────────────────────────────────────────
# Runtime risk configuration. Defaults match docs/03-risk-rules.md.
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class RiskConfig:
    """Per-bot risk limits. Operator can tighten via settings at any time;
    loosening past the hard caps is gated at bot startup.

    The 2026-05 venture pivot removed per-trade fractional sizing in
    favour of confidence-graded tiers (`tier_for_confidence` above).
    `min_confidence_for_entry` is the floor below which proposals are
    rejected outright; the tier table sizes everything above the floor.
    """

    # Entry floor.
    min_confidence_for_entry: float = _DEFAULT_MIN_CONFIDENCE

    # Single-position margin cap (binding constraint under isolated margin).
    max_single_position_margin_pct: float = 0.40    # 40% of equity

    # Portfolio limits.
    max_concurrent_perp_positions: int = 5
    max_leverage: float = 20.0
    # 800% same-direction notional cap. Sized so a single max-margin
    # position (40% margin x 20x leverage = 800% notional) just fits.
    # Tighten via config if a multi-position scenario is correlated.
    max_directional_exposure: float = 8.0

    # Daily loss + drawdown.
    daily_loss_limit: float = -0.25                 # -25% from day's starting equity
    drawdown_halt: float = -0.60                    # -60% from HWM

    # Per-strategy cooldown after a close on the same symbol.
    cooldown_hours_by_strategy: dict[str, float] = field(
        default_factory=lambda: {"trend": 6.0, "event": 0.0, "polymarket_arb": 0.0, "memecoin": 0.0}
    )

    # Stop sanity.
    min_stop_pct: float = 0.003               # 0.3%
    max_stop_pct: float = 0.10                # 10%
    min_rr_ratio: float = 1.2

    # Liquidity. The ABSOLUTE 24h floor is a coarse "is this market alive at
    # all" gate; the PRECISE, size-aware guard is
    # `max_size_pct_of_last_hour_volume` below (our order must be a tiny slice
    # of recent flow). Lowered $10M -> $2M (operator 2026-05-22): on Hyperliquid
    # even active mid-alts (e.g. BNB ~$7M/24h) sit under $10M, and at our small
    # position sizes the size-relative cap — not a big absolute floor — is what
    # actually protects entry/exit. This unlocks high-conviction mid-alt setups
    # the $10M floor was needlessly excluding.
    min_perp_24h_volume_usd: float = 2_000_000.0
    max_size_pct_of_last_hour_volume: float = 0.005  # 0.5% of last-hour volume

    # ── Polymarket (docs/03-risk-rules.md Part B) ───────────────────────
    # Per-position ceiling (absolute backstop). The real wallet guard is the
    # exposure cap below: since #90 drives active_capital off the live pUSD
    # balance, no single bet can exceed 40% of the wallet regardless of this
    # ceiling, so on a ~$32 wallet this $100 never binds (audit H1 resolved
    # by the exposure basis, not by lowering this). Hard cap ($200) unchanged.
    polymarket_max_per_position_usd: float = 100.0
    polymarket_max_total_exposure_pct: float = 0.40   # of active capital
    polymarket_max_positions: int = 7
    polymarket_min_market_volume_usd: float = 50_000.0
    polymarket_min_time_to_resolution_hours: float = 1.0
    polymarket_max_time_to_resolution_days: float = 180.0
    polymarket_min_entry_price: float = 0.05
    polymarket_max_entry_price: float = 0.95
    polymarket_min_shares: int = 5                     # protocol minimum
    # Pre-trade liquidity: our size must be ≤ this fraction of last-hour
    # volume (when last-hour volume context is available).
    polymarket_max_size_pct_of_last_hour_volume: float = 0.05  # 5%

    # ── Polymarket edge gate + convexity-aware sizing (POLYMARKET-STRATEGY
    #    §0 + §2C). The edge gate is applied by the EVENT executor (an alpha
    #    decision), not this ruin-rail manager; the sizing helpers above
    #    (convexity_multiplier / polymarket_event_size_usd) read these. ──────
    # Minimum (target - entry) edge for an event bet to be worth taking.
    polymarket_min_edge: float = 0.08
    # Convexity-aware sizing toggle + shape parameters.
    polymarket_convexity_sizing_enabled: bool = True
    polymarket_cheap_entry_threshold: float = 0.20      # ≤ → boost zone
    polymarket_expensive_entry_threshold: float = 0.50  # ≥ → damp zone
    polymarket_convexity_boost_max: float = 1.5         # multiplier at price→0
    polymarket_convexity_damp_min: float = 0.4          # multiplier at price→1

    def __post_init__(self) -> None:
        """Refuse to instantiate a config that loosens past a hard cap.

        Per docs/03-risk-rules.md, loosening past hard caps is a code change
        plus a Telegram confirmation at startup. The startup confirmation is
        a Phase 4 concern; here we just refuse construction.
        """
        violations: list[str] = []
        if self.min_confidence_for_entry < RISK_HARD_CAPS["min_confidence_floor"]:
            violations.append(
                f"min_confidence_for_entry < hard floor {RISK_HARD_CAPS['min_confidence_floor']}"
            )
        if self.max_single_position_margin_pct > RISK_HARD_CAPS["max_single_position_margin_pct"]:
            violations.append(
                f"max_single_position_margin_pct > cap "
                f"{RISK_HARD_CAPS['max_single_position_margin_pct']}"
            )
        if self.max_concurrent_perp_positions > RISK_HARD_CAPS["max_concurrent_perp_positions"]:
            violations.append(
                f"max_concurrent_perp_positions > cap {RISK_HARD_CAPS['max_concurrent_perp_positions']}"
            )
        if self.max_leverage > RISK_HARD_CAPS["max_leverage"]:
            violations.append(f"max_leverage > cap {RISK_HARD_CAPS['max_leverage']}")
        if self.max_directional_exposure > RISK_HARD_CAPS["max_directional_exposure"]:
            violations.append(
                f"max_directional_exposure > cap {RISK_HARD_CAPS['max_directional_exposure']}"
            )
        if self.daily_loss_limit < RISK_HARD_CAPS["daily_loss_limit"]:
            violations.append(
                f"daily_loss_limit looser than cap {RISK_HARD_CAPS['daily_loss_limit']}"
            )
        if self.drawdown_halt < RISK_HARD_CAPS["drawdown_halt"]:
            violations.append(
                f"drawdown_halt looser than cap {RISK_HARD_CAPS['drawdown_halt']}"
            )
        if (
            self.polymarket_max_per_position_usd
            > RISK_HARD_CAPS["polymarket_max_per_position_usd"]
        ):
            violations.append(
                f"polymarket_max_per_position_usd > cap "
                f"{RISK_HARD_CAPS['polymarket_max_per_position_usd']}"
            )
        if (
            self.polymarket_max_total_exposure_pct
            > RISK_HARD_CAPS["polymarket_max_total_exposure_pct"]
        ):
            violations.append(
                f"polymarket_max_total_exposure_pct > cap "
                f"{RISK_HARD_CAPS['polymarket_max_total_exposure_pct']}"
            )
        if self.polymarket_max_positions > RISK_HARD_CAPS["polymarket_max_positions"]:
            violations.append(
                f"polymarket_max_positions > cap "
                f"{RISK_HARD_CAPS['polymarket_max_positions']}"
            )
        if violations:
            raise ValueError(
                "RiskConfig loosens past code-locked hard caps: " + ", ".join(violations)
            )


# ────────────────────────────────────────────────────────────────────────────
# Public entry point
# ────────────────────────────────────────────────────────────────────────────


def evaluate_perp_order(
    proposed: ProposedOrder,
    account: AccountState,
    config: RiskConfig | None = None,
) -> ApprovedOrder | RejectedOrder:
    """Evaluate a proposed perp order against the full risk-rule chain.

    Returns an `ApprovedOrder` with sizing computed, or a `RejectedOrder`
    with the reason code from `REASON_CODES`. Order of checks follows
    docs/03-risk-rules.md Part A → "Pre-trade checks — crypto perps".
    """
    cfg = config or RiskConfig()

    # 1. Global state checks.
    if account.bot_status != "running":
        return _reject(proposed, "BOT_HALTED",
                       f"bot status is {account.bot_status}")

    drawdown = (account.equity - account.high_water_mark) / account.high_water_mark
    if drawdown <= cfg.drawdown_halt:
        return _reject(proposed, "DRAWDOWN_LIMIT_REACHED",
                       f"drawdown {drawdown:.4f} ≤ halt {cfg.drawdown_halt}")

    daily_pnl_pct = (account.equity - account.daily_starting_equity) / account.daily_starting_equity
    if daily_pnl_pct <= cfg.daily_loss_limit:
        return _reject(proposed, "DAILY_LOSS_LIMIT_REACHED",
                       f"daily pnl {daily_pnl_pct:.4f} ≤ limit {cfg.daily_loss_limit}")

    # 2. Proposal-sanity checks. Done BEFORE sizing so a degenerate
    #    `suggested_stop_pct` can't make sizing balloon and mask the real
    #    error code. These properties of the proposal don't depend on
    #    account state, so they fail early and cleanly.
    #
    #    Confidence is the first sanity check — a sub-floor confidence
    #    means the LLM (or strategy) thinks this is a bad idea, and we
    #    don't need to spend cycles on portfolio/sizing checks.
    if proposed.confidence < cfg.min_confidence_for_entry:
        return _reject(
            proposed, "LOW_CONFIDENCE",
            f"confidence={proposed.confidence:.3f} < floor "
            f"{cfg.min_confidence_for_entry}",
        )
    if not (cfg.min_stop_pct <= proposed.suggested_stop_pct <= cfg.max_stop_pct):
        return _reject(
            proposed, "STOP_OUT_OF_RANGE",
            f"stop_pct={proposed.suggested_stop_pct} outside "
            f"[{cfg.min_stop_pct}, {cfg.max_stop_pct}]",
        )
    rr = proposed.suggested_tp_pct / proposed.suggested_stop_pct
    if rr < cfg.min_rr_ratio:
        return _reject(
            proposed, "INSUFFICIENT_RR",
            f"rr={rr:.3f} < {cfg.min_rr_ratio}",
        )

    # 3. Portfolio-level checks (state-dependent but sizing-independent).
    if len(account.open_positions) >= cfg.max_concurrent_perp_positions:
        return _reject(
            proposed, "MAX_POSITIONS_REACHED",
            f"open={len(account.open_positions)} cap={cfg.max_concurrent_perp_positions}",
        )

    # No-averaging: same symbol same direction already open.
    for pos in account.open_positions:
        if pos.symbol == proposed.symbol and pos.side == proposed.side:
            return _reject(
                proposed, "NO_AVERAGING",
                f"existing {pos.side} on {pos.symbol}",
            )

    # Symbol cooldown (sizing-independent — check before computing sizing).
    cool_until = account.cooldown_until_by_symbol.get(proposed.symbol)
    if cool_until is not None:
        from datetime import datetime
        now = datetime.now(UTC)
        if now < cool_until:
            return _reject(
                proposed, "SYMBOL_COOLDOWN",
                f"cooldown until {cool_until.isoformat()}",
            )

    # 4. Sizing — must happen before directional-exposure and liquidity
    #    checks, both of which depend on the projected notional.
    sizing = _compute_sizing(
        proposed=proposed,
        account=account,
        cfg=cfg,
    )
    if sizing.reason is not None:
        return _reject(proposed, sizing.reason, sizing.detail)

    # 5. Sizing-dependent portfolio + liquidity checks.
    same_dir_notional = sum(
        p.notional for p in account.open_positions if p.side == proposed.side
    )
    projected_same_dir = same_dir_notional + sizing.notional_usd
    if projected_same_dir > cfg.max_directional_exposure * account.equity:
        return _reject(
            proposed, "DIRECTIONAL_EXPOSURE_LIMIT",
            f"projected={projected_same_dir:.2f} cap={cfg.max_directional_exposure * account.equity:.2f}",
        )

    # Liquidity (sizing-dependent).
    if account.market_24h_volume_usd < cfg.min_perp_24h_volume_usd:
        return _reject(
            proposed, "INSUFFICIENT_LIQUIDITY",
            f"24h_vol_usd={account.market_24h_volume_usd:.0f} < "
            f"{cfg.min_perp_24h_volume_usd:.0f}",
        )
    max_our_size_usd = (
        account.market_last_hour_volume_usd * cfg.max_size_pct_of_last_hour_volume
    )
    if sizing.notional_usd > max_our_size_usd:
        return _reject(
            proposed, "INSUFFICIENT_LIQUIDITY",
            f"our_notional={sizing.notional_usd:.2f} > "
            f"{cfg.max_size_pct_of_last_hour_volume:.4f} x last-hour vol "
            f"({max_our_size_usd:.2f})",
        )

    # Final sanity.
    if sizing.notional_usd < account.exchange_min_notional_usd:
        return _reject(
            proposed, "BELOW_MIN_NOTIONAL",
            f"notional={sizing.notional_usd:.2f} < min={account.exchange_min_notional_usd:.2f}",
        )

    # All checks passed. Build the approved order.
    approved = ApprovedOrder(
        proposed=proposed,
        quantity=sizing.quantity,
        leverage=sizing.leverage,
        stop_price=sizing.stop_price,
        tp_price=sizing.tp_price,
        notional_usd=sizing.notional_usd,
        risk_dollars=sizing.risk_dollars,
    )
    _log.info(
        "risk_approved venue=%s symbol=%s side=%s qty=%.6f lev=%.2f "
        "stop=%.4f tp=%.4f risk_usd=%.4f",
        proposed.venue, proposed.symbol, proposed.side,
        approved.quantity, approved.leverage, approved.stop_price,
        approved.tp_price, approved.risk_dollars,
    )
    return approved


# ────────────────────────────────────────────────────────────────────────────
# Polymarket entry point (docs/03-risk-rules.md Part B). Prediction-market
# venue: binary YES/NO shares, no leverage, no exchange stop, capped loss =
# entry cost. Checks run in the documented order so the first failing rule
# is the one surfaced.
# ────────────────────────────────────────────────────────────────────────────


def evaluate_polymarket_order(
    proposed: ProposedPolymarketOrder,
    account: PolymarketAccountState,
    config: RiskConfig | None = None,
) -> ApprovedPolymarketOrder | RejectedPolymarketOrder:
    """Evaluate a proposed Polymarket order against the Part-B rule chain.

    Returns an `ApprovedPolymarketOrder` with the whole-share count
    computed (`floor(position_size_usd / max_entry_price)`), or a
    `RejectedPolymarketOrder` carrying a `REASON_CODES` value. Order of
    checks follows docs/03-risk-rules.md → "Pre-trade checks — Polymarket".
    Fail-closed: any ambiguous/missing input rejects.
    """
    cfg = config or RiskConfig()

    # 1. Global state (shared with perps; combined-portfolio HWM/daily).
    if account.bot_status != "running":
        return _reject_pm(proposed, "BOT_HALTED",
                          f"bot status is {account.bot_status}")
    drawdown = (account.equity - account.high_water_mark) / account.high_water_mark
    if drawdown <= cfg.drawdown_halt:
        return _reject_pm(proposed, "DRAWDOWN_LIMIT_REACHED",
                          f"drawdown {drawdown:.4f} ≤ halt {cfg.drawdown_halt}")
    daily_pnl_pct = (
        (account.equity - account.daily_starting_equity) / account.daily_starting_equity
    )
    if daily_pnl_pct <= cfg.daily_loss_limit:
        return _reject_pm(proposed, "DAILY_LOSS_LIMIT_REACHED",
                          f"daily pnl {daily_pnl_pct:.4f} ≤ limit {cfg.daily_loss_limit}")

    # 2. Confidence floor.
    if proposed.confidence < cfg.min_confidence_for_entry:
        return _reject_pm(
            proposed, "LOW_CONFIDENCE",
            f"confidence={proposed.confidence:.3f} < floor "
            f"{cfg.min_confidence_for_entry}",
        )

    # 3. Portfolio checks.
    if len(account.open_polymarket_positions) >= cfg.polymarket_max_positions:
        return _reject_pm(
            proposed, "POLYMARKET_MAX_POSITIONS",
            f"open={len(account.open_polymarket_positions)} "
            f"cap={cfg.polymarket_max_positions}",
        )
    current_exposure = sum(
        p.usdc_in for p in account.open_polymarket_positions
    )
    projected_exposure = current_exposure + proposed.position_size_usd
    exposure_cap = cfg.polymarket_max_total_exposure_pct * account.active_capital_usd
    if projected_exposure > exposure_cap:
        return _reject_pm(
            proposed, "POLYMARKET_EXPOSURE_LIMIT",
            f"projected={projected_exposure:.2f} cap={exposure_cap:.2f}",
        )
    for pos in account.open_polymarket_positions:
        if pos.market_slug == proposed.market_slug:
            if pos.outcome == proposed.outcome:
                return _reject_pm(
                    proposed, "POLYMARKET_DUPLICATE",
                    f"existing {pos.outcome} on {pos.market_slug}",
                )
            # Opposite outcome on the same market — a self-hedge. Allowed
            # only when this proposal is an explicit hedge leg.
            if not proposed.is_hedge_leg:
                return _reject_pm(
                    proposed, "POLYMARKET_SELF_HEDGE",
                    f"existing {pos.outcome} on {pos.market_slug}, "
                    f"proposed {proposed.outcome} not flagged as hedge",
                )

    # 4. Market-level checks.
    if account.market_24h_volume_usd < cfg.polymarket_min_market_volume_usd:
        return _reject_pm(
            proposed, "POLYMARKET_THIN_MARKET",
            f"24h_vol_usd={account.market_24h_volume_usd:.0f} < "
            f"{cfg.polymarket_min_market_volume_usd:.0f}",
        )
    min_secs = cfg.polymarket_min_time_to_resolution_hours * 3600.0
    max_secs = cfg.polymarket_max_time_to_resolution_days * 86400.0
    if not (min_secs <= account.seconds_to_resolution <= max_secs):
        return _reject_pm(
            proposed, "POLYMARKET_RESOLUTION_OUT_OF_RANGE",
            f"seconds_to_resolution={account.seconds_to_resolution:.0f} outside "
            f"[{min_secs:.0f}, {max_secs:.0f}]",
        )
    # Order-book depth at/below our max entry price must cover the position.
    if account.book_depth_usd_at_max_price < proposed.position_size_usd:
        return _reject_pm(
            proposed, "POLYMARKET_INSUFFICIENT_LIQUIDITY",
            f"book_depth_usd={account.book_depth_usd_at_max_price:.2f} < "
            f"position_size_usd={proposed.position_size_usd:.2f}",
        )
    # Our size must be a small fraction of last-hour volume (when known).
    if account.market_last_hour_volume_usd > 0.0:
        max_our_size = (
            account.market_last_hour_volume_usd
            * cfg.polymarket_max_size_pct_of_last_hour_volume
        )
        if proposed.position_size_usd > max_our_size:
            return _reject_pm(
                proposed, "POLYMARKET_INSUFFICIENT_LIQUIDITY",
                f"position_size_usd={proposed.position_size_usd:.2f} > "
                f"{cfg.polymarket_max_size_pct_of_last_hour_volume:.4f} x "
                f"last-hour vol ({max_our_size:.2f})",
            )

    # 5. Position-level checks.
    if not (
        cfg.polymarket_min_entry_price
        <= proposed.max_entry_price
        <= cfg.polymarket_max_entry_price
    ):
        return _reject_pm(
            proposed, "POLYMARKET_PRICE_OUT_OF_RANGE",
            f"max_entry_price={proposed.max_entry_price} outside "
            f"[{cfg.polymarket_min_entry_price}, {cfg.polymarket_max_entry_price}]",
        )
    if proposed.position_size_usd > cfg.polymarket_max_per_position_usd:
        return _reject_pm(
            proposed, "POLYMARKET_POSITION_TOO_LARGE",
            f"position_size_usd={proposed.position_size_usd:.2f} > "
            f"cap {cfg.polymarket_max_per_position_usd:.2f}",
        )
    shares = math.floor(proposed.position_size_usd / proposed.max_entry_price)
    if shares < cfg.polymarket_min_shares:
        return _reject_pm(
            proposed, "POLYMARKET_BELOW_MIN_SHARES",
            f"shares={shares} < min {cfg.polymarket_min_shares}",
        )

    usdc_cost = shares * proposed.max_entry_price
    approved = ApprovedPolymarketOrder(
        proposed=proposed,
        shares=shares,
        max_entry_price=proposed.max_entry_price,
        target_exit_price=proposed.target_exit_price,
        usdc_cost_estimate=usdc_cost,
    )
    _log.info(
        "polymarket_risk_approved market=%s outcome=%s shares=%d "
        "max_px=%.4f target_px=%.4f usdc=%.2f conf=%.3f",
        proposed.market_slug, proposed.outcome, shares,
        proposed.max_entry_price, proposed.target_exit_price,
        usdc_cost, proposed.confidence,
    )
    return approved


def _reject_pm(
    proposed: ProposedPolymarketOrder, reason_key: str, detail: str | None = None
) -> RejectedPolymarketOrder:
    reason = REASON_CODES[reason_key]
    _log.info(
        "polymarket_risk_rejected market=%s outcome=%s reason=%s detail=%s",
        proposed.market_slug, proposed.outcome, reason, detail or "",
    )
    return RejectedPolymarketOrder(proposed=proposed, reason=reason, detail=detail)


# ────────────────────────────────────────────────────────────────────────────
# Sizing — internal helper. Returns a result object so the caller can use the
# notional in directional-exposure and liquidity checks before approval.
# ────────────────────────────────────────────────────────────────────────────


@dataclass
class _SizingResult:
    quantity: float = 0.0
    leverage: float = 0.0
    stop_price: float = 0.0
    tp_price: float = 0.0
    notional_usd: float = 0.0
    risk_dollars: float = 0.0
    reason: str | None = None  # set on size-related rejection
    detail: str | None = None


def _compute_sizing(
    *,
    proposed: ProposedOrder,
    account: AccountState,
    cfg: RiskConfig,
) -> _SizingResult:
    """Apply docs/03-risk-rules.md "Confidence-graded sizing":

      1. Map confidence → equity-at-risk fraction via the tier table.
      2. quantity = risk_dollars / stop_distance.
      3. Leverage cap — shrink position, never raise leverage.
      4. Single-position margin cap — clamp notional so margin posted
         stays within `cfg.max_single_position_margin_pct * equity`.

    The two caps are applied in order. After the leverage cap, the
    required leverage is at most cfg.max_leverage; the margin cap then
    bounds the notional given that leverage. Worst-case single-position
    loss = margin posted ≤ cap * equity.
    """
    entry = proposed.entry_price_ref
    if entry <= 0:  # pragma: no cover — Pydantic Field(gt=0) on entry_price_ref blocks this
        return _SizingResult(reason="ZERO_SIZE", detail="entry_price_ref <= 0")

    tier_pct = tier_for_confidence(proposed.confidence)
    if tier_pct is None:
        # Belt-and-braces — the proposal-sanity block already rejects on
        # confidence < floor. This catches malformed values that slipped
        # past Pydantic (shouldn't happen, but the sizing function is the
        # single source of truth for "what size is this order").
        return _SizingResult(
            reason="LOW_CONFIDENCE",
            detail=f"confidence={proposed.confidence:.3f} has no tier mapping",
        )

    risk_dollars = account.equity * tier_pct
    stop_distance = entry * proposed.suggested_stop_pct
    if stop_distance <= 0:  # pragma: no cover — entry>0 and stop_pct>0 by construction
        return _SizingResult(reason="ZERO_SIZE", detail="stop_distance <= 0")
    quantity = risk_dollars / stop_distance
    notional = quantity * entry
    required_lev = notional / account.equity

    # Step 1: leverage cap. Shrink the position; never raise leverage.
    if required_lev > cfg.max_leverage:
        quantity = (account.equity * cfg.max_leverage) / entry
        notional = quantity * entry
        required_lev = cfg.max_leverage

    # Step 2: single-position margin cap (under isolated margin, the
    # worst-case single-position loss = margin posted = notional /
    # leverage). Clamp notional while keeping leverage unchanged so the
    # operator-visible leverage value matches what the venue gets.
    eff_lev = max(required_lev, 1.0)  # margin = notional / max(lev, 1)
    margin_posted = notional / eff_lev
    margin_cap = cfg.max_single_position_margin_pct * account.equity
    if margin_posted > margin_cap:
        notional = margin_cap * eff_lev
        quantity = notional / entry
        margin_posted = margin_cap
        # required_lev unchanged — operator sees the leverage the venue is
        # actually set to; only the position size shrank.

    if quantity <= 0 or notional <= 0:  # pragma: no cover — equity>0, entry>0, max_lev>0 by construction
        return _SizingResult(reason="ZERO_SIZE", detail=f"quantity={quantity} notional={notional}")

    # Stop / TP prices.
    if proposed.side == "long":
        stop_price = entry * (1.0 - proposed.suggested_stop_pct)
        tp_price = entry * (1.0 + proposed.suggested_tp_pct)
    else:
        stop_price = entry * (1.0 + proposed.suggested_stop_pct)
        tp_price = entry * (1.0 - proposed.suggested_tp_pct)
        if tp_price <= 0:
            return _SizingResult(reason="ZERO_SIZE", detail="short tp_price <= 0")

    return _SizingResult(
        quantity=quantity,
        leverage=required_lev,
        stop_price=stop_price,
        tp_price=tp_price,
        notional_usd=notional,
        risk_dollars=risk_dollars,
    )


# ────────────────────────────────────────────────────────────────────────────
# Helpers
# ────────────────────────────────────────────────────────────────────────────


def _reject(
    proposed: ProposedOrder, reason_key: str, detail: str | None = None
) -> RejectedOrder:
    reason = REASON_CODES[reason_key]
    _log.info(
        "risk_rejected venue=%s symbol=%s side=%s reason=%s detail=%s",
        proposed.venue, proposed.symbol, proposed.side, reason, detail or "",
    )
    return RejectedOrder(proposed=proposed, reason=reason, detail=detail)


# Re-exported for typing convenience.
__all__ = [
    "CONFIDENCE_TIERS",
    "REASON_CODES",
    "RISK_HARD_CAPS",
    "AccountState",
    "ApprovedOrder",
    "ApprovedPolymarketOrder",
    "OpenPositionView",
    "PolymarketAccountState",
    "ProposedOrder",
    "ProposedPolymarketOrder",
    "RejectedOrder",
    "RejectedPolymarketOrder",
    "RiskConfig",
    "convexity_multiplier",
    "evaluate_perp_order",
    "evaluate_polymarket_order",
    "polymarket_event_size_usd",
    "tier_for_confidence",
]

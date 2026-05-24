"""Pydantic v2 models — inter-module data contracts.

ORM models (the row shapes) live in `models.py`. The contracts here are
what flows BETWEEN modules: signals produced by strategies, orders
proposed to the risk manager, the manager's verdicts. They are tested
independently and never bound to a SQLAlchemy session.
"""

from __future__ import annotations

import enum
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _new_id() -> str:
    return str(uuid.uuid4())


class Side(enum.StrEnum):
    LONG = "long"
    SHORT = "short"


class TrendSignal(BaseModel):
    """Emitted by the trend scanner. One per (venue, symbol) when entry
    conditions are met on the current 4h candle close.

    `indicators` snapshots the indicator values at signal time for audit.
    """

    model_config = ConfigDict(frozen=True)

    id: str = Field(default_factory=_new_id)
    created_at: datetime = Field(default_factory=_utcnow)
    venue: Literal["hyperliquid", "bybit"]
    symbol: str
    side: Literal["long", "short"]
    confidence: float = Field(ge=0, le=1)
    suggested_stop_pct: float = Field(gt=0, le=0.10)
    suggested_tp_pct: float = Field(gt=0, le=0.30)
    entry_price_ref: float = Field(gt=0)
    indicators: dict[str, Any]


# ────────────────────────────────────────────────────────────────────────────
# Risk manager contracts (Phase 3, docs/03-risk-rules.md)
# ────────────────────────────────────────────────────────────────────────────


class ProposedOrder(BaseModel):
    """Input to the risk manager. Built by the dispatcher from a signal.

    Note on `confidence`: the venture-style risk policy (2026-05) makes
    `confidence` the primary sizing input via the confidence-tier table
    in `docs/03-risk-rules.md`. Every producer must emit a calibrated
    value in [0, 1]; the default 0.65 lands in the 0.60-0.70 tier (5%
    equity at risk) and is reserved for strategies that genuinely cannot
    estimate confidence and have been justified at spec time.
    """

    model_config = ConfigDict(frozen=True)

    signal_id: str
    venue: Literal["hyperliquid", "bybit"]
    symbol: str
    side: Literal["long", "short"]
    suggested_stop_pct: float = Field(gt=0)
    suggested_tp_pct: float = Field(gt=0)
    source_strategy: Literal["trend", "event", "polymarket_arb", "memecoin"]
    # Reference price at signal-emit time. The risk manager treats this as
    # the entry price for sizing; the execution layer may fill at a slightly
    # different price (and reconciliation will catch material drift).
    entry_price_ref: float = Field(gt=0)
    # Confidence in [0, 1]. Drives the sizing tier via
    # docs/03-risk-rules.md -> Confidence-graded sizing. Default 0.65
    # is the 0.60-0.70 tier; trend-style legacy callers fall here.
    confidence: float = Field(ge=0.0, le=1.0, default=0.65)


class OpenPositionView(BaseModel):
    """Just the fields the risk manager needs to know about open positions
    when scoring a new proposal."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    venue: Literal["hyperliquid", "bybit"]
    side: Literal["long", "short"]
    quantity: float = Field(gt=0)
    entry_price: float = Field(gt=0)

    @property
    def notional(self) -> float:
        return self.quantity * self.entry_price


class AccountState(BaseModel):
    """Snapshot the risk manager evaluates against. Built once per scan tick
    by the dispatcher from the storage layer + venue clients.

    NOTE: all `*equity*` fields are in USD across the entire portfolio
    (HL + Bybit; Polymarket added in Phase 7.5). Drawdown and daily-loss
    halts are evaluated on combined equity per docs/03-risk-rules.md.
    """

    model_config = ConfigDict(frozen=True)

    equity: float = Field(gt=0)
    high_water_mark: float = Field(gt=0)
    daily_starting_equity: float = Field(gt=0)
    bot_status: Literal[
        "running", "halted_drawdown", "halted_daily_loss", "halted_manual"
    ]
    open_positions: list[OpenPositionView] = Field(default_factory=list)
    # symbol -> earliest time we can re-enter on this symbol.
    cooldown_until_by_symbol: dict[str, datetime] = Field(default_factory=dict)
    # Market liquidity context for the proposed symbol.
    market_24h_volume_usd: float = Field(ge=0)
    market_last_hour_volume_usd: float = Field(ge=0)
    # Exchange minimum notional (USD) for the proposed venue/symbol pair.
    exchange_min_notional_usd: float = Field(gt=0, default=10.0)


class ApprovedOrder(BaseModel):
    """Output when the risk manager approves a proposal."""

    model_config = ConfigDict(frozen=True)

    proposed: ProposedOrder
    quantity: float = Field(gt=0)
    leverage: float = Field(gt=0)
    stop_price: float = Field(gt=0)
    tp_price: float = Field(gt=0)
    notional_usd: float = Field(gt=0)
    risk_dollars: float = Field(gt=0)


class RejectedOrder(BaseModel):
    """Output when the risk manager rejects a proposal."""

    model_config = ConfigDict(frozen=True)

    proposed: ProposedOrder
    reason: str           # one of the documented reason-code constants
    detail: str | None = None


# ────────────────────────────────────────────────────────────────────────────
# Polymarket risk-manager contracts (Phase 7.5, docs/03-risk-rules.md Part B)
#
# Polymarket is a prediction-market venue: binary YES/NO outcome shares,
# no leverage, no exchange stop, capped loss = entry cost. The perp
# contracts above (long/short, stop/tp, margin/leverage) don't fit, so
# Polymarket gets its own parallel set of frozen models and a dedicated
# `evaluate_polymarket_order()` in `thabrew.risk.manager`.
# ────────────────────────────────────────────────────────────────────────────


class ProposedPolymarketOrder(BaseModel):
    """Input to `evaluate_polymarket_order`. Built from an LLM event-router
    proposal (venue="polymarket") or the structural-arb scanner.

    `max_entry_price` / `target_exit_price` are per-share prices in (0, 1).
    `position_size_usd` is the USD the strategy wants to deploy; the risk
    manager converts it to whole shares (`floor(size / max_entry_price)`).
    """

    model_config = ConfigDict(frozen=True)

    signal_id: str
    market_slug: str
    outcome: Literal["yes", "no"]
    max_entry_price: float = Field(gt=0, lt=1.0)   # per-share buy cap
    target_exit_price: float = Field(gt=0, le=1.0)  # per-share profit target
    position_size_usd: float = Field(gt=0)
    source_strategy: Literal["event", "polymarket_arb"]
    confidence: float = Field(ge=0.0, le=1.0, default=0.65)
    # On-chain / metadata identifiers (carried through to the position row).
    condition_id: str | None = None
    token_id: str | None = None
    market_question: str | None = None
    # When True the proposal is one leg of an explicit hedge, so the
    # "no opposite outcome on the same market" self-hedge guard is waived.
    is_hedge_leg: bool = False


class OpenPolymarketPositionView(BaseModel):
    """Just the fields the risk manager needs about an open Polymarket
    position when scoring a new proposal."""

    model_config = ConfigDict(frozen=True)

    market_slug: str
    outcome: Literal["yes", "no"]
    usdc_in: float = Field(gt=0)   # cost basis (USD deployed)


class PolymarketAccountState(BaseModel):
    """Snapshot `evaluate_polymarket_order` evaluates against. Carries the
    shared global-state fields (combined-portfolio equity/HWM/daily, bot
    status) plus Polymarket-specific portfolio + market context for the
    proposed market.

    `seconds_to_resolution` is computed by the caller (market resolution
    time minus now). `book_depth_usd_at_max_price` is the USD of asks
    available at or below `max_entry_price` (from the CLOB L2 book).
    """

    model_config = ConfigDict(frozen=True)

    # Shared global state (combined portfolio, USD).
    equity: float = Field(gt=0)
    high_water_mark: float = Field(gt=0)
    daily_starting_equity: float = Field(gt=0)
    bot_status: Literal[
        "running", "halted_drawdown", "halted_daily_loss", "halted_manual"
    ]
    # Base for the total-exposure-percentage cap (USD allocated to trading).
    active_capital_usd: float = Field(gt=0)
    open_polymarket_positions: list[OpenPolymarketPositionView] = Field(
        default_factory=list
    )
    # Market context for the proposed market.
    market_24h_volume_usd: float = Field(ge=0)
    market_last_hour_volume_usd: float = Field(ge=0, default=0.0)
    book_depth_usd_at_max_price: float = Field(ge=0, default=0.0)
    seconds_to_resolution: float = Field(default=0.0)
    # On-chain CTF condition id for the proposed market (from Gamma). Stamped
    # onto the persisted position so resolved winners can be redeemed on-chain
    # (audit CR4). Empty when unknown.
    condition_id: str = ""


class ApprovedPolymarketOrder(BaseModel):
    """Output when `evaluate_polymarket_order` approves a proposal."""

    model_config = ConfigDict(frozen=True)

    proposed: ProposedPolymarketOrder
    shares: int = Field(gt=0)
    max_entry_price: float = Field(gt=0, lt=1.0)
    target_exit_price: float = Field(gt=0, le=1.0)
    usdc_cost_estimate: float = Field(gt=0)   # shares * max_entry_price


class RejectedPolymarketOrder(BaseModel):
    """Output when `evaluate_polymarket_order` rejects a proposal."""

    model_config = ConfigDict(frozen=True)

    proposed: ProposedPolymarketOrder
    reason: str           # one of the documented reason-code constants
    detail: str | None = None


# ────────────────────────────────────────────────────────────────────────────
# Execution-layer contracts (Phase 3)
# ────────────────────────────────────────────────────────────────────────────


class Balance(BaseModel):
    """Account balance + margin info from a venue, in USD."""

    model_config = ConfigDict(frozen=True)

    venue: Literal["hyperliquid", "bybit"]
    equity: float = Field(ge=0)           # margin balance incl. unrealised
    available: float = Field(ge=0)        # free margin not allocated to positions
    used_margin: float = Field(ge=0)


class ExchangePosition(BaseModel):
    """A position as reported by the exchange. Distinct from the local
    `positions` row because this is the source of truth for reconciliation."""

    model_config = ConfigDict(frozen=True)

    venue: Literal["hyperliquid", "bybit"]
    symbol: str
    side: Literal["long", "short"]
    quantity: float       # base units; sign matches `side`
    entry_price: float = Field(gt=0)
    unrealized_pnl: float
    leverage: float = Field(ge=0)


class OrderResult(BaseModel):
    """Result of a place / cancel / close call on an exchange.

    `entry_order_id` is the exchange's id for the entry leg. `stop_order_id`
    and `tp_order_id` are set when the venue accepted attached bracket
    orders. If either is None on a market-with-brackets result, the order
    manager treats it as STOP_ATTACHMENT_FAILED and cancels the entry
    (docs/03-risk-rules.md → Order placement contract).
    """

    model_config = ConfigDict(frozen=True)

    venue: Literal["hyperliquid", "bybit"]
    symbol: str
    side: Literal["long", "short"]
    entry_order_id: str
    stop_order_id: str | None = None
    tp_order_id: str | None = None
    filled_quantity: float = Field(ge=0)
    avg_fill_price: float = Field(gt=0)
    leverage: float = Field(gt=0)
    raw: dict[str, Any] = Field(default_factory=dict)  # venue-specific extras


class ExternalClose(BaseModel):
    """A position close that happened venue-side without the bot placing the
    closing order — e.g. a stop or take-profit trigger firing on Hyperliquid.

    Reconstructed from the venue's fill history so the reconciliation loop can
    journal the real realized P&L (instead of silently deleting the stale
    local row, which hid losses from the calibration scoreboard).
    """

    model_config = ConfigDict(frozen=True)

    symbol: str
    exit_price: float = Field(gt=0)        # size-weighted avg of the close fills
    quantity: float = Field(ge=0)          # total size closed
    realized_pnl: float                    # venue-reported closed P&L (USD)
    fees: float = 0.0


class PolymarketOrderResult(BaseModel):
    """Result of a Polymarket CLOB order placement.

    Distinct from the perp `OrderResult`: no leverage, no stop/tp legs,
    `outcome` is yes/no rather than long/short, and there's no avg-fill
    guarantee on a GTC limit (the CLOB may rest it). `status` reflects
    what the CLOB returned; `filled_shares`/`avg_fill_price` are best-
    effort and reconciled against on-chain state by the reconciliation
    loop.
    """

    model_config = ConfigDict(frozen=True)

    venue: Literal["polymarket"] = "polymarket"
    market_slug: str
    outcome: Literal["yes", "no"]
    token_id: str | None = None
    order_id: str
    status: Literal["filled", "resting", "cancelled", "failed"]
    filled_shares: int = Field(ge=0, default=0)
    avg_fill_price: float = Field(ge=0, default=0.0)  # per-share, 0 if unfilled
    raw: dict[str, Any] = Field(default_factory=dict)


class OrderPlacementError(Exception):
    """Raised by execution clients when an exchange rejects an order.

    `kind` indicates the failure shape so the order manager can decide
    whether to retry, cancel the entry, or halt.
    """

    def __init__(
        self,
        message: str,
        *,
        kind: Literal[
            "entry_rejected",
            "stop_attachment_failed",
            "tp_attachment_failed",
            "insufficient_margin",
            "rate_limited",
            "transient",
            "unknown",
        ] = "unknown",
        venue: str | None = None,
        symbol: str | None = None,
        raw: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.venue = venue
        self.symbol = symbol
        self.raw = raw or {}

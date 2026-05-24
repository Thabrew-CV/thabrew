"""ExchangeClient protocol — venue-agnostic trading interface.

Spec: docs/05-api-integrations.md → "ExchangeClient protocol".

Both `hyperliquid_client.py` and `bybit_client.py` implement this protocol.
The order manager and reconciliation loop work against the protocol only;
strategy code never imports venue-specific modules.

Polymarket-specific methods (place_polymarket_limit, get_market_price,
redeem_resolved) are part of the eventual protocol per Phase 7.5, but are
not required of perp clients in Phase 3 — they raise NotImplementedError
when called on a perp client.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Protocol, runtime_checkable

from thabrew.storage.schemas import (
    Balance,
    ExchangePosition,
    ExternalClose,
    OrderResult,
    PolymarketOrderResult,
)


@runtime_checkable
class ExchangeClient(Protocol):
    """Trading interface for crypto perp venues.

    All methods are async. Implementations are expected to:
      - Convert venue-specific errors into `OrderPlacementError` with an
        appropriate `kind` so the order manager can act.
      - Be idempotent on `client_order_id` — if a place call retries with
        the same client id, the venue should reject the duplicate and the
        client returns the existing order's `OrderResult`.
      - Never raise on cancel-a-cancelled-or-filled order (treat as success).
    """

    venue: str

    # ── Account / state ────────────────────────────────────────────────────

    async def get_balance(self) -> Balance: ...

    async def get_positions(self) -> list[ExchangePosition]: ...

    # ── Trading (perps) ────────────────────────────────────────────────────

    async def place_market_with_brackets(
        self,
        *,
        symbol: str,
        side: str,                 # "long" | "short"
        quantity: float,
        leverage: float,
        stop_price: float,
        tp_price: float,
        client_order_id: str,
    ) -> OrderResult:
        """Place a market entry with stop + take-profit attached in one
        round trip. If the venue can't attach stops in a single call, the
        implementation must cancel the entry on stop-attach failure and
        raise `OrderPlacementError(kind="stop_attachment_failed")` — per
        docs/03-risk-rules.md → "Order placement contract"."""
        ...

    async def cancel_order(self, order_id: str, *, symbol: str | None = None) -> None: ...

    async def close_position(self, symbol: str) -> OrderResult: ...

    async def get_last_close(self, symbol: str) -> ExternalClose | None:
        """Return the most recent venue-side close for ``symbol`` (a stop/TP
        trigger the bot didn't place), reconstructed from fill history — or
        None if no close is found. Used by the reconciliation loop to journal
        the real realized P&L of a position that closed on the exchange.
        Implementations that can't reconstruct this return None."""
        ...

    # ── Streams ────────────────────────────────────────────────────────────

    async def stream_user_events(self) -> AsyncIterator[dict[str, Any]]:
        """Yields fill, cancel, and order-status events from the venue's
        user channel. Used by the reconciliation loop to detect changes
        the bot didn't initiate (e.g. liquidations, manual operator
        action in the venue UI)."""
        ...


# Polymarket-specific extensions live on a separate protocol; perp clients
# don't need to implement them.
@runtime_checkable
class PolymarketClient(Protocol):
    """Implemented by the Polymarket client only — Phase 7.5+."""

    venue: str

    async def place_polymarket_limit(
        self,
        *,
        market_slug: str,
        outcome: str,
        shares: int,
        max_price: float,
        client_order_id: str,
    ) -> PolymarketOrderResult: ...

    async def place_polymarket_sell(
        self,
        *,
        market_slug: str,
        outcome: str,
        shares: int,
        min_price: float,
        client_order_id: str,
    ) -> PolymarketOrderResult:
        """Sell (exit) shares of an open outcome at/above ``min_price`` — the
        flip-on-catalyst exit (docs/POLYMARKET-STRATEGY.md §2B). No exchange
        stop exists; this is the behavioural exit primitive the reconciler
        uses to realise a position before resolution."""
        ...

    async def get_market_price(self, market_slug: str, outcome: str) -> float: ...

    async def get_collateral_balance(self) -> float:
        """Spendable pUSD collateral (USD) in the trading wallet. 0.0 when
        unreadable. Drives the Polymarket exposure cap + sizing off the PM
        wallet rather than the Hyperliquid book (docs/POLYMARKET-V2-MIGRATION
        .md; audit H3)."""
        ...

    async def redeem_resolved(self, condition_id: str) -> dict[str, Any]: ...

"""Polymarket trading client (Phase 7.5).

Implements the `PolymarketClient` protocol (`execution/protocol.py`):
place a GTC limit buy, read the current ask price, and redeem resolved
positions. Polymarket is a prediction-market venue — binary YES/NO
outcome shares, **no leverage, no exchange stop/tp**, capped loss =
entry cost — so it does NOT implement the perp `ExchangeClient` contract.

Design (mirrors `hyperliquid_client.py`):
  - The underlying SDK (`py-clob-client`) is synchronous; we wrap calls
    in `asyncio.to_thread` to keep the public surface async.
  - **All SDK interaction is isolated behind the `_ClobLike` adapter**,
    whose methods take plain Python types (no SDK classes). Tests inject
    a fake `_ClobLike`; production builds a `_RealClobAdapter` in
    `from_credentials()` which lazily imports the SDK. This means the
    whole client + its tests run with the SDK *not installed* — the
    import only happens when live credentials are wired.
  - `py-clob-client` is archived upstream (a v2 client exists); keeping
    the SDK behind the adapter makes a future swap a one-class change.

Order semantics (docs/03-risk-rules.md → "Order placement contract
(Polymarket)"): place a GTC limit at/below `max_price`; the CLOB either
matches it immediately or rests it. We surface that as `status`
filled/resting; `filled_shares`/`avg_fill_price` are best-effort and
reconciled against on-chain state by the reconciliation loop (Phase 7.5
step 6). There is no exchange stop — the position is managed by the
mark-price-monitoring task.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from thabrew.storage.schemas import OrderPlacementError, PolymarketOrderResult

_log = logging.getLogger(__name__)

_DEFAULT_HOST = "https://clob.polymarket.com"
_POLYGON_CHAIN_ID = 137

# Resolves (market_slug, outcome) -> ERC-1155 token_id (or None when the
# market/outcome can't be resolved). Backed by the Gamma metadata client
# in production; a fake in tests.
TokenResolver = Callable[[str, str], Awaitable[str | None]]
# Redeems a resolved market's winning shares on-chain. Wired by the
# redemption loop (Phase 7.5 step 6); None until then.
Redeemer = Callable[[str], Awaitable[dict[str, Any]]]


class _ClobLike(Protocol):
    """Plain-typed surface the client needs from the CLOB SDK. The real
    adapter converts these to SDK calls; tests implement it directly."""

    def place_limit_buy(
        self, *, token_id: str, price: float, size: float
    ) -> dict[str, Any]: ...

    def place_limit_sell(
        self, *, token_id: str, price: float, size: float
    ) -> dict[str, Any]: ...

    def get_price(self, token_id: str, side: str) -> Any: ...

    def cancel(self, order_id: str) -> Any: ...


def _parse_price(raw: Any) -> float:
    """Coerce a CLOB get_price response ({"price": "0.40"} or a scalar)
    to a float; 0.0 on anything unparseable."""
    value = raw.get("price") if isinstance(raw, dict) else raw
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _parse_post_order_response(
    resp: Any,
    *,
    market_slug: str,
    outcome: str,
    token_id: str,
    shares: int,
    max_price: float,
) -> PolymarketOrderResult:
    """Map a CLOB post_order response into a PolymarketOrderResult.

    Raises OrderPlacementError(kind="entry_rejected") when the CLOB
    reports failure with no order id.
    """
    if not isinstance(resp, dict):
        raise OrderPlacementError(
            f"unexpected post_order response: {type(resp).__name__}",
            kind="unknown", venue="polymarket", symbol=market_slug,
        )
    success = bool(resp.get("success", False))
    order_id = str(
        resp.get("orderID") or resp.get("orderId") or resp.get("id") or ""
    )
    status_raw = str(resp.get("status") or "").lower()
    if not success and not order_id:
        err = resp.get("errorMsg") or resp.get("error") or "order rejected"
        raise OrderPlacementError(
            f"polymarket order rejected: {err}",
            kind="entry_rejected", venue="polymarket", symbol=market_slug,
            raw=resp,
        )
    # Map the CLOB status to our coarse lifecycle. A GTC limit at/below
    # the best ask matches immediately ("matched"); otherwise it rests
    # ("live"/"delayed"). filled/avg are best-effort pending reconciliation.
    if status_raw in ("matched", "filled"):
        status, filled, avg = "filled", shares, max_price
    elif status_raw in ("live", "delayed", "resting", "open"):
        status, filled, avg = "resting", 0, 0.0
    elif status_raw in ("cancelled", "canceled"):
        status, filled, avg = "cancelled", 0, 0.0
    else:
        status, filled, avg = ("resting" if order_id else "failed"), 0, 0.0
    return PolymarketOrderResult(
        market_slug=market_slug,
        outcome=outcome,  # type: ignore[arg-type]
        token_id=token_id,
        order_id=order_id or "unknown",
        status=status,  # type: ignore[arg-type]
        filled_shares=filled,
        avg_fill_price=avg,
        raw=resp,
    )


class PolymarketTradingClient:
    """Live Polymarket CLOB trading client."""

    venue = "polymarket"

    def __init__(
        self,
        *,
        clob: _ClobLike,
        token_resolver: TokenResolver,
        redeemer: Redeemer | None = None,
    ) -> None:
        self._clob = clob
        self._resolve = token_resolver
        self._redeemer = redeemer

    @classmethod
    def from_credentials(
        cls,
        *,
        private_key: str,
        funder_address: str,
        token_resolver: TokenResolver,
        signature_type: int = 1,
        host: str = _DEFAULT_HOST,
        chain_id: int = _POLYGON_CHAIN_ID,
        redeemer: Redeemer | None = None,
    ) -> PolymarketTradingClient:
        """Construct a live client. Lazily imports `py-clob-client` (not a
        core dependency — install the `polymarket` extra). Tests never hit
        this path; they construct the class with a fake `clob`."""
        clob = _build_real_clob_adapter(
            private_key=private_key, funder=funder_address,
            signature_type=signature_type, host=host, chain_id=chain_id,
        )
        return cls(clob=clob, token_resolver=token_resolver, redeemer=redeemer)

    async def place_polymarket_limit(
        self,
        *,
        market_slug: str,
        outcome: str,
        shares: int,
        max_price: float,
        client_order_id: str,
    ) -> PolymarketOrderResult:
        token_id = await self._resolve(market_slug, outcome)
        if not token_id:
            raise OrderPlacementError(
                f"could not resolve token_id for {market_slug}/{outcome}",
                kind="entry_rejected", venue=self.venue, symbol=market_slug,
            )
        try:
            resp = await asyncio.to_thread(
                self._clob.place_limit_buy,
                token_id=token_id, price=max_price, size=float(shares),
            )
        except OrderPlacementError:
            raise
        except Exception as exc:
            raise OrderPlacementError(
                f"polymarket place failed: {exc}",
                kind="transient", venue=self.venue, symbol=market_slug,
            ) from exc
        result = _parse_post_order_response(
            resp, market_slug=market_slug, outcome=outcome,
            token_id=token_id, shares=shares, max_price=max_price,
        )
        _log.info(
            "polymarket_order_placed market=%s outcome=%s shares=%d "
            "max_px=%.4f status=%s order_id=%s",
            market_slug, outcome, shares, max_price, result.status,
            result.order_id,
        )
        return result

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
        behavioural flip-on-catalyst exit (§2B). Mirrors the buy path: place a
        GTC limit sell, the CLOB matches or rests it; fills are best-effort and
        reconciled against on-chain state."""
        token_id = await self._resolve(market_slug, outcome)
        if not token_id:
            raise OrderPlacementError(
                f"could not resolve token_id for {market_slug}/{outcome}",
                kind="entry_rejected", venue=self.venue, symbol=market_slug,
            )
        try:
            resp = await asyncio.to_thread(
                self._clob.place_limit_sell,
                token_id=token_id, price=min_price, size=float(shares),
            )
        except OrderPlacementError:
            raise
        except Exception as exc:
            raise OrderPlacementError(
                f"polymarket sell failed: {exc}",
                kind="transient", venue=self.venue, symbol=market_slug,
            ) from exc
        result = _parse_post_order_response(
            resp, market_slug=market_slug, outcome=outcome,
            token_id=token_id, shares=shares, max_price=min_price,
        )
        _log.info(
            "polymarket_sell_placed market=%s outcome=%s shares=%d "
            "min_px=%.4f status=%s order_id=%s",
            market_slug, outcome, shares, min_price, result.status,
            result.order_id,
        )
        return result

    async def get_market_price(self, market_slug: str, outcome: str) -> float:
        """Current per-share BUY price (best ask) for the outcome, or 0.0
        when unresolvable/unavailable."""
        token_id = await self._resolve(market_slug, outcome)
        if not token_id:
            _log.warning(
                "polymarket_price_unresolved market=%s outcome=%s",
                market_slug, outcome,
            )
            return 0.0
        try:
            raw = await asyncio.to_thread(self._clob.get_price, token_id, "BUY")
        except Exception as exc:
            _log.warning(
                "polymarket_get_price_failed market=%s err=%s", market_slug, exc,
            )
            return 0.0
        return _parse_price(raw)

    async def cancel_order(self, order_id: str) -> None:
        """Cancel a resting order. Never raises on already-cancelled/filled
        (mirrors the perp client contract)."""
        try:
            await asyncio.to_thread(self._clob.cancel, order_id)
        except Exception as exc:
            _log.warning("polymarket_cancel_failed order=%s err=%s", order_id, exc)

    async def redeem_resolved(self, condition_id: str) -> dict[str, Any]:
        """Redeem winning shares of a resolved market on-chain. Delegates
        to the injected redeemer (the on-chain CTF redemption lands with
        the redemption loop, Phase 7.5 step 6)."""
        if self._redeemer is None:
            raise NotImplementedError(
                "on-chain redemption not wired; inject a redeemer "
                "(Phase 7.5 redemption loop)"
            )
        return await self._redeemer(condition_id)


def _build_real_clob_adapter(
    *,
    private_key: str,
    funder: str,
    signature_type: int,
    host: str,
    chain_id: int,
) -> _ClobLike:
    """Build the real SDK-backed adapter. Imports `py-clob-client` lazily
    so the package is only required when going live."""
    from py_clob_client.client import ClobClient  # type: ignore[import-not-found]

    clob = ClobClient(
        host, key=private_key, chain_id=chain_id,
        signature_type=signature_type, funder=funder,
    )
    clob.set_api_creds(clob.create_or_derive_api_creds())
    return _RealClobAdapter(clob)


class _RealClobAdapter:
    """Adapts the synchronous `py-clob-client` ClobClient to `_ClobLike`,
    keeping all SDK types (OrderArgs/OrderType/BUY) out of the rest of the
    module."""

    def __init__(self, clob: Any) -> None:
        self._c = clob

    def place_limit_buy(
        self, *, token_id: str, price: float, size: float
    ) -> dict[str, Any]:
        from py_clob_client.clob_types import (  # type: ignore[import-not-found]
            OrderArgs,
            OrderType,
        )
        from py_clob_client.order_builder.constants import (  # type: ignore[import-not-found]
            BUY,
        )

        args = OrderArgs(token_id=token_id, price=price, size=size, side=BUY)
        signed = self._c.create_order(args)
        return self._c.post_order(signed, OrderType.GTC)

    def place_limit_sell(
        self, *, token_id: str, price: float, size: float
    ) -> dict[str, Any]:
        from py_clob_client.clob_types import (  # type: ignore[import-not-found]
            OrderArgs,
            OrderType,
        )
        from py_clob_client.order_builder.constants import (  # type: ignore[import-not-found]
            SELL,
        )

        args = OrderArgs(token_id=token_id, price=price, size=size, side=SELL)
        signed = self._c.create_order(args)
        return self._c.post_order(signed, OrderType.GTC)

    def get_price(self, token_id: str, side: str) -> Any:
        return self._c.get_price(token_id, side)

    def cancel(self, order_id: str) -> Any:
        return self._c.cancel(order_id)


__all__ = [
    "PolymarketTradingClient",
    "Redeemer",
    "TokenResolver",
]

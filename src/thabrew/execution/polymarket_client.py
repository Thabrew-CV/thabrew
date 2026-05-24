"""Polymarket trading client (Phase 7.5).

Implements the `PolymarketClient` protocol (`execution/protocol.py`):
place a GTC limit buy, read the current ask price, and redeem resolved
positions. Polymarket is a prediction-market venue — binary YES/NO
outcome shares, **no leverage, no exchange stop/tp**, capped loss =
entry cost — so it does NOT implement the perp `ExchangeClient` contract.

Design (mirrors `hyperliquid_client.py`):
  - The underlying SDK (`py-clob-client-v2`) is synchronous; we wrap calls
    in `asyncio.to_thread` to keep the public surface async.
  - **All SDK interaction is isolated behind the `_ClobLike` adapter**,
    whose methods take plain Python types (no SDK classes). Tests inject
    a fake `_ClobLike`; production builds a `_RealClobAdapter` in
    `from_credentials()` which lazily imports the SDK. This means the
    whole client + its tests run with the SDK *not installed* — the
    import only happens when live credentials are wired.
  - Migrated to **CLOB V2** on 2026-05-24 (`docs/POLYMARKET-V2-MIGRATION.md`):
    the legacy `py-clob-client` (V1) no longer works against production.
    Because the SDK lives behind this one adapter, the swap was the
    "one-class change" the original design anticipated — the protocol
    (`_ClobLike`), the public client surface, and every test are unchanged.
    The V2 SDK handles the new EIP-712 domain/struct, pUSD collateral, and
    builder-code attribution internally; the adapter only maps our
    plain-typed calls onto `create_and_post_order` / `get_price` /
    `cancel_order` / `get_balance_allowance`.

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

    def get_collateral_balance(self) -> Any: ...


def _parse_price(raw: Any) -> float:
    """Coerce a CLOB get_price response ({"price": "0.40"} or a scalar)
    to a float; 0.0 on anything unparseable."""
    value = raw.get("price") if isinstance(raw, dict) else raw
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


# pUSD (like USDC) is a 6-decimal ERC-20; the CLOB balance-allowance endpoint
# returns the collateral balance in base units (e.g. "58960000" = $58.96).
_COLLATERAL_DECIMALS = 6


def _parse_balance(raw: Any) -> float:
    """Coerce a get_balance_allowance response into spendable USD.

    Shape: ``{"balance": "<base-units>"}`` (6-dp base units) or a bare
    scalar. Returns 0.0 on anything unparseable — a 0 read fails closed
    (no PM sizing), never masquerades as funds. The caller logs the raw +
    parsed value so the operator-present $1 live test surfaces any
    decimals/shape mismatch immediately.
    """
    value = raw.get("balance") if isinstance(raw, dict) else raw
    try:
        return float(value) / (10 ** _COLLATERAL_DECIMALS)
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
        signature_type: int = 0,
        host: str = _DEFAULT_HOST,
        chain_id: int = _POLYGON_CHAIN_ID,
        redeemer: Redeemer | None = None,
        builder_code: str | None = None,
        api_key: str | None = None,
        api_secret: str | None = None,
        api_passphrase: str | None = None,
    ) -> PolymarketTradingClient:
        """Construct a live client. Lazily imports `py-clob-client-v2` (not a
        core dependency — install the `polymarket` extra). Tests never hit
        this path; they construct the class with a fake `clob`.

        ``signature_type`` selects the auth flow (3 = POLY_1271 deposit wallet).
        **Pre-supplied API creds** (``api_key``/``api_secret``/``api_passphrase``)
        are used directly when present — required for deposit wallets, because
        the V2 SDK's ``create_or_derive_api_key`` cannot mint creds for a
        contract wallet (the CLOB /auth/api-key endpoint is ECDSA-only; SDK
        issues #70/#76). The operator's working creds are captured from the
        Polymarket UI session and injected via .env.live. When absent, the
        client falls back to deriving creds (EOA flow only).
        ``builder_code`` is an optional bytes32 builder-fee attribution code.
        """
        clob = _build_real_clob_adapter(
            private_key=private_key, funder=funder_address,
            signature_type=signature_type, host=host, chain_id=chain_id,
            builder_code=builder_code,
            api_key=api_key, api_secret=api_secret, api_passphrase=api_passphrase,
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

    async def get_collateral_balance(self) -> float:
        """Spendable pUSD collateral (USD) in the trading wallet, via the V2
        SDK's L2 balance-allowance read. 0.0 (fail-closed) on any error —
        a wallet that can't be read must not size a bet."""
        try:
            raw = await asyncio.to_thread(self._clob.get_collateral_balance)
        except Exception as exc:
            _log.warning("polymarket_get_balance_failed err=%s", exc)
            return 0.0
        bal = _parse_balance(raw)
        _log.info("polymarket_collateral_balance usd=%.4f raw=%s", bal, raw)
        return bal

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
    builder_code: str | None = None,
    api_key: str | None = None,
    api_secret: str | None = None,
    api_passphrase: str | None = None,
) -> _ClobLike:
    """Build the real SDK-backed adapter. Imports `py-clob-client-v2`
    lazily so the package is only required when going live.

    L2 API creds: when ``api_key``/``api_secret``/``api_passphrase`` are
    supplied (the deposit-wallet path — captured from the operator's working
    Polymarket session), they are attached directly. Otherwise the client
    derives them from the key (EOA path only; deposit-wallet derivation is
    broken upstream — SDK issues #70/#76). The V2 SDK signs the new Exchange
    domain/order-struct (ERC-7739 for sig type 3) and resolves pUSD
    collateral + per-token tick-size/neg-risk internally.
    """
    from py_clob_client_v2 import (  # type: ignore[import-not-found]
        ApiCreds,
        BuilderConfig,
        ClobClient,
    )

    builder_config = (
        BuilderConfig(builder_code=builder_code) if builder_code else None
    )
    creds = None
    if api_key and api_secret and api_passphrase:
        creds = ApiCreds(
            api_key=api_key, api_secret=api_secret, api_passphrase=api_passphrase,
        )
    clob = ClobClient(
        host, chain_id, key=private_key,
        creds=creds,
        signature_type=signature_type, funder=funder,
        builder_config=builder_config,
        retry_on_error=True,  # auto-retry the V2 order-version-mismatch (issue #336)
    )
    if creds is None:
        # EOA fallback: derive creds (deposit wallets must pass them in).
        clob.set_api_creds(clob.create_or_derive_api_key())
    return _RealClobAdapter(clob)


class _RealClobAdapter:
    """Adapts the synchronous `py-clob-client-v2` ClobClient to `_ClobLike`,
    keeping all SDK types (OrderArgs/OrderType/Side/...) out of the rest of
    the module. `options=PartialCreateOrderOptions()` lets the SDK auto-resolve
    each token's tick-size and neg-risk (→ correct Exchange domain)."""

    def __init__(self, clob: Any) -> None:
        self._c = clob

    def _place(
        self, *, token_id: str, price: float, size: float, buy: bool
    ) -> dict[str, Any]:
        from py_clob_client_v2 import (  # type: ignore[import-not-found]
            OrderArgs,
            OrderType,
            PartialCreateOrderOptions,
            Side,
        )

        side = Side.BUY if buy else Side.SELL
        return self._c.create_and_post_order(
            order_args=OrderArgs(
                token_id=token_id, price=price, size=size, side=side
            ),
            options=PartialCreateOrderOptions(),
            order_type=OrderType.GTC,
        )

    def place_limit_buy(
        self, *, token_id: str, price: float, size: float
    ) -> dict[str, Any]:
        return self._place(token_id=token_id, price=price, size=size, buy=True)

    def place_limit_sell(
        self, *, token_id: str, price: float, size: float
    ) -> dict[str, Any]:
        return self._place(token_id=token_id, price=price, size=size, buy=False)

    def get_price(self, token_id: str, side: str) -> Any:
        return self._c.get_price(token_id, side)

    def cancel(self, order_id: str) -> Any:
        from py_clob_client_v2 import OrderPayload  # type: ignore[import-not-found]

        return self._c.cancel_order(OrderPayload(orderID=order_id))

    def get_collateral_balance(self) -> Any:
        from py_clob_client_v2 import (  # type: ignore[import-not-found]
            AssetType,
            BalanceAllowanceParams,
        )

        return self._c.get_balance_allowance(
            BalanceAllowanceParams(asset_type=AssetType.COLLATERAL)
        )


__all__ = [
    "PolymarketTradingClient",
    "Redeemer",
    "TokenResolver",
]

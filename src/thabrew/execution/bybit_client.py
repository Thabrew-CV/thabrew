"""Bybit trading client (Phase 3) — CCXT V5 linear perps.

Implements `ExchangeClient` for live trading on Bybit USDT-margined perps.

Spec: docs/05-api-integrations.md → Bybit; docs/03-risk-rules.md → "Order
placement contract".

Bybit V5 accepts `stopLoss` and `takeProfit` as parameters on
`create_order`, attaching brackets server-side atomically. The exchange
either accepts the order with both brackets or rejects the order entirely
— there is no partial-attach state. This simplifies the placement
contract compared to Hyperliquid: a single round trip per entry, with
the venue guaranteeing atomicity.

Network architecture: sync CCXT wrapped in `asyncio.to_thread`, matching
the pattern used by `data/bybit_client.py` (avoids aiodns flakiness on
Windows).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Literal, Protocol

from thabrew.storage.schemas import (
    Balance,
    ExchangePosition,
    OrderPlacementError,
    OrderResult,
)

_log = logging.getLogger(__name__)


class _ExchangeLike(Protocol):
    """Sync CCXT ABI we need."""

    def fetch_balance(self, params: dict[str, Any] | None = ...) -> dict[str, Any]: ...

    def fetch_positions(
        self, symbols: list[str] | None = ..., params: dict[str, Any] | None = ...,
    ) -> list[dict[str, Any]]: ...

    def create_order(
        self, symbol: str, type: str, side: str, amount: float,
        price: float | None = ..., params: dict[str, Any] | None = ...,
    ) -> dict[str, Any]: ...

    def cancel_order(
        self, id: str, symbol: str | None = ..., params: dict[str, Any] | None = ...,
    ) -> dict[str, Any]: ...

    def set_leverage(
        self, leverage: float, symbol: str | None = ...,
        params: dict[str, Any] | None = ...,
    ) -> dict[str, Any]: ...

    def close(self) -> None: ...


def _build_exchange(
    *, api_key: str, api_secret: str, testnet: bool
) -> _ExchangeLike:
    """Construct a sync ccxt.bybit client. Imported lazily."""
    import ccxt  # type: ignore[import-untyped]

    config: dict[str, Any] = {
        "apiKey": api_key,
        "secret": api_secret,
        "enableRateLimit": True,
        "options": {"defaultType": "linear"},
    }
    if testnet:
        config["urls"] = {
            "api": {
                "public": "https://api-testnet.bybit.com",
                "private": "https://api-testnet.bybit.com",
            }
        }
    return ccxt.bybit(config)


def _to_ccxt_symbol(venue_symbol: str) -> str:
    """`BTCUSDT` → `BTC/USDT:USDT`."""
    if not venue_symbol.endswith("USDT"):
        raise ValueError(
            f"expected Bybit USDT-linear symbol ending in USDT, got {venue_symbol!r}"
        )
    base = venue_symbol[: -len("USDT")]
    if not base:
        raise ValueError(f"empty base in symbol {venue_symbol!r}")
    return f"{base}/USDT:USDT"


class BybitTradingClient:
    """Live trading client for Bybit USDT-linear perps."""

    venue = "bybit"

    def __init__(
        self,
        *,
        exchange: _ExchangeLike,
    ) -> None:
        self._exchange = exchange

    @classmethod
    def from_credentials(
        cls,
        *,
        api_key: str,
        api_secret: str,
        testnet: bool = False,
    ) -> BybitTradingClient:
        return cls(exchange=_build_exchange(
            api_key=api_key, api_secret=api_secret, testnet=testnet,
        ))

    # ── Account / state ────────────────────────────────────────────────────

    async def get_balance(self) -> Balance:
        # ccxt's sync fetch_balance signature is `fetch_balance(params={})`.
        # Passing `None` makes ccxt try to iterate it; pass an empty dict.
        bal = await asyncio.to_thread(self._exchange.fetch_balance, {})
        # CCXT unified format: bal['USDT']['free'], bal['USDT']['used'], bal['USDT']['total'].
        usdt = bal.get("USDT") or {}
        equity = float(usdt.get("total") or 0)
        available = float(usdt.get("free") or 0)
        used = float(usdt.get("used") or 0)
        return Balance(
            venue="bybit",
            equity=max(equity, 0.0),
            available=max(available, 0.0),
            used_margin=max(used, 0.0),
        )

    async def get_positions(self) -> list[ExchangePosition]:
        rows = await asyncio.to_thread(self._exchange.fetch_positions, None, {"category": "linear"})
        out: list[ExchangePosition] = []
        for r in rows:
            qty = float(r.get("contracts") or r.get("contractSize") or 0)
            if qty == 0:
                continue
            side_raw = (r.get("side") or "").lower()
            if side_raw not in ("long", "short"):
                continue
            entry = float(r.get("entryPrice") or 0)
            if entry <= 0:
                continue
            ccxt_sym = str(r.get("symbol") or "")
            base = ccxt_sym.split("/")[0] if "/" in ccxt_sym else ccxt_sym
            venue_sym = f"{base}USDT"
            out.append(
                ExchangePosition(
                    venue="bybit",
                    symbol=venue_sym,
                    side=side_raw,  # type: ignore[arg-type]
                    quantity=qty,
                    entry_price=entry,
                    unrealized_pnl=float(r.get("unrealizedPnl") or 0),
                    leverage=float(r.get("leverage") or 0),
                )
            )
        return out

    # ── Trading ────────────────────────────────────────────────────────────

    async def place_market_with_brackets(
        self,
        *,
        symbol: str,
        side: str,
        quantity: float,
        leverage: float,
        stop_price: float,
        tp_price: float,
        client_order_id: str,
    ) -> OrderResult:
        if side not in ("long", "short"):
            raise ValueError(f"invalid side {side!r}")
        ccxt_sym = _to_ccxt_symbol(symbol)
        ccxt_side = "buy" if side == "long" else "sell"

        # 1. Set leverage. Bybit accepts this idempotently — same-value calls
        # return a benign "leverage not modified" error, which we tolerate.
        try:
            await asyncio.to_thread(
                self._exchange.set_leverage, leverage, ccxt_sym,
                {"category": "linear"},
            )
        except Exception as exc:
            msg = str(exc).lower()
            if "not modified" not in msg and "same" not in msg:
                raise OrderPlacementError(
                    f"set_leverage failed: {exc}",
                    kind="transient", venue=self.venue, symbol=symbol,
                ) from exc

        # 2. Create the entry order with brackets attached. Bybit V5
        # validates both SL/TP up front — either it accepts the whole
        # bundle or it rejects the entry. Atomicity simplifies our
        # error handling vs Hyperliquid.
        params = {
            "category": "linear",
            "stopLoss": str(stop_price),
            "takeProfit": str(tp_price),
            "slTriggerBy": "MarkPrice",
            "tpTriggerBy": "MarkPrice",
            # Mark-price triggers: less manipulation-prone than last-price.
            "clientOrderId": client_order_id,
            "tpslMode": "Full",
            "reduceOnly": False,
        }
        try:
            resp = await asyncio.to_thread(
                self._exchange.create_order,
                ccxt_sym, "market", ccxt_side, quantity, None, params,
            )
        except Exception as exc:
            kind = _classify_bybit_error(str(exc))
            raise OrderPlacementError(
                f"create_order failed: {exc}",
                kind=kind, venue=self.venue, symbol=symbol,
            ) from exc

        order_id = str(resp.get("id") or "")
        if not order_id:
            raise OrderPlacementError(
                "Bybit returned no order id",
                kind="unknown", venue=self.venue, symbol=symbol, raw=resp,
            )

        info = resp.get("info") or {}
        # The CCXT-normalised `filled` and `average` are what we want when
        # available; otherwise fall back to the raw `info` payload.
        filled_qty = float(resp.get("filled") or info.get("cumExecQty") or quantity)
        avg_px = float(
            resp.get("average")
            or info.get("avgPrice")
            or resp.get("price")
            or 0
        )
        if avg_px <= 0:
            # If Bybit returned a market order ack but no fill price yet,
            # we surface this as transient — the order manager can retry or
            # poll for the fill.
            raise OrderPlacementError(
                "Bybit returned no avg fill price",
                kind="transient", venue=self.venue, symbol=symbol, raw=resp,
            )

        # On Bybit V5, the SL/TP IDs are not returned as separate ids; they
        # are linked to the parent order via `stopOrderId` / `tpOrderId` in
        # `info`. Different ccxt versions surface these slightly differently.
        stop_oid = info.get("stopOrderId") or info.get("slOrderId") or order_id + ":sl"
        tp_oid = info.get("tpOrderId") or order_id + ":tp"

        return OrderResult(
            venue="bybit",
            symbol=symbol,
            side=side,  # type: ignore[arg-type]
            entry_order_id=order_id,
            stop_order_id=str(stop_oid),
            tp_order_id=str(tp_oid),
            filled_quantity=filled_qty,
            avg_fill_price=avg_px,
            leverage=float(leverage),
            raw=resp,
        )

    async def cancel_order(self, order_id: str, *, symbol: str | None = None) -> None:
        if symbol is None:
            raise ValueError("Bybit cancel requires symbol")
        ccxt_sym = _to_ccxt_symbol(symbol)
        try:
            await asyncio.to_thread(
                self._exchange.cancel_order, order_id, ccxt_sym, {"category": "linear"},
            )
        except Exception as exc:
            msg = str(exc).lower()
            # Bybit's "already cancelled / filled / not found" responses are
            # idempotent success from our perspective.
            if any(s in msg for s in ("already", "not found", "not exists")):
                return
            raise OrderPlacementError(
                f"cancel failed: {exc}",
                kind="unknown", venue=self.venue, symbol=symbol,
            ) from exc

    async def close_position(self, symbol: str) -> OrderResult:
        """Flatten the position with a reduce-only market order."""
        ccxt_sym = _to_ccxt_symbol(symbol)
        # Look up the existing position size + side to determine the close
        # direction. We do not assume only one side is open per symbol; Bybit
        # one-way mode (which our spec requires) guarantees this.
        positions = await self.get_positions()
        pos = next((p for p in positions if p.symbol == symbol), None)
        if pos is None:
            raise OrderPlacementError(
                f"no open position on {symbol}",
                kind="entry_rejected", venue=self.venue, symbol=symbol,
            )
        ccxt_side = "sell" if pos.side == "long" else "buy"
        params = {"category": "linear", "reduceOnly": True}
        try:
            resp = await asyncio.to_thread(
                self._exchange.create_order,
                ccxt_sym, "market", ccxt_side, pos.quantity, None, params,
            )
        except Exception as exc:
            raise OrderPlacementError(
                f"close failed: {exc}",
                kind="unknown", venue=self.venue, symbol=symbol,
            ) from exc

        info = resp.get("info") or {}
        return OrderResult(
            venue="bybit",
            symbol=symbol,
            side=pos.side,
            entry_order_id=str(resp.get("id") or ""),
            stop_order_id=None,
            tp_order_id=None,
            filled_quantity=float(resp.get("filled") or info.get("cumExecQty") or 0),
            avg_fill_price=float(
                resp.get("average") or info.get("avgPrice") or resp.get("price") or 0
            ),
            leverage=1.0,
            raw=resp,
        )

    async def get_last_close(self, symbol: str):
        """Bybit is dormant (geofenced). Reconstructing closes from fill
        history isn't implemented; returns None so the reconciler falls back
        to a plain stale-row delete."""
        return None

    async def stream_user_events(self):
        """Phase 3 stub. The reconciliation loop (Phase 3.2) will use Bybit's
        WS user-trade channel via CCXT-pro or a direct websocket."""
        raise NotImplementedError("stream_user_events not yet implemented for Bybit")

    async def aclose(self) -> None:
        # Sync ccxt.bybit doesn't expose a close() method on all versions
        # (its urllib3 pool gets GC'd cleanly). Only call close if it
        # exists, so the integration script's finally-block teardown
        # doesn't crash on a clean run.
        close_fn = getattr(self._exchange, "close", None)
        if callable(close_fn):
            await asyncio.to_thread(close_fn)


def _classify_bybit_error(msg: str) -> Literal[
    "entry_rejected", "insufficient_margin", "rate_limited", "transient", "unknown",
]:
    msg = msg.lower()
    if any(s in msg for s in ("insufficient", "not enough", "balance")):
        return "insufficient_margin"
    if "rate limit" in msg or "too many" in msg:
        return "rate_limited"
    if any(s in msg for s in ("timeout", "5xx", "503", "504", "network")):
        return "transient"
    if any(s in msg for s in ("invalid", "rejected", "reduce-only", "price")):
        return "entry_rejected"
    return "unknown"

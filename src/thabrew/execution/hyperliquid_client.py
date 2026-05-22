"""Hyperliquid trading client (Phase 3).

Implements `ExchangeClient` for live trading on Hyperliquid perps.

Spec: docs/05-api-integrations.md → Hyperliquid; docs/03-risk-rules.md →
"Order placement contract (crypto perps)".

The underlying SDK (`hyperliquid-python-sdk`) is synchronous; we wrap calls
in `asyncio.to_thread` to keep the public surface async. Tests inject
`Exchange` and `Info` mocks via the constructor; production constructs them
from the operator's private key + endpoint.

Order placement semantics for `place_market_with_brackets`:
  1. Set leverage (**isolated**, per CLAUDE.md rule 11). If this fails,
     raise transient error.
  2. Place market entry. Wait for fill ack.
  3. Place stop trigger (reduce-only, trigger-on-mark, market-on-trigger).
     If this fails, immediately close the position and raise
     `OrderPlacementError(kind="stop_attachment_failed")`.
  4. Place TP trigger. If this fails, log a warning but accept the trade —
     the stop is sufficient protection.

This is a conservative sequential implementation. A future optimisation
(Phase 3.1) is to use `bulk_orders(..., grouping="normalTpsl")` for atomic
placement of all three legs in one round trip.

ISOLATED MARGIN is mandatory. The third positional arg to HL's
`update_leverage` is `is_cross`; we pass `False`. Per `CLAUDE.md` rule 11
and `docs/03-risk-rules.md`, cross-margin is refused on every venue that
exposes the choice. With isolated, the worst-case single-position loss is
the margin posted on that position, which is what the 40% single-position
margin cap is built around.
"""

from __future__ import annotations

import asyncio
import logging
import math
from typing import Any, Literal, Protocol

from thabrew.storage.schemas import (
    Balance,
    ExchangePosition,
    ExternalClose,
    OrderPlacementError,
    OrderResult,
)

# Hyperliquid price precision rules (from HL docs):
#   - Prices have at most 5 significant figures, AND
#   - At most (6 - szDecimals) decimal places for perps.
# We enforce the 5-sig-figs rule here (the binding constraint for most
# perps including BTC/ETH). The decimals rule depends on per-asset
# szDecimals which we don't query at order-placement time — for high-
# priced assets like BTC, 5 sig figs implies integer prices anyway, so
# the decimals rule never binds. For very-low-priced tokens (SHIB-like),
# this rounder may emit a price with too many decimals; that's a known
# limitation, surface for fix when those assets become relevant.
_HL_SIG_FIGS = 5


def _round_hl_price(price: float) -> float:
    """Round a price to Hyperliquid's max-5-significant-figures rule.

    Returns the input unchanged for non-positive or non-finite inputs.
    """
    if not math.isfinite(price) or price <= 0:
        return price
    exponent = math.floor(math.log10(price))
    factor = 10 ** (exponent - _HL_SIG_FIGS + 1)
    return round(price / factor) * factor


def _round_hl_size(qty: float, sz_decimals: int) -> float:
    """Round an order size DOWN to the asset's `szDecimals` precision.

    Hyperliquid rejects (and the SDK's `float_to_wire` raises) any size
    carrying more decimals than the asset permits. We round *down* (floor)
    rather than nearest so the resulting notional never exceeds what the
    risk manager sized — a slightly smaller fill is always safe; a larger
    one could breach the margin cap. The `{:.8f}` round-trip guarantees the
    value is clean to 8 decimals, which is what `float_to_wire` checks.
    """
    if sz_decimals < 0 or not math.isfinite(qty) or qty <= 0:
        return qty
    factor = 10 ** sz_decimals
    floored = math.floor(qty * factor) / factor
    # Normalize away binary float dust so float_to_wire sees a clean value.
    return float(f"{floored:.{sz_decimals}f}")


_log = logging.getLogger(__name__)


class _ExchangeLike(Protocol):
    """Sync ABI we need from `hyperliquid.exchange.Exchange`."""

    def market_open(
        self, name: str, is_buy: bool, sz: float, px: float | None = ...,
        slippage: float = ..., cloid: Any = ..., builder: Any = ...,
    ) -> dict[str, Any]: ...

    def market_close(
        self, coin: str, sz: float | None = ..., px: float | None = ...,
        slippage: float = ..., cloid: Any = ..., builder: Any = ...,
    ) -> dict[str, Any]: ...

    def order(
        self, name: str, is_buy: bool, sz: float, limit_px: float,
        order_type: dict[str, Any], reduce_only: bool = ...,
        cloid: Any = ..., builder: Any = ...,
    ) -> dict[str, Any]: ...

    def cancel(self, name: str, oid: int) -> dict[str, Any]: ...

    def update_leverage(
        self, leverage: int, name: str, is_cross: bool = ...
    ) -> dict[str, Any]: ...


class _InfoLike(Protocol):
    """Sync ABI we need from `hyperliquid.info.Info`."""

    def user_state(self, address: str, dex: str = ...) -> dict[str, Any]: ...

    def all_mids(self, dex: str = ...) -> dict[str, str]: ...

    def meta(self, dex: str = ...) -> dict[str, Any]: ...


def _build_exchange_and_info(
    *, private_key: str, address: str, testnet: bool
) -> tuple[_ExchangeLike, _InfoLike, str]:
    """Construct real HL SDK objects. Imported lazily — tests inject mocks."""
    from eth_account import Account  # type: ignore[import-untyped]
    from hyperliquid.exchange import Exchange
    from hyperliquid.info import Info
    from hyperliquid.utils import constants

    url = constants.TESTNET_API_URL if testnet else constants.MAINNET_API_URL
    wallet = Account.from_key(private_key)
    info = Info(url, skip_ws=True)
    exchange = Exchange(wallet, url, account_address=address)
    return exchange, info, address


class HyperliquidTradingClient:
    """Live trading client for Hyperliquid perps."""

    venue = "hyperliquid"

    def __init__(
        self,
        *,
        account_address: str,
        exchange: _ExchangeLike,
        info: _InfoLike,
        default_slippage: float = 0.01,  # 1% — HL recommended for market-open
        min_order_notional_usd: float = 0.0,
    ) -> None:
        self._address = account_address
        self._exchange = exchange
        self._info = info
        self._slippage = default_slippage
        # Dust-fill floor. A near-empty margin account can partially fill a
        # market order far below the intended size (e.g. risk sized $68 but
        # margin only allowed $0.09 to fill). Such a position is pointless
        # and misleads the operator. When > 0, a fill whose notional falls
        # below this floor is closed and rejected as entry_rejected — the
        # same operator-facing outcome as an outright margin rejection.
        # 0.0 (default) disables the guard so existing tests are unaffected.
        self._min_order_notional_usd = max(0.0, float(min_order_notional_usd))
        # Per-asset size precision (`szDecimals`), lazily loaded from HL's
        # `meta()` and cached for the process lifetime. HL rejects an order
        # whose size carries more decimals than the asset allows; the SDK's
        # `float_to_wire` raises ("float_to_wire causes rounding") before
        # the request even leaves. We round size to this precision at
        # placement time. (See `_round_hl_size`.)
        self._sz_decimals: dict[str, int] = {}

    @classmethod
    def from_credentials(
        cls,
        *,
        private_key: str,
        account_address: str,
        testnet: bool = False,
        min_order_notional_usd: float = 0.0,
    ) -> HyperliquidTradingClient:
        exchange, info, address = _build_exchange_and_info(
            private_key=private_key, address=account_address, testnet=testnet,
        )
        return cls(
            account_address=address, exchange=exchange, info=info,
            min_order_notional_usd=min_order_notional_usd,
        )

    # ── Account / state ────────────────────────────────────────────────────

    async def get_balance(self) -> Balance:
        state = await asyncio.to_thread(self._info.user_state, self._address)
        margin_summary = state.get("marginSummary") or {}
        cross_margin = state.get("crossMarginSummary") or {}
        equity = float(margin_summary.get("accountValue") or 0)
        # HL's free margin is in the cross summary.
        available = float(cross_margin.get("totalRawUsd") or 0)
        used = float(margin_summary.get("totalMarginUsed") or 0)
        return Balance(
            venue="hyperliquid",
            equity=max(equity, 0.0),
            available=max(available, 0.0),
            used_margin=max(used, 0.0),
        )

    async def get_positions(self) -> list[ExchangePosition]:
        state = await asyncio.to_thread(self._info.user_state, self._address)
        out: list[ExchangePosition] = []
        for asset_position in state.get("assetPositions") or []:
            pos = asset_position.get("position") or {}
            szi = float(pos.get("szi") or 0)
            if szi == 0:
                continue
            entry_px = float(pos.get("entryPx") or 0)
            if entry_px <= 0:
                continue
            side: Literal["long", "short"] = "long" if szi > 0 else "short"
            out.append(
                ExchangePosition(
                    venue="hyperliquid",
                    symbol=str(pos["coin"]),
                    side=side,
                    quantity=abs(szi),
                    entry_price=entry_px,
                    unrealized_pnl=float(pos.get("unrealizedPnl") or 0),
                    leverage=float((pos.get("leverage") or {}).get("value") or 0),
                )
            )
        return out

    # ── Trading ────────────────────────────────────────────────────────────

    async def _resolve_sz_decimals(self, symbol: str) -> int:
        """Return the asset's `szDecimals`, loading + caching HL `meta()`
        on first miss. Falls back to a conservative 0 decimals (whole
        units) if the asset is absent from meta — that never over-sizes
        and still produces a wire-clean value."""
        if not self._sz_decimals:
            try:
                meta = await asyncio.to_thread(self._info.meta)
                for asset in meta.get("universe") or []:
                    name = asset.get("name")
                    if name is not None:
                        self._sz_decimals[str(name)] = int(
                            asset.get("szDecimals", 0) or 0
                        )
            except Exception as exc:
                _log.warning(
                    "sz_decimals_meta_load_failed venue=%s err=%s",
                    self.venue, exc,
                )
        return self._sz_decimals.get(symbol, 0)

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
        is_buy = side == "long"

        # Round prices to HL's 5-sig-figs precision rule. The caller can
        # pass whatever prices they computed (e.g. mid*0.99 = 79210.89,
        # 7 sig figs); HL rejects anything beyond 5 sig figs with "Order
        # has invalid price." We coerce here.
        stop_price = _round_hl_price(stop_price)
        tp_price = _round_hl_price(tp_price)

        # Round the order size to the asset's szDecimals. The risk manager
        # emits a raw float (risk_usd / price math, e.g. 0.482948023569224)
        # that carries far more decimals than HL allows — the SDK's
        # `float_to_wire` raises ("float_to_wire causes rounding") before
        # the order is even sent. Round DOWN so the notional never exceeds
        # the sized amount. If rounding zeroes the size (position too small
        # for the asset's precision), reject loudly rather than send a 0.
        sz_decimals = await self._resolve_sz_decimals(symbol)
        rounded_qty = _round_hl_size(quantity, sz_decimals)
        if rounded_qty <= 0:
            raise OrderPlacementError(
                f"size {quantity} rounds to 0 at szDecimals={sz_decimals} "
                f"for {symbol}; position too small to place",
                kind="entry_rejected", venue=self.venue, symbol=symbol,
            )
        if rounded_qty != quantity:
            _log.info(
                "hl_size_rounded venue=%s symbol=%s raw=%s rounded=%s "
                "sz_decimals=%d",
                self.venue, symbol, quantity, rounded_qty, sz_decimals,
            )
        quantity = rounded_qty

        # 1. Leverage in ISOLATED margin mode (CLAUDE.md rule 11).
        # HL accepts ints; we floor (never above the caller's cap — the
        # risk manager has already bounded leverage; if it emitted 20.5
        # we still take 20, not 21).
        lev_int = max(1, math.floor(leverage))
        try:
            await asyncio.to_thread(
                # signature: update_leverage(leverage, name, is_cross=False)
                # is_cross=False ⇒ isolated. NEVER flip this to True.
                self._exchange.update_leverage, lev_int, symbol, False,
            )
        except Exception as exc:
            raise OrderPlacementError(
                f"update_leverage failed: {exc}",
                kind="transient", venue=self.venue, symbol=symbol,
            ) from exc

        # 2. Market entry.
        entry_resp = await asyncio.to_thread(
            self._exchange.market_open,
            symbol, is_buy, quantity, None, self._slippage, None, None,
        )
        entry_oid, fill_qty, fill_px = _parse_entry_response(entry_resp, symbol, self.venue)

        # 2a. Verify the venue accepted our isolated-margin request.
        # Per CLAUDE.md rule 11 cross margin is refused everywhere. If HL
        # reports the open position as cross-margined despite our is_cross=False,
        # immediately close it and raise — we must NEVER hold a cross-margin
        # position. Phase 9 acceptance per docs/07 requires this verification.
        try:
            await self._assert_isolated(symbol)
        except OrderPlacementError as iso_exc:
            _log.error(
                "isolated_margin_verification_failed venue=%s symbol=%s "
                "closing immediately: %s",
                self.venue, symbol, iso_exc,
            )
            await self._safe_close(symbol)
            raise

        # 2c. Dust / margin-starved fill guard. If the venue partially filled
        # far below the intended size (near-empty margin), the resulting
        # position is pointless and misleading. Close it and reject — same
        # operator outcome as an outright margin rejection — rather than
        # bracket and keep a dust position. Skipped when disabled (floor 0)
        # or when the fill price is unknown (never reject on missing data).
        if self._min_order_notional_usd > 0.0 and fill_px and fill_qty:
            fill_notional = fill_qty * fill_px
            if fill_notional < self._min_order_notional_usd:
                _log.warning(
                    "dust_fill_rejected venue=%s symbol=%s filled_notional=%.4f "
                    "floor=%.2f (margin-starved partial fill); closing dust",
                    self.venue, symbol, fill_notional,
                    self._min_order_notional_usd,
                )
                await self._safe_close(symbol)
                raise OrderPlacementError(
                    f"filled notional ${fill_notional:.4f} below floor "
                    f"${self._min_order_notional_usd:.2f} — margin-starved "
                    f"partial fill; closed dust",
                    kind="entry_rejected", venue=self.venue, symbol=symbol,
                )

        # 3. Stop trigger (reduce-only, market-on-trigger).
        try:
            stop_oid = await self._place_trigger(
                symbol=symbol, side_opposite=not is_buy, quantity=fill_qty,
                trigger_px=stop_price, tpsl="sl",
            )
        except OrderPlacementError as stop_exc:
            _log.error(
                "stop_attachment_failed venue=%s symbol=%s "
                "closing entry immediately: %s",
                self.venue, symbol, stop_exc,
            )
            await self._safe_close(symbol)
            raise OrderPlacementError(
                f"stop attach failed: {stop_exc}",
                kind="stop_attachment_failed",
                venue=self.venue, symbol=symbol,
                raw=stop_exc.raw,
            ) from stop_exc

        # 4. TP trigger. A failure here is not fatal — the stop is in place.
        tp_oid: str | None = None
        try:
            tp_oid = await self._place_trigger(
                symbol=symbol, side_opposite=not is_buy, quantity=fill_qty,
                trigger_px=tp_price, tpsl="tp",
            )
        except OrderPlacementError as tp_exc:
            _log.warning(
                "tp_attachment_failed_nonfatal venue=%s symbol=%s entry+stop OK: %s",
                self.venue, symbol, tp_exc,
            )

        return OrderResult(
            venue="hyperliquid",
            symbol=symbol,
            side=side,  # type: ignore[arg-type]
            entry_order_id=entry_oid,
            stop_order_id=stop_oid,
            tp_order_id=tp_oid,
            filled_quantity=fill_qty,
            avg_fill_price=fill_px,
            leverage=float(lev_int),
            raw={"entry": entry_resp},
        )

    async def cancel_order(self, order_id: str, *, symbol: str | None = None) -> None:
        if symbol is None:
            raise ValueError(
                "Hyperliquid cancel requires symbol (coin name)"
            )
        try:
            oid = int(order_id)
        except ValueError as exc:
            raise OrderPlacementError(
                f"non-integer order_id {order_id!r}",
                kind="unknown", venue=self.venue, symbol=symbol,
            ) from exc
        resp = await asyncio.to_thread(self._exchange.cancel, symbol, oid)
        # HL cancel is best-effort — treat "already cancelled / filled" as success.
        if not _is_ok(resp):
            err = _extract_error(resp)
            if "already" in (err or "").lower():
                return
            raise OrderPlacementError(
                f"cancel failed: {err}", kind="unknown",
                venue=self.venue, symbol=symbol, raw=resp,
            )

    async def get_last_close(self, symbol: str) -> ExternalClose | None:
        """Reconstruct the most recent venue-side close for ``symbol`` from
        fill history (used to journal stop/TP triggers the bot didn't place).

        Hyperliquid splits one close into several fills sharing the same
        ``time``; we take the most recent close burst (the fills with the
        max ``time`` whose ``dir`` starts with "Close"), size-weight the exit
        price, and sum the venue-reported ``closedPnl`` + ``fee``. Returns
        None if no close fill is found or the data can't be parsed."""
        try:
            fills = await asyncio.to_thread(self._info.user_fills, self._address)
        except Exception as exc:
            _log.warning(
                "get_last_close_fills_failed venue=%s symbol=%s err=%s",
                self.venue, symbol, exc,
            )
            return None
        closes = [
            f for f in (fills or [])
            if f.get("coin") == symbol
            and str(f.get("dir", "")).startswith("Close")
        ]
        if not closes:
            return None
        latest_t = max(int(f.get("time", 0)) for f in closes)
        burst = [f for f in closes if int(f.get("time", 0)) == latest_t]
        try:
            total_sz = sum(abs(float(f["sz"])) for f in burst)
            if total_sz <= 0:
                return None
            vwap = sum(abs(float(f["sz"])) * float(f["px"]) for f in burst) / total_sz
            realized = sum(float(f.get("closedPnl") or 0.0) for f in burst)
            fees = sum(float(f.get("fee") or 0.0) for f in burst)
        except (KeyError, ValueError, TypeError) as exc:
            _log.warning(
                "get_last_close_parse_failed venue=%s symbol=%s err=%s",
                self.venue, symbol, exc,
            )
            return None
        return ExternalClose(
            symbol=symbol, exit_price=vwap, quantity=total_sz,
            realized_pnl=realized, fees=fees,
        )

    async def close_position(self, symbol: str) -> OrderResult:
        resp = await asyncio.to_thread(
            self._exchange.market_close, symbol, None, None, self._slippage, None, None,
        )
        oid, qty, px = _parse_entry_response(resp, symbol, self.venue)
        # close_position result still uses OrderResult; side reflects the *closing*
        # direction. Convention: report the side that was CLOSED (so a long-close
        # reports side="long"), not the side of the closing order.
        return OrderResult(
            venue="hyperliquid",
            symbol=symbol,
            side="long",  # close direction not introspectable from response alone
            entry_order_id=oid,
            stop_order_id=None,
            tp_order_id=None,
            filled_quantity=qty,
            avg_fill_price=px,
            leverage=1.0,
            raw=resp,
        )

    async def stream_user_events(self):
        """Phase 3 stub: HL user-event WS subscription requires the SDK's
        `subscribe` API plus a callback. We'll wire this in the reconciliation
        loop (Phase 3.2). For now, raise so callers know it's not available."""
        raise NotImplementedError("stream_user_events not yet implemented for HL")

    # ── Helpers ────────────────────────────────────────────────────────────

    async def _place_trigger(
        self,
        *,
        symbol: str,
        side_opposite: bool,
        quantity: float,
        trigger_px: float,
        tpsl: Literal["sl", "tp"],
    ) -> str:
        """Place a reduce-only trigger order that becomes a market order when hit."""
        # Limit price for trigger order must be set; HL requires it as a fallback.
        # For a market-on-trigger, set limit_px to the worst-case acceptable fill
        # (entry-side aggressive). For 'sl' on a long, that's a far-below px; for
        # 'tp' on a long, a far-above px. We use trigger_px ± 25% as a safe band.
        if side_opposite:  # closing a long → sell at trigger
            limit_px = trigger_px * (1.0 - 0.25 if tpsl == "sl" else 1.0 + 0.25)
        else:
            limit_px = trigger_px * (1.0 + 0.25 if tpsl == "sl" else 1.0 - 0.25)
        # Both trigger_px and limit_px need to satisfy HL's 5-sig-figs rule.
        trigger_px = _round_hl_price(trigger_px)
        limit_px = _round_hl_price(limit_px)
        order_type = {
            "trigger": {
                "triggerPx": trigger_px,
                "isMarket": True,
                "tpsl": tpsl,
            }
        }
        resp = await asyncio.to_thread(
            self._exchange.order,
            symbol, side_opposite, quantity, limit_px, order_type, True, None, None,
        )
        if not _is_ok(resp):
            raise OrderPlacementError(
                _extract_error(resp) or "trigger order rejected",
                kind="stop_attachment_failed" if tpsl == "sl" else "tp_attachment_failed",
                venue=self.venue, symbol=symbol, raw=resp,
            )
        # Extract oid from response — same shape as entry.
        oid, _, _ = _parse_entry_response(resp, symbol, self.venue, expect_fill=False)
        return oid

    async def _safe_close(self, symbol: str) -> None:
        try:
            await asyncio.to_thread(
                self._exchange.market_close, symbol, None, None, self._slippage, None, None,
            )
        except Exception as exc:
            _log.error("safe_close_failed venue=%s symbol=%s: %s", self.venue, symbol, exc)

    async def _assert_isolated(self, symbol: str) -> None:
        """Read back the open position and verify isolated margin.

        Per CLAUDE.md rule 11 + docs/03-risk-rules.md, cross-margin is
        refused on every venue that exposes the choice. The
        update_leverage call earlier in place_market_with_brackets
        passes is_cross=False, but a venue or SDK regression could
        silently land us in cross-margin land. This belt-and-braces
        verification queries the position immediately after the entry
        fills and raises OrderPlacementError(kind="cross_margin_detected")
        if HL reports `leverage.type != "isolated"`. The caller closes
        the position before re-raising — we MUST NOT hold a cross-margin
        position even briefly.
        """
        state = await asyncio.to_thread(self._info.user_state, self._address)
        for asset_position in state.get("assetPositions") or []:
            pos = asset_position.get("position") or {}
            if str(pos.get("coin") or "") != symbol:
                continue
            lev = pos.get("leverage") or {}
            margin_type = str(lev.get("type") or "").lower()
            if margin_type == "isolated":
                return  # ✓ as expected
            raise OrderPlacementError(
                f"position opened in {margin_type!r} margin mode, expected 'isolated'. "
                f"Refusing to hold cross-margin position. HL reported: leverage={lev!r}",
                kind="cross_margin_detected",
                venue=self.venue, symbol=symbol,
                raw={"position": pos},
            )
        # Position not found in user_state — could be a sync race. Treat as
        # transient; the bracket-watcher / reconciliation loop will catch
        # any orphan position on the next tick.
        _log.warning(
            "isolated_verification_position_not_found venue=%s symbol=%s "
            "(transient sync; reconciliation will handle)",
            self.venue, symbol,
        )


# ────────────────────────────────────────────────────────────────────────────
# Response parsing
# ────────────────────────────────────────────────────────────────────────────


def _is_ok(resp: dict[str, Any]) -> bool:
    return resp.get("status") == "ok"


def _extract_error(resp: dict[str, Any]) -> str | None:
    if resp.get("status") == "err":
        return str(resp.get("response") or "unknown error")
    # Nested per-leg errors inside an otherwise-ok bulk response.
    data = (resp.get("response") or {}).get("data") or {}
    statuses = data.get("statuses") or []
    for s in statuses:
        if isinstance(s, dict) and "error" in s:
            return str(s["error"])
    return None


def _parse_entry_response(
    resp: dict[str, Any], symbol: str, venue: str, *, expect_fill: bool = True,
) -> tuple[str, float, float]:
    """Extract (order_id, filled_qty, avg_fill_px) from an HL order response."""
    if not _is_ok(resp):
        raise OrderPlacementError(
            _extract_error(resp) or "order rejected",
            kind="entry_rejected", venue=venue, symbol=symbol, raw=resp,
        )
    data = (resp.get("response") or {}).get("data") or {}
    statuses = data.get("statuses") or []
    if not statuses:
        raise OrderPlacementError(
            "empty statuses in response", kind="unknown",
            venue=venue, symbol=symbol, raw=resp,
        )
    st = statuses[0]
    if "error" in st:
        raise OrderPlacementError(
            str(st["error"]), kind="entry_rejected",
            venue=venue, symbol=symbol, raw=resp,
        )
    if "filled" in st:
        f = st["filled"]
        return str(f["oid"]), float(f["totalSz"]), float(f["avgPx"])
    if "resting" in st:
        r = st["resting"]
        # Resting (limit) order — no fill yet. Acceptable for triggers but not entries.
        if expect_fill:
            raise OrderPlacementError(
                "entry order rested instead of filling",
                kind="entry_rejected", venue=venue, symbol=symbol, raw=resp,
            )
        return str(r["oid"]), 0.0, 0.0
    raise OrderPlacementError(
        f"unrecognised status shape: {st}", kind="unknown",
        venue=venue, symbol=symbol, raw=resp,
    )

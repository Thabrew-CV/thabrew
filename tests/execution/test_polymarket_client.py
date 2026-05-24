"""Tests for thabrew.execution.polymarket_client (Phase 7.5).

The SDK is never touched: we inject a fake `_ClobLike` (the plain-typed
adapter surface) plus a fake token resolver. This proves the client
runs with `py-clob-client` NOT installed — the real SDK import lives
only in `from_credentials()` / `_build_real_clob_adapter`, which these
tests don't exercise.
"""

from __future__ import annotations

from typing import Any

import pytest

from thabrew.execution.polymarket_client import (
    PolymarketTradingClient,
    _parse_balance,
    _parse_post_order_response,
    _parse_price,
)
from thabrew.storage.schemas import OrderPlacementError, PolymarketOrderResult


class FakeClob:
    """Records calls; returns configurable responses (the _ClobLike surface)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.place_resp: Any = {"success": True, "orderID": "0xabc", "status": "matched"}
        self.price_resp: Any = {"price": "0.42"}
        self.balance_resp: Any = {"balance": "58960000"}  # $58.96 in 6-dp base units
        self.raise_on_place: Exception | None = None
        self.raise_on_balance: Exception | None = None

    def place_limit_buy(self, *, token_id: str, price: float, size: float) -> dict:
        self.calls.append(("place_limit_buy", {"token_id": token_id, "price": price, "size": size}))
        if self.raise_on_place is not None:
            raise self.raise_on_place
        return self.place_resp

    def get_price(self, token_id: str, side: str) -> Any:
        self.calls.append(("get_price", {"token_id": token_id, "side": side}))
        return self.price_resp

    def cancel(self, order_id: str) -> Any:
        self.calls.append(("cancel", {"order_id": order_id}))
        return {"success": True}

    def get_collateral_balance(self) -> Any:
        self.calls.append(("get_collateral_balance", {}))
        if self.raise_on_balance is not None:
            raise self.raise_on_balance
        return self.balance_resp


def _resolver(mapping: dict[tuple[str, str], str | None]):
    async def resolve(slug: str, outcome: str) -> str | None:
        return mapping.get((slug, outcome))
    return resolve


_TOKEN_MAP = {("fed-cuts-june-2026", "yes"): "tok-yes-1"}


def _client(clob: FakeClob, *, redeemer=None) -> PolymarketTradingClient:
    return PolymarketTradingClient(
        clob=clob, token_resolver=_resolver(_TOKEN_MAP), redeemer=redeemer,
    )


# ── place_polymarket_limit ──────────────────────────────────────────────────


class TestPlaceLimit:
    async def test_matched_order_returns_filled(self):
        clob = FakeClob()
        clob.place_resp = {"success": True, "orderID": "0xabc", "status": "matched"}
        out = await _client(clob).place_polymarket_limit(
            market_slug="fed-cuts-june-2026", outcome="yes",
            shares=125, max_price=0.40, client_order_id="c1",
        )
        assert isinstance(out, PolymarketOrderResult)
        assert out.status == "filled"
        assert out.filled_shares == 125
        assert out.avg_fill_price == 0.40
        assert out.order_id == "0xabc"
        assert out.token_id == "tok-yes-1"
        # The resolved token id and shares were passed to the SDK adapter.
        place = next(c for c in clob.calls if c[0] == "place_limit_buy")
        assert place[1] == {"token_id": "tok-yes-1", "price": 0.40, "size": 125.0}

    async def test_live_order_returns_resting(self):
        clob = FakeClob()
        clob.place_resp = {"success": True, "orderID": "0xdef", "status": "live"}
        out = await _client(clob).place_polymarket_limit(
            market_slug="fed-cuts-june-2026", outcome="yes",
            shares=10, max_price=0.40, client_order_id="c1",
        )
        assert out.status == "resting"
        assert out.filled_shares == 0
        assert out.avg_fill_price == 0.0

    async def test_unresolvable_token_raises_entry_rejected(self):
        clob = FakeClob()
        with pytest.raises(OrderPlacementError) as exc:
            await _client(clob).place_polymarket_limit(
                market_slug="unknown-market", outcome="yes",
                shares=10, max_price=0.40, client_order_id="c1",
            )
        assert exc.value.kind == "entry_rejected"
        # No SDK call should have been attempted.
        assert not clob.calls

    async def test_rejected_response_raises(self):
        clob = FakeClob()
        clob.place_resp = {"success": False, "errorMsg": "not enough balance"}
        with pytest.raises(OrderPlacementError) as exc:
            await _client(clob).place_polymarket_limit(
                market_slug="fed-cuts-june-2026", outcome="yes",
                shares=10, max_price=0.40, client_order_id="c1",
            )
        assert exc.value.kind == "entry_rejected"

    async def test_sdk_exception_wrapped_transient(self):
        clob = FakeClob()
        clob.raise_on_place = RuntimeError("connection reset")
        with pytest.raises(OrderPlacementError) as exc:
            await _client(clob).place_polymarket_limit(
                market_slug="fed-cuts-june-2026", outcome="yes",
                shares=10, max_price=0.40, client_order_id="c1",
            )
        assert exc.value.kind == "transient"


# ── get_market_price ────────────────────────────────────────────────────────


class TestGetPrice:
    async def test_returns_parsed_price(self):
        clob = FakeClob()
        clob.price_resp = {"price": "0.42"}
        px = await _client(clob).get_market_price("fed-cuts-june-2026", "yes")
        assert px == pytest.approx(0.42)

    async def test_unresolvable_returns_zero(self):
        clob = FakeClob()
        px = await _client(clob).get_market_price("unknown-market", "yes")
        assert px == 0.0

    async def test_sdk_error_returns_zero(self):
        clob = FakeClob()

        def boom(token_id, side):
            raise RuntimeError("down")
        clob.get_price = boom  # type: ignore[method-assign]
        px = await _client(clob).get_market_price("fed-cuts-june-2026", "yes")
        assert px == 0.0


# ── cancel + redeem ─────────────────────────────────────────────────────────


class TestCancelRedeem:
    async def test_cancel_calls_sdk(self):
        clob = FakeClob()
        await _client(clob).cancel_order("0xabc")
        assert ("cancel", {"order_id": "0xabc"}) in clob.calls

    async def test_cancel_swallows_errors(self):
        clob = FakeClob()

        def boom(order_id):
            raise RuntimeError("already filled")
        clob.cancel = boom  # type: ignore[method-assign]
        # Must not raise.
        await _client(clob).cancel_order("0xabc")

    async def test_redeem_without_redeemer_raises_not_implemented(self):
        clob = FakeClob()
        with pytest.raises(NotImplementedError):
            await _client(clob).redeem_resolved("0xcond")

    async def test_redeem_delegates_to_injected_redeemer(self):
        clob = FakeClob()
        seen: list[str] = []

        async def redeemer(cond: str) -> dict:
            seen.append(cond)
            return {"redeemed": True, "condition_id": cond}
        out = await _client(clob, redeemer=redeemer).redeem_resolved("0xcond")
        assert out == {"redeemed": True, "condition_id": "0xcond"}
        assert seen == ["0xcond"]


# ── pure parsing helpers ────────────────────────────────────────────────────


class TestParsers:
    def test_parse_price_dict(self):
        assert _parse_price({"price": "0.33"}) == pytest.approx(0.33)

    def test_parse_price_scalar(self):
        assert _parse_price(0.5) == 0.5
        assert _parse_price("0.5") == 0.5

    def test_parse_price_garbage_is_zero(self):
        assert _parse_price({"nope": 1}) == 0.0
        assert _parse_price(None) == 0.0

    def test_parse_post_order_non_dict_raises(self):
        with pytest.raises(OrderPlacementError):
            _parse_post_order_response(
                "boom", market_slug="m", outcome="yes",
                token_id="t", shares=5, max_price=0.4,
            )

    def test_parse_post_order_cancelled_status(self):
        out = _parse_post_order_response(
            {"success": True, "orderID": "x", "status": "canceled"},
            market_slug="m", outcome="no", token_id="t",
            shares=5, max_price=0.4,
        )
        assert out.status == "cancelled"
        assert out.outcome == "no"


# ── collateral balance (pUSD, V2 / audit H3) ─────────────────────────────────
class TestParseBalance:
    def test_base_units_to_usd(self):
        assert _parse_balance({"balance": "58960000"}) == pytest.approx(58.96)

    def test_scalar_base_units(self):
        assert _parse_balance(1_000_000) == pytest.approx(1.0)

    def test_garbage_is_zero(self):
        assert _parse_balance({"nope": 1}) == 0.0
        assert _parse_balance(None) == 0.0


class TestGetCollateralBalance:
    async def test_reads_and_parses(self):
        clob = FakeClob()
        bal = await _client(clob).get_collateral_balance()
        assert bal == pytest.approx(58.96)
        assert any(c[0] == "get_collateral_balance" for c in clob.calls)

    async def test_error_fails_closed_to_zero(self):
        clob = FakeClob()
        clob.raise_on_balance = RuntimeError("rpc down")
        bal = await _client(clob).get_collateral_balance()
        assert bal == 0.0

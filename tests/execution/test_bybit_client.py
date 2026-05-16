"""Tests for thabrew.execution.bybit_client. Sync CCXT mocked entirely."""

from __future__ import annotations

from typing import Any

import pytest

from thabrew.execution.bybit_client import (
    BybitTradingClient,
    _to_ccxt_symbol,
)
from thabrew.storage.schemas import (
    Balance,
    ExchangePosition,
    OrderPlacementError,
    OrderResult,
)


class FakeExchange:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self.balance_resp: dict[str, Any] = {"USDT": {"total": 1000, "free": 900, "used": 100}}
        self.positions_resp: list[dict[str, Any]] = []
        self.create_order_resp: dict[str, Any] = {}
        self.create_order_raises: Exception | None = None
        self.cancel_raises: Exception | None = None
        self.set_leverage_raises: Exception | None = None
        self.closed = False

    def fetch_balance(self, params=None):
        self.calls.append(("fetch_balance", (params,), {}))
        return self.balance_resp

    def fetch_positions(self, symbols=None, params=None):
        self.calls.append(("fetch_positions", (symbols, params), {}))
        return self.positions_resp

    def create_order(self, symbol, type, side, amount, price=None, params=None):
        self.calls.append(("create_order", (symbol, type, side, amount, price, params), {}))
        if self.create_order_raises is not None:
            raise self.create_order_raises
        return self.create_order_resp or {
            "id": "btb-1", "filled": amount, "average": 50000.0, "price": 50000.0,
            "info": {"stopOrderId": "btb-1-sl", "tpOrderId": "btb-1-tp"},
        }

    def cancel_order(self, id, symbol=None, params=None):
        self.calls.append(("cancel_order", (id, symbol, params), {}))
        if self.cancel_raises is not None:
            raise self.cancel_raises
        return {"id": id}

    def set_leverage(self, leverage, symbol=None, params=None):
        self.calls.append(("set_leverage", (leverage, symbol, params), {}))
        if self.set_leverage_raises is not None:
            raise self.set_leverage_raises
        return {"ok": True}

    def close(self):
        self.closed = True


@pytest.fixture
def fake_exchange() -> FakeExchange:
    return FakeExchange()


@pytest.fixture
def client(fake_exchange: FakeExchange) -> BybitTradingClient:
    return BybitTradingClient(exchange=fake_exchange)


# ── Symbol conversion ───────────────────────────────────────────────────────


class TestSymbolConversion:
    def test_btcusdt(self):
        assert _to_ccxt_symbol("BTCUSDT") == "BTC/USDT:USDT"

    def test_rejects_non_usdt(self):
        with pytest.raises(ValueError, match="ending in USDT"):
            _to_ccxt_symbol("BTCUSDC")


# ── Balance / positions ─────────────────────────────────────────────────────


class TestBalance:
    async def test_balance(self, client, fake_exchange):
        bal = await client.get_balance()
        assert isinstance(bal, Balance)
        assert bal.equity == 1000
        assert bal.available == 900
        assert bal.used_margin == 100


class TestPositions:
    async def test_long_and_short_positions(self, client, fake_exchange):
        fake_exchange.positions_resp = [
            {"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 0.5,
             "entryPrice": 50000, "unrealizedPnl": 100, "leverage": 5},
            {"symbol": "ETH/USDT:USDT", "side": "short", "contracts": 2.0,
             "entryPrice": 3000, "unrealizedPnl": -20, "leverage": 3},
            # Zero-size filtered out.
            {"symbol": "SOL/USDT:USDT", "side": "long", "contracts": 0,
             "entryPrice": 150},
        ]
        out = await client.get_positions()
        assert len(out) == 2
        assert out[0].symbol == "BTCUSDT" and out[0].side == "long"
        assert out[1].symbol == "ETHUSDT" and out[1].side == "short"
        assert all(isinstance(p, ExchangePosition) for p in out)


# ── place_market_with_brackets ──────────────────────────────────────────────


class TestPlaceMarketWithBrackets:
    async def test_long_with_brackets_success(self, client, fake_exchange):
        result = await client.place_market_with_brackets(
            symbol="BTCUSDT", side="long", quantity=0.05, leverage=5.0,
            stop_price=49000.0, tp_price=52000.0, client_order_id="c1",
        )
        assert isinstance(result, OrderResult)
        assert result.entry_order_id == "btb-1"
        assert result.stop_order_id == "btb-1-sl"
        assert result.tp_order_id == "btb-1-tp"
        assert result.filled_quantity == 0.05
        assert result.avg_fill_price == 50000.0
        # Single create_order call with both stopLoss and takeProfit attached.
        ords = [c for c in fake_exchange.calls if c[0] == "create_order"]
        assert len(ords) == 1
        _, args, _ = ords[0]
        sym, type_, side, _amount, _price, params = args
        assert sym == "BTC/USDT:USDT"
        assert type_ == "market"
        assert side == "buy"
        assert params["stopLoss"] == "49000.0"
        assert params["takeProfit"] == "52000.0"
        assert params["category"] == "linear"

    async def test_short_with_brackets(self, client, fake_exchange):
        result = await client.place_market_with_brackets(
            symbol="ETHUSDT", side="short", quantity=0.5, leverage=3.0,
            stop_price=3100.0, tp_price=2800.0, client_order_id="c1",
        )
        assert result.side == "short"
        ords = [c for c in fake_exchange.calls if c[0] == "create_order"]
        _, args, _ = ords[0]
        assert args[2] == "sell"  # short → sell side

    async def test_create_order_failure_classified(self, client, fake_exchange):
        fake_exchange.create_order_raises = Exception("insufficient balance")
        with pytest.raises(OrderPlacementError) as exc:
            await client.place_market_with_brackets(
                symbol="BTCUSDT", side="long", quantity=0.05, leverage=5.0,
                stop_price=49000.0, tp_price=52000.0, client_order_id="c1",
            )
        assert exc.value.kind == "insufficient_margin"

    async def test_rate_limit_classification(self, client, fake_exchange):
        fake_exchange.create_order_raises = Exception("Rate limit exceeded")
        with pytest.raises(OrderPlacementError) as exc:
            await client.place_market_with_brackets(
                symbol="BTCUSDT", side="long", quantity=0.05, leverage=5.0,
                stop_price=49000.0, tp_price=52000.0, client_order_id="c1",
            )
        assert exc.value.kind == "rate_limited"

    async def test_set_leverage_idempotent_not_modified_ignored(self, client, fake_exchange):
        fake_exchange.set_leverage_raises = Exception("leverage not modified")
        # Should NOT raise — Bybit's "same leverage" error is benign.
        result = await client.place_market_with_brackets(
            symbol="BTCUSDT", side="long", quantity=0.05, leverage=5.0,
            stop_price=49000.0, tp_price=52000.0, client_order_id="c1",
        )
        assert isinstance(result, OrderResult)

    async def test_set_leverage_real_failure_raises(self, client, fake_exchange):
        fake_exchange.set_leverage_raises = Exception("auth failed")
        with pytest.raises(OrderPlacementError) as exc:
            await client.place_market_with_brackets(
                symbol="BTCUSDT", side="long", quantity=0.05, leverage=5.0,
                stop_price=49000.0, tp_price=52000.0, client_order_id="c1",
            )
        assert exc.value.kind == "transient"

    async def test_invalid_side_raises(self, client):
        with pytest.raises(ValueError, match="invalid side"):
            await client.place_market_with_brackets(
                symbol="BTCUSDT", side="diagonal", quantity=0.05, leverage=1.0,  # type: ignore[arg-type]
                stop_price=49000.0, tp_price=52000.0, client_order_id="c1",
            )

    async def test_no_avg_fill_price_treated_as_transient(self, client, fake_exchange):
        fake_exchange.create_order_resp = {
            "id": "btb-1", "filled": 0.05, "average": 0, "price": 0,
            "info": {},
        }
        with pytest.raises(OrderPlacementError) as exc:
            await client.place_market_with_brackets(
                symbol="BTCUSDT", side="long", quantity=0.05, leverage=5.0,
                stop_price=49000.0, tp_price=52000.0, client_order_id="c1",
            )
        assert exc.value.kind == "transient"


# ── Cancel / close ──────────────────────────────────────────────────────────


class TestCancelClose:
    async def test_cancel_requires_symbol(self, client):
        with pytest.raises(ValueError, match="requires symbol"):
            await client.cancel_order("abc")

    async def test_cancel_already_cancelled_is_success(self, client, fake_exchange):
        fake_exchange.cancel_raises = Exception("Order already cancelled")
        # Should not raise.
        await client.cancel_order("abc", symbol="BTCUSDT")

    async def test_cancel_other_error_propagates(self, client, fake_exchange):
        fake_exchange.cancel_raises = Exception("auth failed")
        with pytest.raises(OrderPlacementError):
            await client.cancel_order("abc", symbol="BTCUSDT")

    async def test_close_position_uses_reduce_only_market(self, client, fake_exchange):
        fake_exchange.positions_resp = [{
            "symbol": "BTC/USDT:USDT", "side": "long", "contracts": 0.05,
            "entryPrice": 50000, "unrealizedPnl": 0, "leverage": 5,
        }]
        fake_exchange.create_order_resp = {
            "id": "btb-close", "filled": 0.05, "average": 51000.0, "info": {},
        }
        result = await client.close_position("BTCUSDT")
        assert result.entry_order_id == "btb-close"
        assert result.side == "long"  # closed a long
        # The closing order itself was a SELL with reduceOnly=True.
        ords = [c for c in fake_exchange.calls if c[0] == "create_order"]
        assert ords[0][1][2] == "sell"
        assert ords[0][1][5]["reduceOnly"] is True

    async def test_close_when_no_position_raises(self, client, fake_exchange):
        fake_exchange.positions_resp = []
        with pytest.raises(OrderPlacementError, match="no open position"):
            await client.close_position("BTCUSDT")

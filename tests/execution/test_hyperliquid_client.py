"""Tests for thabrew.execution.hyperliquid_client.

The SDK is mocked entirely — we drive the client by controlling the
responses of `Exchange.update_leverage`, `market_open`, `order`,
`market_close`, and `Info.user_state`.
"""

from __future__ import annotations

from typing import Any

import pytest

from thabrew.execution.hyperliquid_client import (
    HyperliquidTradingClient,
    _round_hl_price,
    _round_hl_size,
)
from thabrew.storage.schemas import (
    Balance,
    ExchangePosition,
    OrderPlacementError,
    OrderResult,
)

# ────────────────────────────────────────────────────────────────────────────
# Fakes
# ────────────────────────────────────────────────────────────────────────────


class FakeExchange:
    """Records calls; returns configurable responses."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self.update_leverage_resp: dict[str, Any] = {"status": "ok"}
        # Each method has a queue of responses; a single dict means same every time.
        self.market_open_resp: dict[str, Any] | None = None
        self.market_close_resp: dict[str, Any] | None = None
        self.order_resps: list[dict[str, Any]] = []   # for trigger placements
        self.cancel_resp: dict[str, Any] = {"status": "ok"}
        self.raise_on_market_open: Exception | None = None

    def update_leverage(self, leverage, name, is_cross=True):
        self.calls.append(("update_leverage", (leverage, name, is_cross), {}))
        return self.update_leverage_resp

    def market_open(self, name, is_buy, sz, px=None, slippage=0.01, cloid=None, builder=None):
        self.calls.append(("market_open", (name, is_buy, sz, px, slippage, cloid, builder), {}))
        if self.raise_on_market_open is not None:
            raise self.raise_on_market_open
        return self.market_open_resp or _ok_entry_resp(oid=1001, sz=sz, px=100.0)

    def market_close(self, coin, sz=None, px=None, slippage=0.01, cloid=None, builder=None):
        self.calls.append(("market_close", (coin, sz, px, slippage, cloid, builder), {}))
        return self.market_close_resp or _ok_entry_resp(oid=9999, sz=sz or 0.0, px=100.0)

    def order(self, name, is_buy, sz, limit_px, order_type, reduce_only=False, cloid=None, builder=None):
        self.calls.append(
            ("order", (name, is_buy, sz, limit_px, order_type, reduce_only, cloid, builder), {}),
        )
        if not self.order_resps:
            return _ok_resting_resp(oid=2001)
        return self.order_resps.pop(0)

    def cancel(self, name, oid):
        self.calls.append(("cancel", (name, oid), {}))
        return self.cancel_resp


class FakeInfo:
    def __init__(self) -> None:
        self.user_state_response: dict[str, Any] = {}
        # Real-world HL szDecimals for the assets the tests exercise.
        # BTC=5, ETH=4, SOL=2 mirror live mainnet values.
        self.meta_response: dict[str, Any] = {
            "universe": [
                {"name": "BTC", "szDecimals": 5},
                {"name": "ETH", "szDecimals": 4},
                {"name": "SOL", "szDecimals": 2},
                {"name": "HYPE", "szDecimals": 2},
            ]
        }

        self.user_fills_response: list[dict[str, Any]] = []

    def user_state(self, address, dex=""):
        return self.user_state_response

    def all_mids(self, dex=""):
        return {}

    def meta(self, dex=""):
        return self.meta_response

    def user_fills(self, address):
        return self.user_fills_response


def _ok_entry_resp(oid: int, sz: float, px: float) -> dict[str, Any]:
    return {
        "status": "ok",
        "response": {
            "type": "order",
            "data": {"statuses": [{"filled": {"oid": oid, "totalSz": str(sz), "avgPx": str(px)}}]},
        },
    }


def _ok_resting_resp(oid: int) -> dict[str, Any]:
    return {
        "status": "ok",
        "response": {
            "type": "order",
            "data": {"statuses": [{"resting": {"oid": oid}}]},
        },
    }


def _err_resp(message: str) -> dict[str, Any]:
    return {"status": "err", "response": message}


def _per_leg_err_resp(message: str) -> dict[str, Any]:
    return {
        "status": "ok",
        "response": {
            "type": "order",
            "data": {"statuses": [{"error": message}]},
        },
    }


@pytest.fixture
def fake_exchange() -> FakeExchange:
    return FakeExchange()


@pytest.fixture
def fake_info() -> FakeInfo:
    return FakeInfo()


class TestRoundHlPrice:
    """Hyperliquid's 5-significant-figure rule (per HL docs)."""

    def test_btc_at_80k_rounds_to_integer(self):
        # 79210.89 has 7 sig figs → must round to 5 → 79211 (integer-equiv).
        assert _round_hl_price(79210.89) == 79211.0
        assert _round_hl_price(80811.11) == 80811.0
        assert _round_hl_price(80011.0) == 80011.0  # already 5 sig figs

    def test_eth_at_3k_keeps_one_decimal(self):
        # 3000.49 has 6 sig figs → round to 5 → 3000.5.
        assert _round_hl_price(3000.49) == 3000.5
        assert _round_hl_price(3500.0) == 3500.0

    def test_sub_dollar_token(self):
        # 0.123456 → 5 sig figs → 0.12346.
        assert _round_hl_price(0.123456) == pytest.approx(0.12346)

    def test_zero_and_negative_unchanged(self):
        assert _round_hl_price(0) == 0
        assert _round_hl_price(-100.0) == -100.0


class TestRoundHlSize:
    """HL rejects sizes carrying more decimals than the asset's szDecimals;
    the SDK's float_to_wire raises before the order is even sent. We round
    DOWN so the notional never exceeds the risk-sized amount."""

    def test_overprecise_size_rounds_down(self):
        # The exact value that failed live: HYPE qty at szDecimals=2.
        assert _round_hl_size(0.482948023569224, 2) == 0.48
        # SOL qty at szDecimals=2.
        assert _round_hl_size(2.7257109402742987, 2) == 2.72

    def test_rounds_down_never_up(self):
        # 0.489 at 2 decimals floors to 0.48, NOT 0.49 — never over-size.
        assert _round_hl_size(0.489, 2) == 0.48

    def test_result_is_wire_clean(self):
        # Output must be representable in <=8 decimals (float_to_wire's bar).
        v = _round_hl_size(2.7257109402742987, 2)
        assert abs(float(f"{v:.8f}") - v) < 1e-12

    def test_zero_szdecimals_floors_to_integer(self):
        assert _round_hl_size(3.99, 0) == 3.0

    def test_already_clean_unchanged(self):
        assert _round_hl_size(0.05, 5) == 0.05
        assert _round_hl_size(0.5, 4) == 0.5

    def test_nonpositive_or_negative_szdecimals_passthrough(self):
        assert _round_hl_size(0.0, 2) == 0.0
        assert _round_hl_size(-1.0, 2) == -1.0
        assert _round_hl_size(0.123, -1) == 0.123


@pytest.fixture
def client(fake_exchange: FakeExchange, fake_info: FakeInfo) -> HyperliquidTradingClient:
    return HyperliquidTradingClient(
        account_address="0xtest",
        exchange=fake_exchange,
        info=fake_info,
    )


# ────────────────────────────────────────────────────────────────────────────
# Balance / positions
# ────────────────────────────────────────────────────────────────────────────


class TestBalance:
    async def test_balance_from_user_state(self, client, fake_info):
        fake_info.user_state_response = {
            "marginSummary": {"accountValue": "1234.56", "totalMarginUsed": "200"},
            "crossMarginSummary": {"totalRawUsd": "1034.56"},
        }
        bal = await client.get_balance()
        assert isinstance(bal, Balance)
        assert bal.equity == pytest.approx(1234.56)
        assert bal.available == pytest.approx(1034.56)
        assert bal.used_margin == pytest.approx(200.0)


class TestPositions:
    async def test_empty_positions(self, client, fake_info):
        fake_info.user_state_response = {"assetPositions": []}
        assert await client.get_positions() == []

    async def test_long_and_short_positions(self, client, fake_info):
        fake_info.user_state_response = {
            "assetPositions": [
                {"position": {
                    "coin": "BTC", "szi": "0.5", "entryPx": "50000",
                    "unrealizedPnl": "100", "leverage": {"value": 5},
                }},
                {"position": {
                    "coin": "ETH", "szi": "-2.0", "entryPx": "3000",
                    "unrealizedPnl": "-20", "leverage": {"value": 3},
                }},
                # Zero-size entry should be filtered out
                {"position": {
                    "coin": "SOL", "szi": "0", "entryPx": "150",
                    "unrealizedPnl": "0", "leverage": {"value": 1},
                }},
            ]
        }
        out = await client.get_positions()
        assert len(out) == 2
        assert out[0].symbol == "BTC" and out[0].side == "long" and out[0].quantity == 0.5
        assert out[1].symbol == "ETH" and out[1].side == "short" and out[1].quantity == 2.0
        assert all(isinstance(p, ExchangePosition) for p in out)


# ────────────────────────────────────────────────────────────────────────────
# get_last_close — reconstruct a venue-side close from fill history
# ────────────────────────────────────────────────────────────────────────────


class TestGetLastClose:
    async def test_reconstructs_latest_close_burst(self, client, fake_info):
        # The real SUI shape: one close split into two fills at the same time,
        # plus the older open fill that must be ignored.
        fake_info.user_fills_response = [
            {"coin": "SUI", "dir": "Close Long", "px": "1.0602", "sz": "5.9",
             "closedPnl": "-0.3009", "fee": "0.0027", "time": 1779475557735},
            {"coin": "SUI", "dir": "Close Long", "px": "1.0604", "sz": "18.0",
             "closedPnl": "-0.9144", "fee": "0.0082", "time": 1779475557735},
            {"coin": "SUI", "dir": "Open Long", "px": "1.1112", "sz": "23.9",
             "closedPnl": "0.0", "fee": "0.0114", "time": 1779376578645},
        ]
        out = await client.get_last_close("SUI")
        assert out is not None
        assert out.symbol == "SUI"
        assert out.quantity == pytest.approx(23.9)
        # Size-weighted exit price across the two close fills.
        assert out.exit_price == pytest.approx((5.9 * 1.0602 + 18.0 * 1.0604) / 23.9)
        assert out.realized_pnl == pytest.approx(-1.2153)

    async def test_returns_none_when_no_close_fill(self, client, fake_info):
        fake_info.user_fills_response = [
            {"coin": "SUI", "dir": "Open Long", "px": "1.1", "sz": "10",
             "closedPnl": "0.0", "fee": "0.0", "time": 1},
        ]
        assert await client.get_last_close("SUI") is None

    async def test_ignores_other_symbols(self, client, fake_info):
        fake_info.user_fills_response = [
            {"coin": "BTC", "dir": "Close Short", "px": "70000", "sz": "0.001",
             "closedPnl": "5.0", "fee": "0.01", "time": 2},
        ]
        assert await client.get_last_close("SUI") is None


# ────────────────────────────────────────────────────────────────────────────
# place_market_with_brackets — happy paths
# ────────────────────────────────────────────────────────────────────────────


class TestPlaceMarketWithBrackets:
    async def test_long_with_brackets_success(self, client, fake_exchange):
        fake_exchange.market_open_resp = _ok_entry_resp(oid=1001, sz=0.05, px=50000.0)
        fake_exchange.order_resps = [
            _ok_resting_resp(oid=2001),  # stop
            _ok_resting_resp(oid=2002),  # tp
        ]
        result = await client.place_market_with_brackets(
            symbol="BTC", side="long", quantity=0.05, leverage=5.0,
            stop_price=49000.0, tp_price=52000.0, client_order_id="c1",
        )
        assert isinstance(result, OrderResult)
        assert result.entry_order_id == "1001"
        assert result.stop_order_id == "2001"
        assert result.tp_order_id == "2002"
        assert result.filled_quantity == 0.05
        assert result.avg_fill_price == 50000.0
        assert result.leverage == 5.0
        # update_leverage was called first with int(floor(leverage))=5 and
        # is_cross=False (ISOLATED margin per CLAUDE.md rule 11).
        first = fake_exchange.calls[0]
        assert first[0] == "update_leverage"
        assert first[1] == (5, "BTC", False)
        # Stop trigger goes as a sell (opposite of long).
        stop_call = next(c for c in fake_exchange.calls if c[0] == "order")
        _sym, is_buy, _sz, _limit_px, order_type, reduce_only, *_ = stop_call[1]
        assert is_buy is False
        assert reduce_only is True
        assert order_type["trigger"]["triggerPx"] == 49000.0
        assert order_type["trigger"]["tpsl"] == "sl"
        assert order_type["trigger"]["isMarket"] is True

    async def test_short_with_brackets_success(self, client, fake_exchange):
        fake_exchange.market_open_resp = _ok_entry_resp(oid=1001, sz=0.5, px=3000.0)
        fake_exchange.order_resps = [
            _ok_resting_resp(oid=2001),
            _ok_resting_resp(oid=2002),
        ]
        result = await client.place_market_with_brackets(
            symbol="ETH", side="short", quantity=0.5, leverage=3.0,
            stop_price=3100.0, tp_price=2800.0, client_order_id="c1",
        )
        # Stop+TP both placed.
        assert result.stop_order_id == "2001"
        assert result.tp_order_id == "2002"
        # Triggers go as a BUY (opposite of short).
        stop_call = next(c for c in fake_exchange.calls if c[0] == "order")
        _, is_buy, *_ = stop_call[1]
        assert is_buy is True

    async def test_leverage_floored(self, client, fake_exchange):
        """Leverage must FLOOR (never overshoot the risk-manager-emitted cap)."""
        fake_exchange.market_open_resp = _ok_entry_resp(oid=1, sz=0.01, px=50000.0)
        fake_exchange.order_resps = [_ok_resting_resp(2), _ok_resting_resp(3)]
        await client.place_market_with_brackets(
            symbol="BTC", side="long", quantity=0.01, leverage=4.6,
            stop_price=49000.0, tp_price=52000.0, client_order_id="c1",
        )
        first = fake_exchange.calls[0]
        assert first[1][0] == 4  # 4.6 → floor → 4 (defensive; risk mgr caps already)

    async def test_invalid_side_raises(self, client):
        with pytest.raises(ValueError, match="invalid side"):
            await client.place_market_with_brackets(
                symbol="BTC", side="sideways", quantity=0.01, leverage=1.0,  # type: ignore[arg-type]
                stop_price=49000.0, tp_price=52000.0, client_order_id="c1",
            )

    async def test_overprecise_size_is_rounded_before_market_open(
        self, client, fake_exchange,
    ):
        """Regression: the live maiden-trade blocker. The risk manager
        emitted qty=0.482948023569224 for HYPE (szDecimals=2); HL's
        float_to_wire raised before. The client must round to 0.48 and
        pass THAT to market_open."""
        fake_exchange.market_open_resp = _ok_entry_resp(oid=1, sz=0.48, px=60.0)
        fake_exchange.order_resps = [_ok_resting_resp(2), _ok_resting_resp(3)]
        await client.place_market_with_brackets(
            symbol="HYPE", side="long", quantity=0.482948023569224,
            leverage=1.0, stop_price=55.57, tp_price=65.56, client_order_id="c1",
        )
        mo = next(c for c in fake_exchange.calls if c[0] == "market_open")
        _name, _is_buy, sz, *_ = mo[1]
        assert sz == 0.48, f"market_open got un-rounded size {sz!r}"

    async def test_size_rounding_to_zero_rejects(self, client, fake_exchange):
        """A position too small to express at the asset's precision must
        reject loudly, not send a 0-size order."""
        # SOL szDecimals=2; 0.004 floors to 0.00.
        with pytest.raises(OrderPlacementError) as exc:
            await client.place_market_with_brackets(
                symbol="SOL", side="long", quantity=0.004, leverage=1.0,
                stop_price=80.0, tp_price=90.0, client_order_id="c1",
            )
        assert exc.value.kind == "entry_rejected"
        # No order should have been attempted.
        assert not any(c[0] == "market_open" for c in fake_exchange.calls)

    async def test_isolated_verification_pass_when_venue_reports_isolated(
        self, client, fake_exchange, fake_info,
    ):
        """Happy path: HL reports leverage.type=isolated post-fill → no raise."""
        fake_exchange.market_open_resp = _ok_entry_resp(oid=1001, sz=0.01, px=50000.0)
        fake_exchange.order_resps = [_ok_resting_resp(2001), _ok_resting_resp(2002)]
        fake_info.user_state_response = {
            "assetPositions": [
                {"position": {
                    "coin": "BTC", "szi": "0.01", "entryPx": "50000",
                    "leverage": {"type": "isolated", "value": 5},
                }},
            ],
        }
        result = await client.place_market_with_brackets(
            symbol="BTC", side="long", quantity=0.01, leverage=5.0,
            stop_price=49000.0, tp_price=52000.0, client_order_id="c1",
        )
        assert result.entry_order_id == "1001"

    async def test_isolated_verification_closes_on_cross_margin(
        self, client, fake_exchange, fake_info,
    ):
        """Critical safety: if HL reports leverage.type=cross post-fill,
        we MUST close the position immediately and raise. Cross margin is
        refused on every venue per CLAUDE.md rule 11."""
        fake_exchange.market_open_resp = _ok_entry_resp(oid=1001, sz=0.01, px=50000.0)
        fake_exchange.order_resps = [_ok_resting_resp(2001), _ok_resting_resp(2002)]
        fake_info.user_state_response = {
            "assetPositions": [
                {"position": {
                    "coin": "BTC", "szi": "0.01", "entryPx": "50000",
                    # Venue ignored our is_cross=False request — must catch.
                    "leverage": {"type": "cross", "value": 5},
                }},
            ],
        }
        with pytest.raises(OrderPlacementError) as exc:
            await client.place_market_with_brackets(
                symbol="BTC", side="long", quantity=0.01, leverage=5.0,
                stop_price=49000.0, tp_price=52000.0, client_order_id="c1",
            )
        assert exc.value.kind == "cross_margin_detected"
        # Position must have been closed defensively.
        close_calls = [c for c in fake_exchange.calls if c[0] == "market_close"]
        assert len(close_calls) >= 1, "must close cross-margin position immediately"


# ────────────────────────────────────────────────────────────────────────────
# Dust / margin-starved fill guard
# ────────────────────────────────────────────────────────────────────────────


class TestDustFillGuard:
    """A near-empty margin account can partially fill far below the intended
    size. With a min-notional floor set, such a dust fill is closed and
    rejected rather than bracketed and kept."""

    def _client(self, fake_exchange, fake_info, floor):
        return HyperliquidTradingClient(
            account_address="0xtest", exchange=fake_exchange, info=fake_info,
            min_order_notional_usd=floor,
        )

    async def test_dust_fill_closed_and_rejected(self, fake_exchange, fake_info):
        c = self._client(fake_exchange, fake_info, floor=5.0)
        # Filled 0.01 SOL @ $100 = $1 notional, below the $5 floor.
        fake_exchange.market_open_resp = _ok_entry_resp(oid=1001, sz=0.01, px=100.0)
        with pytest.raises(OrderPlacementError) as exc:
            await c.place_market_with_brackets(
                symbol="SOL", side="long", quantity=5.0, leverage=2.0,
                stop_price=95.0, tp_price=110.0, client_order_id="c1",
            )
        assert exc.value.kind == "entry_rejected"
        # Dust was closed; no stop/tp triggers were ever placed.
        assert any(call[0] == "market_close" for call in fake_exchange.calls)
        assert not any(call[0] == "order" for call in fake_exchange.calls)

    async def test_normal_fill_above_floor_not_rejected(
        self, fake_exchange, fake_info,
    ):
        c = self._client(fake_exchange, fake_info, floor=5.0)
        # 0.05 BTC @ $50k = $2,500 — well above the floor; places normally.
        fake_exchange.market_open_resp = _ok_entry_resp(oid=1001, sz=0.05, px=50000.0)
        fake_exchange.order_resps = [_ok_resting_resp(2001), _ok_resting_resp(2002)]
        result = await c.place_market_with_brackets(
            symbol="BTC", side="long", quantity=0.05, leverage=5.0,
            stop_price=49000.0, tp_price=52000.0, client_order_id="c1",
        )
        assert result.filled_quantity == 0.05
        assert result.stop_order_id == "2001"
        assert not any(call[0] == "market_close" for call in fake_exchange.calls)

    async def test_floor_zero_disables_guard(self, fake_exchange, fake_info):
        # Default floor 0 → dust is NOT rejected (legacy behaviour preserved).
        c = self._client(fake_exchange, fake_info, floor=0.0)
        fake_exchange.market_open_resp = _ok_entry_resp(oid=1001, sz=0.01, px=100.0)
        fake_exchange.order_resps = [_ok_resting_resp(2001), _ok_resting_resp(2002)]
        result = await c.place_market_with_brackets(
            symbol="SOL", side="long", quantity=0.01, leverage=2.0,
            stop_price=95.0, tp_price=110.0, client_order_id="c1",
        )
        assert result.filled_quantity == 0.01  # kept, not rejected


# ────────────────────────────────────────────────────────────────────────────
# place_market_with_brackets — failure paths (the most important code path)
# ────────────────────────────────────────────────────────────────────────────


class TestBracketFailures:
    async def test_entry_rejected_raises(self, client, fake_exchange):
        fake_exchange.market_open_resp = _err_resp("insufficient margin")
        with pytest.raises(OrderPlacementError) as exc:
            await client.place_market_with_brackets(
                symbol="BTC", side="long", quantity=0.05, leverage=5.0,
                stop_price=49000.0, tp_price=52000.0, client_order_id="c1",
            )
        assert exc.value.kind == "entry_rejected"
        assert "insufficient margin" in str(exc.value)

    async def test_stop_attach_fail_triggers_market_close(self, client, fake_exchange):
        """The critical-rule test from docs/03-risk-rules.md."""
        fake_exchange.market_open_resp = _ok_entry_resp(oid=1001, sz=0.05, px=50000.0)
        fake_exchange.order_resps = [_per_leg_err_resp("trigger rejected")]
        with pytest.raises(OrderPlacementError) as exc:
            await client.place_market_with_brackets(
                symbol="BTC", side="long", quantity=0.05, leverage=5.0,
                stop_price=49000.0, tp_price=52000.0, client_order_id="c1",
            )
        assert exc.value.kind == "stop_attachment_failed"
        # market_close MUST have been called to flatten the entry.
        close_calls = [c for c in fake_exchange.calls if c[0] == "market_close"]
        assert len(close_calls) == 1
        assert close_calls[0][1][0] == "BTC"

    async def test_tp_attach_fail_is_nonfatal(self, client, fake_exchange):
        """If only TP fails, entry+stop is still safe — return the result."""
        fake_exchange.market_open_resp = _ok_entry_resp(oid=1001, sz=0.05, px=50000.0)
        fake_exchange.order_resps = [
            _ok_resting_resp(oid=2001),                # stop OK
            _per_leg_err_resp("tp trigger rejected"),  # tp fails
        ]
        result = await client.place_market_with_brackets(
            symbol="BTC", side="long", quantity=0.05, leverage=5.0,
            stop_price=49000.0, tp_price=52000.0, client_order_id="c1",
        )
        assert isinstance(result, OrderResult)
        assert result.stop_order_id == "2001"
        assert result.tp_order_id is None
        # No market_close — we keep the trade.
        close_calls = [c for c in fake_exchange.calls if c[0] == "market_close"]
        assert close_calls == []

    async def test_update_leverage_failure_is_transient(self, client, fake_exchange):
        fake_exchange.update_leverage_resp = {"status": "err", "response": "bad leverage"}
        # We currently treat update_leverage's response as success unless it
        # raises. To exercise the failure path the SDK would raise; simulate.
        original = fake_exchange.update_leverage

        def failing(*args, **kwargs):
            raise RuntimeError("rate limited")
        fake_exchange.update_leverage = failing  # type: ignore[assignment]
        try:
            with pytest.raises(OrderPlacementError) as exc:
                await client.place_market_with_brackets(
                    symbol="BTC", side="long", quantity=0.05, leverage=5.0,
                    stop_price=49000.0, tp_price=52000.0, client_order_id="c1",
                )
            assert exc.value.kind == "transient"
        finally:
            fake_exchange.update_leverage = original  # type: ignore[assignment]


# ────────────────────────────────────────────────────────────────────────────
# Cancel + close
# ────────────────────────────────────────────────────────────────────────────


class TestCancelClose:
    async def test_cancel_requires_symbol(self, client):
        with pytest.raises(ValueError, match="requires symbol"):
            await client.cancel_order("1234")

    async def test_cancel_success(self, client, fake_exchange):
        await client.cancel_order("1234", symbol="BTC")
        cancel_calls = [c for c in fake_exchange.calls if c[0] == "cancel"]
        assert cancel_calls[0][1] == ("BTC", 1234)

    async def test_cancel_treats_already_cancelled_as_success(self, client, fake_exchange):
        fake_exchange.cancel_resp = {"status": "err", "response": "order already cancelled"}
        # Should not raise.
        await client.cancel_order("1234", symbol="BTC")

    async def test_cancel_propagates_real_errors(self, client, fake_exchange):
        fake_exchange.cancel_resp = {"status": "err", "response": "auth failed"}
        with pytest.raises(OrderPlacementError):
            await client.cancel_order("1234", symbol="BTC")

    async def test_cancel_non_integer_id_raises(self, client):
        with pytest.raises(OrderPlacementError, match="non-integer"):
            await client.cancel_order("abc", symbol="BTC")

    async def test_close_position(self, client, fake_exchange):
        fake_exchange.market_close_resp = _ok_entry_resp(oid=9999, sz=0.05, px=51000.0)
        result = await client.close_position("BTC")
        assert isinstance(result, OrderResult)
        assert result.entry_order_id == "9999"
        assert result.filled_quantity == 0.05
        assert result.avg_fill_price == 51000.0

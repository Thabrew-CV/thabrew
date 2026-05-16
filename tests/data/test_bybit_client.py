"""Tests for thabrew.data.bybit_client.

Network is never hit — we inject a fake async exchange exposing only the
CCXT methods the client calls.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from thabrew.data.bybit_client import (
    _BYBIT_MAX_CANDLES_PER_REQUEST,
    BybitReadClient,
    _to_ccxt_symbol,
)


class FakeAsyncExchange:
    """Stand-in for `ccxt.async_support.bybit`."""

    def __init__(self) -> None:
        self.ohlcv_calls: list[tuple[str, str, int | None, int | None]] = []
        self.funding_calls: list[tuple[str, int | None, int | None, dict]] = []
        self.tickers_calls: list[dict] = []
        self.closed = False
        self.ohlcv_pages: list[list[list[float]]] = []
        self.funding_response: list[dict[str, Any]] = []
        self.tickers_response: dict[str, dict[str, Any]] = {}

    async def fetch_ohlcv(self, symbol, timeframe="1m", since=None, limit=None, params=None):
        self.ohlcv_calls.append((symbol, timeframe, since, limit))
        if not self.ohlcv_pages:
            return []
        return self.ohlcv_pages.pop(0)

    async def fetch_funding_rate_history(self, symbol, since=None, limit=None, params=None):
        self.funding_calls.append((symbol, since, limit, params or {}))
        return self.funding_response

    async def fetch_tickers(self, symbols=None, params=None):
        self.tickers_calls.append(params or {})
        return self.tickers_response

    async def close(self) -> None:
        self.closed = True


def _row(ts_ms: int, close: float = 100.0) -> list[float]:
    return [ts_ms, 100.0, 101.0, 99.0, close, 10.0]


@pytest.fixture
def fake_exchange() -> FakeAsyncExchange:
    return FakeAsyncExchange()


@pytest.fixture
def client(fake_exchange: FakeAsyncExchange) -> BybitReadClient:
    return BybitReadClient(exchange=fake_exchange)


# ── Symbol conversion ───────────────────────────────────────────────────────


class TestSymbolConversion:
    def test_btcusdt(self) -> None:
        assert _to_ccxt_symbol("BTCUSDT") == "BTC/USDT:USDT"

    def test_ethusdt(self) -> None:
        assert _to_ccxt_symbol("ETHUSDT") == "ETH/USDT:USDT"

    def test_rejects_non_usdt(self) -> None:
        with pytest.raises(ValueError, match="ending in USDT"):
            _to_ccxt_symbol("BTCUSD")

    def test_rejects_empty_base(self) -> None:
        with pytest.raises(ValueError, match="empty base"):
            _to_ccxt_symbol("USDT")


# ── Candles ─────────────────────────────────────────────────────────────────


async def test_fetch_candles_single_page(client, fake_exchange: FakeAsyncExchange) -> None:
    fake_exchange.ohlcv_pages = [[_row(1_700_000_000_000, 100.0), _row(1_700_003_600_000, 101.0)]]
    out = await client.fetch_candles("BTCUSDT", "1h", 1_700_000_000_000, 1_700_003_600_000)
    assert len(out) == 2
    assert out[0].symbol == "BTCUSDT"
    assert out[0].venue == "bybit"
    assert out[0].timeframe == "1h"
    assert out[0].timestamp == datetime.fromtimestamp(1_700_000_000_000 / 1000, tz=UTC)
    assert fake_exchange.ohlcv_calls[0][0] == "BTC/USDT:USDT"


async def test_fetch_candles_appends_usdt_suffix(client, fake_exchange: FakeAsyncExchange) -> None:
    fake_exchange.ohlcv_pages = [[]]
    await client.fetch_candles("BTC", "1h", 0, 1000)
    # Caller passed "BTC"; normalize_symbol added USDT; ccxt symbol is BTC/USDT:USDT.
    assert fake_exchange.ohlcv_calls[0][0] == "BTC/USDT:USDT"


async def test_fetch_candles_paginates(client, fake_exchange: FakeAsyncExchange) -> None:
    full_page = [_row(t) for t in range(0, _BYBIT_MAX_CANDLES_PER_REQUEST * 60_000, 60_000)]
    short_page = [
        _row(_BYBIT_MAX_CANDLES_PER_REQUEST * 60_000),
        _row(_BYBIT_MAX_CANDLES_PER_REQUEST * 60_000 + 60_000),
    ]
    fake_exchange.ohlcv_pages = [full_page, short_page]
    out = await client.fetch_candles("BTCUSDT", "1h", 0, 10**13)
    assert len(out) == _BYBIT_MAX_CANDLES_PER_REQUEST + 2
    assert len(fake_exchange.ohlcv_calls) == 2


async def test_fetch_candles_filters_above_end_ms(
    client, fake_exchange: FakeAsyncExchange
) -> None:
    fake_exchange.ohlcv_pages = [
        [_row(1_000), _row(2_000), _row(3_000), _row(4_000)],
    ]
    out = await client.fetch_candles("BTCUSDT", "1h", 0, 2_500)
    # Only the rows with ts <= 2500 should be returned.
    timestamps_ms = [int(c.timestamp.timestamp() * 1000) for c in out]
    assert all(t <= 2_500 for t in timestamps_ms)


async def test_fetch_candles_rejects_bad_range(client) -> None:
    with pytest.raises(ValueError, match="end_ms must be >= start_ms"):
        await client.fetch_candles("BTCUSDT", "1h", 100, 50)


async def test_fetch_candles_rejects_unsupported_timeframe(client) -> None:
    with pytest.raises(ValueError, match="unsupported timeframe"):
        await client.fetch_candles("BTCUSDT", "5m", 0, 100)


# ── Funding ─────────────────────────────────────────────────────────────────


async def test_fetch_funding_history(client, fake_exchange: FakeAsyncExchange) -> None:
    fake_exchange.funding_response = [
        {"symbol": "BTC/USDT:USDT", "timestamp": 1_700_000_000_000, "fundingRate": 0.00012},
        {"symbol": "BTC/USDT:USDT", "timestamp": 1_700_028_800_000, "fundingRate": -0.00003},
    ]
    out = await client.fetch_funding_history("BTCUSDT", 1_700_000_000_000)
    assert len(out) == 2
    assert out[0].rate == 0.00012
    assert out[0].venue == "bybit"
    assert out[0].symbol == "BTCUSDT"


async def test_fetch_funding_passes_endtime_in_params(
    client, fake_exchange: FakeAsyncExchange
) -> None:
    fake_exchange.funding_response = []
    await client.fetch_funding_history("BTCUSDT", 100, end_ms=200)
    assert fake_exchange.funding_calls[0][3] == {"endTime": 200}


# ── Tickers ─────────────────────────────────────────────────────────────────


async def test_fetch_tickers_by_volume_filters_and_sorts(
    client, fake_exchange: FakeAsyncExchange
) -> None:
    fake_exchange.tickers_response = {
        "BTC/USDT:USDT": {"quoteVolume": 1_000_000, "last": 50000},
        "ETH/USDT:USDT": {"quoteVolume": 500_000, "last": 3000},
        "SOL/USDT:USDT": {"quoteVolume": 200_000, "last": 150},
        "DOGE/USDT": {"quoteVolume": 999_999, "last": 0.1},  # spot, not :USDT
    }
    out = await client.fetch_tickers_by_volume(min_volume_usd=400_000)
    assert [r["symbol"] for r in out] == ["BTCUSDT", "ETHUSDT"]
    assert out[0]["volume_24h_usd"] == 1_000_000.0
    assert out[0]["mark_price"] == 50000.0


# ── Lifecycle ───────────────────────────────────────────────────────────────


async def test_context_manager_closes(fake_exchange: FakeAsyncExchange) -> None:
    async with BybitReadClient(exchange=fake_exchange) as c:
        assert c.venue == "bybit"
    assert fake_exchange.closed is True

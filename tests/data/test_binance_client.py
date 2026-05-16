"""Tests for thabrew.data.binance_client. No network — fake exchange injected."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from thabrew.data.binance_client import (
    _BINANCE_MAX_CANDLES_PER_REQUEST,
    BinanceReadClient,
    _normalize_binance_symbol,
    _to_ccxt_symbol,
)


class FakeAsyncExchange:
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


# ── Symbol normalization ────────────────────────────────────────────────────


class TestSymbolNormalization:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("BTC", "BTCUSDT"),
            ("BTCUSDT", "BTCUSDT"),
            ("btcusdt", "BTCUSDT"),
            ("BTC-PERP", "BTCUSDT"),
            ("BTCPERP", "BTCUSDT"),
        ],
    )
    def test_normalize(self, raw, expected):
        assert _normalize_binance_symbol(raw) == expected

    def test_ccxt_symbol(self):
        assert _to_ccxt_symbol("BTCUSDT") == "BTC/USDT:USDT"

    def test_ccxt_rejects_non_usdt(self):
        with pytest.raises(ValueError, match="ending in USDT"):
            _to_ccxt_symbol("BTCUSDC")


# ── Lifecycle / construction ────────────────────────────────────────────────


def test_testnet_arg_rejected():
    with pytest.raises(ValueError, match="backtest-data-only venue"):
        BinanceReadClient(testnet=True)


async def test_context_manager_closes():
    fake = FakeAsyncExchange()
    async with BinanceReadClient(exchange=fake) as c:
        assert c.venue == "binance"
    assert fake.closed is True


# ── Candles ─────────────────────────────────────────────────────────────────


@pytest.fixture
def fake_exchange() -> FakeAsyncExchange:
    return FakeAsyncExchange()


@pytest.fixture
def client(fake_exchange: FakeAsyncExchange) -> BinanceReadClient:
    return BinanceReadClient(exchange=fake_exchange)


async def test_fetch_candles_single_page(client, fake_exchange):
    fake_exchange.ohlcv_pages = [
        [_row(1_700_000_000_000, 100.0), _row(1_700_003_600_000, 101.0)]
    ]
    out = await client.fetch_candles("BTCUSDT", "1h", 1_700_000_000_000, 1_700_003_600_000)
    assert len(out) == 2
    assert out[0].venue == "binance"
    assert out[0].symbol == "BTCUSDT"
    assert out[0].timestamp == datetime.fromtimestamp(
        1_700_000_000_000 / 1000, tz=UTC
    )
    assert fake_exchange.ohlcv_calls[0][0] == "BTC/USDT:USDT"


async def test_fetch_candles_paginates(client, fake_exchange):
    full = [_row(t) for t in range(0, _BINANCE_MAX_CANDLES_PER_REQUEST * 60_000, 60_000)]
    short = [_row(_BINANCE_MAX_CANDLES_PER_REQUEST * 60_000)]
    fake_exchange.ohlcv_pages = [full, short]
    out = await client.fetch_candles("BTCUSDT", "1h", 0, 10**13)
    assert len(out) == _BINANCE_MAX_CANDLES_PER_REQUEST + 1
    assert len(fake_exchange.ohlcv_calls) == 2


async def test_fetch_candles_appends_usdt_suffix(client, fake_exchange):
    fake_exchange.ohlcv_pages = [[]]
    await client.fetch_candles("BTC", "1h", 0, 1000)
    assert fake_exchange.ohlcv_calls[0][0] == "BTC/USDT:USDT"


# ── Tickers ─────────────────────────────────────────────────────────────────


async def test_fetch_tickers_by_volume(client, fake_exchange):
    fake_exchange.tickers_response = {
        "BTC/USDT:USDT": {"quoteVolume": 1e9, "last": 80000},
        "ETH/USDT:USDT": {"quoteVolume": 5e8, "last": 3000},
        "SOL/USDT:USDT": {"quoteVolume": 2e8, "last": 150},
        "DOGE/USDT": {"quoteVolume": 1e10, "last": 0.1},  # spot — filtered out
    }
    out = await client.fetch_tickers_by_volume(min_volume_usd=1e8)
    assert [r["symbol"] for r in out] == ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    assert out[0]["volume_24h_usd"] == 1e9

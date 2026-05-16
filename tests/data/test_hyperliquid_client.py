"""Tests for thabrew.data.hyperliquid_client.

Network is never hit — we inject a fake `Info` object exposing only the
methods the client calls.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from thabrew.data.hyperliquid_client import (
    _HL_MAX_CANDLES_PER_REQUEST,
    HyperliquidReadClient,
)


class FakeInfo:
    """Stand-in for `hyperliquid.info.Info`."""

    def __init__(self) -> None:
        self.candle_calls: list[tuple[str, str, int, int]] = []
        self.funding_calls: list[tuple[str, int, int | None]] = []
        self.meta_calls: int = 0
        # Responses are populated per-test.
        self.candle_pages: list[list[dict[str, Any]]] = []
        self.funding_response: list[dict[str, Any]] = []
        self.meta_response: tuple[dict[str, Any], list[dict[str, Any]]] = (
            {"universe": []},
            [],
        )

    def candles_snapshot(
        self, name: str, interval: str, startTime: int, endTime: int
    ) -> list[dict[str, Any]]:
        self.candle_calls.append((name, interval, startTime, endTime))
        if not self.candle_pages:
            return []
        return self.candle_pages.pop(0)

    def funding_history(
        self, name: str, startTime: int, endTime: int | None = None
    ) -> list[dict[str, Any]]:
        self.funding_calls.append((name, startTime, endTime))
        return self.funding_response

    def meta_and_asset_ctxs(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        self.meta_calls += 1
        return self.meta_response

    def all_mids(self) -> dict[str, str]:
        return getattr(self, "mids_response", {})


def _candle(open_ms: int, symbol: str = "BTC", close: float = 100.0) -> dict[str, Any]:
    return {
        "t": open_ms,
        "T": open_ms + 60_000,
        "s": symbol,
        "i": "1h",
        "o": "100",
        "c": str(close),
        "h": "101",
        "l": "99",
        "v": "1.5",
        "n": 10,
    }


@pytest.fixture
def fake_info() -> FakeInfo:
    return FakeInfo()


@pytest.fixture
def client(fake_info: FakeInfo) -> HyperliquidReadClient:
    return HyperliquidReadClient(info=fake_info)


# ── Candles ─────────────────────────────────────────────────────────────────


async def test_fetch_candles_single_page(client, fake_info: FakeInfo) -> None:
    fake_info.candle_pages = [
        [_candle(1_000_000_000_000, close=100.0), _candle(1_000_000_900_000, close=101.0)]
    ]
    out = await client.fetch_candles("BTC", "15m", 1_000_000_000_000, 1_000_000_900_000)
    assert len(out) == 2
    assert out[0].close == 100.0
    assert out[0].timestamp == datetime.fromtimestamp(
        1_000_000_000_000 / 1000, tz=UTC
    )
    assert out[0].venue == "hyperliquid"
    assert out[0].timeframe == "15m"


async def test_fetch_candles_normalizes_symbol(client, fake_info: FakeInfo) -> None:
    fake_info.candle_pages = [[]]
    await client.fetch_candles("btc-perp", "1h", 0, 1_000)
    assert fake_info.candle_calls[0][0] == "BTC"


async def test_fetch_candles_paginates_until_short(client, fake_info: FakeInfo) -> None:
    # Build a full-size first page and a short second page.
    full_page = [
        _candle(open_ms=t)
        for t in range(0, _HL_MAX_CANDLES_PER_REQUEST * 60_000, 60_000)
    ]
    short_page = [_candle(open_ms=t) for t in range(
        _HL_MAX_CANDLES_PER_REQUEST * 60_000,
        _HL_MAX_CANDLES_PER_REQUEST * 60_000 + 5 * 60_000,
        60_000,
    )]
    fake_info.candle_pages = [full_page, short_page]
    out = await client.fetch_candles("BTC", "1h", 0, 10**13)
    assert len(out) == _HL_MAX_CANDLES_PER_REQUEST + 5
    assert len(fake_info.candle_calls) == 2


async def test_fetch_candles_dedups_boundary_candle(client, fake_info: FakeInfo) -> None:
    """If HL re-returns the boundary candle in the next batch, we drop it."""
    full_page = [_candle(open_ms=t) for t in range(0, _HL_MAX_CANDLES_PER_REQUEST * 60_000, 60_000)]
    # Second page starts with the last candle from the first page (intentional overlap).
    last_open = full_page[-1]["t"]
    short_page = [
        _candle(open_ms=last_open),  # duplicate
        _candle(open_ms=last_open + 60_000),
    ]
    fake_info.candle_pages = [full_page, short_page]
    out = await client.fetch_candles("BTC", "1h", 0, 10**13)
    # Original full_page + only the truly-new second candle (the dup is filtered).
    assert len(out) == _HL_MAX_CANDLES_PER_REQUEST + 1


async def test_fetch_candles_empty_response(client, fake_info: FakeInfo) -> None:
    fake_info.candle_pages = [[]]
    out = await client.fetch_candles("BTC", "4h", 0, 1_000_000)
    assert out == []


async def test_fetch_candles_rejects_bad_range(client) -> None:
    with pytest.raises(ValueError, match="end_ms must be >= start_ms"):
        await client.fetch_candles("BTC", "1h", 100, 50)


async def test_fetch_candles_rejects_unsupported_timeframe(client) -> None:
    with pytest.raises(ValueError, match="unsupported timeframe"):
        await client.fetch_candles("BTC", "5m", 0, 100)


# ── Funding ─────────────────────────────────────────────────────────────────


async def test_fetch_funding_history(client, fake_info: FakeInfo) -> None:
    fake_info.funding_response = [
        {"coin": "BTC", "fundingRate": "0.0000125", "premium": "0.0001", "time": 1_700_000_000_000},
        {"coin": "BTC", "fundingRate": "-0.00002", "premium": "0", "time": 1_700_003_600_000},
    ]
    out = await client.fetch_funding_history("BTC", 1_700_000_000_000)
    assert len(out) == 2
    assert out[0].rate == 0.0000125
    assert out[1].rate == -0.00002
    assert out[0].venue == "hyperliquid"
    assert out[0].timestamp == datetime.fromtimestamp(1_700_000_000_000 / 1000, tz=UTC)


# ── Universe ────────────────────────────────────────────────────────────────


async def test_fetch_universe_sorts_by_volume_desc(client, fake_info: FakeInfo) -> None:
    fake_info.meta_response = (
        {"universe": [{"name": "SOL"}, {"name": "BTC"}, {"name": "ETH"}]},
        [
            {"dayNtlVlm": "50000000", "markPx": "150"},
            {"dayNtlVlm": "1500000000", "markPx": "50000"},
            {"dayNtlVlm": "900000000", "markPx": "3000"},
        ],
    )
    out = await client.fetch_universe()
    assert [r["symbol"] for r in out] == ["BTC", "ETH", "SOL"]
    assert out[0]["volume_24h_usd"] == 1_500_000_000.0
    assert out[0]["mark_price"] == 50000.0


async def test_fetch_universe_truncates_top_n(client, fake_info: FakeInfo) -> None:
    fake_info.meta_response = (
        {"universe": [{"name": f"X{i}"} for i in range(10)]},
        [{"dayNtlVlm": str(10 - i), "markPx": "1"} for i in range(10)],
    )
    out = await client.fetch_universe(top_n=3)
    assert len(out) == 3
    assert out[0]["symbol"] == "X0"  # highest volume


async def test_fetch_universe_length_mismatch_raises(client, fake_info: FakeInfo) -> None:
    fake_info.meta_response = (
        {"universe": [{"name": "BTC"}, {"name": "ETH"}]},
        [{"dayNtlVlm": "1", "markPx": "1"}],  # only one ctx
    )
    with pytest.raises(RuntimeError, match="length mismatch"):
        await client.fetch_universe()


# ── Mid prices (Phase 5 paper-mode feed) ────────────────────────────────────


async def test_fetch_mid_prices_returns_all(client, fake_info: FakeInfo) -> None:
    fake_info.mids_response = {"BTC": "80000.5", "ETH": "3001.25"}
    mids = await client.fetch_mid_prices()
    assert mids == {"BTC": 80000.5, "ETH": 3001.25}


async def test_fetch_mid_prices_filters_by_symbols(
    client, fake_info: FakeInfo
) -> None:
    fake_info.mids_response = {"BTC": "80000", "ETH": "3000", "SOL": "200"}
    mids = await client.fetch_mid_prices(symbols=["BTC", "SOL", "UNKNOWN"])
    assert mids == {"BTC": 80000.0, "SOL": 200.0}


async def test_fetch_mid_prices_skips_unparseable_values(
    client, fake_info: FakeInfo
) -> None:
    fake_info.mids_response = {"BTC": "80000", "BAD": "n/a"}
    mids = await client.fetch_mid_prices()
    assert mids == {"BTC": 80000.0}


# ── Endpoint policy (Phase 5: read client always mainnet) ───────────────────


def test_testnet_flag_is_ignored_for_endpoint(caplog) -> None:
    """Passing `testnet=True` to the read client must NOT route to the
    testnet info endpoint — see docs/05-api-integrations.md. A warning
    fires so the operator notices the behavior."""
    import logging

    caplog.set_level(logging.WARNING, logger="thabrew.data.hyperliquid_client")
    fake = FakeInfo()
    client = HyperliquidReadClient(testnet=True, info=fake)
    # The flag is stashed for diagnostics but the routing call site is
    # _build_info, which we don't exercise when an `info` stub is given.
    # The warning still fires.
    assert client.venue == "hyperliquid"
    assert any(
        "hyperliquid_read_client_testnet_ignored" in rec.message
        for rec in caplog.records
    ), (
        "expected hyperliquid_read_client_testnet_ignored warning when "
        "testnet=True is passed"
    )


def test_testnet_false_does_not_warn(caplog) -> None:
    import logging

    caplog.set_level(logging.WARNING, logger="thabrew.data.hyperliquid_client")
    fake = FakeInfo()
    HyperliquidReadClient(testnet=False, info=fake)
    assert not any(
        "hyperliquid_read_client_testnet_ignored" in rec.message
        for rec in caplog.records
    )


def test_default_build_info_uses_mainnet(monkeypatch) -> None:
    """When no `info=` stub is injected, the constructor builds against
    `constants.MAINNET_API_URL` — never testnet."""
    captured: dict[str, str] = {}

    class _FakeInfoCtor:
        def __init__(self, url: str, skip_ws: bool = False) -> None:
            captured["url"] = url

        # Stub out the protocol surface so the constructor returns cleanly.
        def candles_snapshot(self, *a, **k): return []
        def funding_history(self, *a, **k): return []
        def meta_and_asset_ctxs(self): return ({"universe": []}, [])
        def all_mids(self): return {}

    # Patch the lazy imports inside _build_info().
    import hyperliquid.info as hl_info
    import hyperliquid.utils as hl_utils

    monkeypatch.setattr(hl_info, "Info", _FakeInfoCtor)
    # We don't override MAINNET_API_URL — just verify _build_info() picks
    # the mainnet constant.

    HyperliquidReadClient()  # default ctor; should call _build_info()
    assert "url" in captured
    assert captured["url"] == hl_utils.constants.MAINNET_API_URL
    assert "testnet" not in captured["url"].lower()


# ── Lifecycle ───────────────────────────────────────────────────────────────


async def test_context_manager(fake_info: FakeInfo) -> None:
    async with HyperliquidReadClient(info=fake_info) as c:
        assert c.venue == "hyperliquid"

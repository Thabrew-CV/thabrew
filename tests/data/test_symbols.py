"""Tests for thabrew.data.symbols."""

from __future__ import annotations

import pytest

from thabrew.data.symbols import (
    canonical_symbol,
    normalize_symbol,
    validate_timeframe,
    validate_venue,
)


class TestValidateVenue:
    def test_accepts_known(self) -> None:
        assert validate_venue("hyperliquid") == "hyperliquid"
        assert validate_venue("bybit") == "bybit"
        assert validate_venue("polymarket") == "polymarket"

    def test_lowercases(self) -> None:
        assert validate_venue("Hyperliquid") == "hyperliquid"
        assert validate_venue("BYBIT") == "bybit"

    def test_rejects_unknown(self) -> None:
        with pytest.raises(ValueError, match="unknown venue"):
            validate_venue("ftx")


class TestValidateTimeframe:
    def test_accepts_supported(self) -> None:
        for tf in ("15m", "1h", "4h", "1d"):
            assert validate_timeframe(tf) == tf

    def test_rejects_unsupported(self) -> None:
        with pytest.raises(ValueError, match="unsupported timeframe"):
            validate_timeframe("1m")
        with pytest.raises(ValueError, match="unsupported timeframe"):
            validate_timeframe("3d")


class TestNormalizeSymbol:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("BTC", "BTC"),
            ("btc", "BTC"),
            ("BTC-PERP", "BTC"),
            ("BTCPERP", "BTC"),
            ("BTC-USDT", "BTC"),
            ("BTCUSDT", "BTC"),
        ],
    )
    def test_hyperliquid_strips_suffixes(self, raw: str, expected: str) -> None:
        assert normalize_symbol("hyperliquid", raw) == expected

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
    def test_bybit_ensures_usdt(self, raw: str, expected: str) -> None:
        assert normalize_symbol("bybit", raw) == expected

    def test_polymarket_leaves_slug_alone(self) -> None:
        assert (
            normalize_symbol("polymarket", "  will-bitcoin-hit-100k  ")
            == "will-bitcoin-hit-100k"
        )
        assert (
            normalize_symbol("polymarket", "Will-BTC-Hit-100K")
            == "Will-BTC-Hit-100K"
        )

    def test_rejects_unknown_venue(self) -> None:
        with pytest.raises(ValueError):
            normalize_symbol("ftx", "BTC")


class TestCanonicalSymbol:
    def test_display_format(self) -> None:
        assert canonical_symbol("hyperliquid", "BTC") == "BTC (Hyperliquid)"
        assert canonical_symbol("bybit", "BTCUSDT") == "BTCUSDT (Bybit)"
        assert (
            canonical_symbol("polymarket", "will-btc-hit-100k")
            == "will-btc-hit-100k (Polymarket)"
        )

    def test_rejects_unknown_venue(self) -> None:
        with pytest.raises(ValueError):
            canonical_symbol("kraken", "BTC")

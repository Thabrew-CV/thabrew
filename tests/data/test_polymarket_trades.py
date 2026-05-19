"""Fixture-based tests for the Track B trade parser -- zero network.

Covers only the pure, side-effect-free `parse_trade` (the data-quality
gate). The ingester loop and the persistence analysis are out of scope
here by design: analysis is the frozen Track B plan and must not be
implemented before it runs (pre-registration discipline).
"""

from __future__ import annotations

from datetime import UTC, datetime

from thabrew.data.polymarket_data_api import parse_trade

_UNIX = 1_779_000_000  # arbitrary fixed epoch seconds


def test_parse_trade_unix_seconds_and_field_aliases() -> None:
    t = parse_trade({
        "proxyWallet": "0xabc",
        "asset": "tok-1",
        "conditionId": "cond-9",
        "side": "buy",
        "price": "0.42",
        "size": "120",
        "timestamp": _UNIX,
        "transactionHash": "0xdead",
    })
    assert t is not None
    assert t.wallet == "0xabc"
    assert t.asset_id == "tok-1"
    assert t.market == "cond-9"
    assert t.side == "BUY"           # normalised upper
    assert t.price == 0.42
    assert t.size == 120.0
    assert t.timestamp == datetime.fromtimestamp(_UNIX, tz=UTC)
    assert t.tx_hash == "0xdead"


def test_parse_trade_iso_timestamp_and_wallet_alias() -> None:
    t = parse_trade({
        "wallet": "0xfeed",
        "tokenId": "tok-2",
        "market": "fed-cuts",
        "takerSide": "SELL",
        "price": 0.6,
        "shares": 50,
        "time": "2026-05-17T12:00:00Z",
    })
    assert t is not None
    assert t.wallet == "0xfeed"
    assert t.asset_id == "tok-2"
    assert t.market == "fed-cuts"
    assert t.side == "SELL"
    assert t.timestamp == datetime(2026, 5, 17, 12, 0, tzinfo=UTC)
    assert t.tx_hash is None


def test_parse_trade_drops_partial_rows() -> None:
    # Missing price -> dropped, not guessed (dataset trustworthiness).
    assert parse_trade({
        "proxyWallet": "0xabc", "asset": "t", "size": "1",
        "timestamp": _UNIX,
    }) is None
    # Missing wallet -> dropped.
    assert parse_trade({
        "asset": "t", "price": "0.5", "size": "1", "timestamp": _UNIX,
    }) is None
    # Unparseable timestamp -> dropped.
    assert parse_trade({
        "wallet": "w", "asset": "t", "price": "0.5", "size": "1",
        "timestamp": "not-a-time",
    }) is None

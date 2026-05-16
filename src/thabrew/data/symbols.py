"""Symbol and venue helpers.

Per operator decision: store symbols venue-native (e.g. `BTC` on Hyperliquid,
`BTCUSDT` on Bybit). The (venue, symbol, timeframe, timestamp) tuple is the
canonical key on the `candles` table; no synthetic suffix like `-PERP` is
added by this codebase.

`canonical_symbol(venue, symbol)` returns a human-facing display string for
logs, dashboards, and Telegram messages — not a storage key.
"""

from __future__ import annotations

from typing import Literal

Venue = Literal["hyperliquid", "bybit", "polymarket", "binance"]
Timeframe = Literal["15m", "1h", "4h", "1d"]

SUPPORTED_VENUES: tuple[Venue, ...] = ("hyperliquid", "bybit", "polymarket", "binance")
SUPPORTED_TIMEFRAMES: tuple[Timeframe, ...] = ("15m", "1h", "4h", "1d")

_VENUE_DISPLAY: dict[str, str] = {
    "hyperliquid": "Hyperliquid",
    "bybit": "Bybit",
    "polymarket": "Polymarket",
    "binance": "Binance",
}


def validate_venue(venue: str) -> Venue:
    """Return a normalized venue. Raises ValueError for unknown venues."""
    v = venue.strip().lower()
    if v not in SUPPORTED_VENUES:
        raise ValueError(
            f"unknown venue {venue!r}; expected one of {SUPPORTED_VENUES}"
        )
    return v  # type: ignore[return-value]


def validate_timeframe(tf: str) -> Timeframe:
    """Return a normalized timeframe. Raises ValueError if unsupported."""
    t = tf.strip().lower()
    if t not in SUPPORTED_TIMEFRAMES:
        raise ValueError(
            f"unsupported timeframe {tf!r}; expected one of {SUPPORTED_TIMEFRAMES}"
        )
    return t  # type: ignore[return-value]


def normalize_symbol(venue: str, symbol: str) -> str:
    """Normalise a user-supplied symbol into the venue-native form.

    - Hyperliquid: uppercase, strip any `-PERP`/`PERP`/`USDT` suffix that a
      user might paste from elsewhere (BTC, ETH, SOL...).
    - Bybit: uppercase, ensure `USDT` suffix on linear perps. `BTC` →
      `BTCUSDT`; `BTCUSDT` stays as-is.
    - Polymarket: no transformation — caller passes the market slug.

    Raises ValueError for unknown venues.
    """
    v = validate_venue(venue)
    s = symbol.strip().upper()

    if v == "hyperliquid":
        for suffix in ("-PERP", "PERP", "-USDT", "USDT"):
            if s.endswith(suffix):
                s = s[: -len(suffix)]
        return s

    if v in ("bybit", "binance"):
        if s.endswith("-PERP"):
            s = s[: -len("-PERP")]
        if s.endswith("PERP"):
            s = s[: -len("PERP")]
        if not s.endswith("USDT"):
            s += "USDT"
        return s

    # Polymarket: market slugs are arbitrary strings (kebab-case typically).
    # Don't uppercase. Return the original (trimmed) symbol.
    return symbol.strip()


def canonical_symbol(venue: str, symbol: str) -> str:
    """Human-facing display string: e.g. `BTC (Hyperliquid)`."""
    v = validate_venue(venue)
    return f"{symbol} ({_VENUE_DISPLAY[v]})"

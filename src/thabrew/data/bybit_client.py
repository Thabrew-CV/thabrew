"""Read-only Bybit data client (CCXT under the hood).

Phase 1 scope: candles, funding history, and tickers (for universe
expansion when an asset on Bybit isn't on Hyperliquid). Trading lives in
`src/thabrew/execution/bybit_client.py` (Phase 3+).

CCXT exposes Bybit's USDT-linear perps under symbols of the form
`BTC/USDT:USDT`. Internally we store the venue-native id (`BTCUSDT`) and
convert at the API boundary.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Protocol

from thabrew.data.symbols import Timeframe, normalize_symbol, validate_timeframe
from thabrew.storage.models import Candle, FundingRate

_INTERVAL_MS: dict[str, int] = {
    "15m": 15 * 60 * 1000,
    "1h": 60 * 60 * 1000,
    "4h": 4 * 60 * 60 * 1000,
    "1d": 24 * 60 * 60 * 1000,
}

# Bybit hard cap on klines per request is 1000.
_BYBIT_MAX_CANDLES_PER_REQUEST = 1000


class _ExchangeLike(Protocol):
    """Minimal protocol used from CCXT's async Bybit exchange."""

    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str = ...,
        since: int | None = ...,
        limit: int | None = ...,
        params: dict[str, Any] = ...,
    ) -> list[list[float]]: ...

    async def fetch_funding_rate_history(
        self,
        symbol: str,
        since: int | None = ...,
        limit: int | None = ...,
        params: dict[str, Any] = ...,
    ) -> list[dict[str, Any]]: ...

    async def fetch_tickers(
        self,
        symbols: list[str] | None = ...,
        params: dict[str, Any] = ...,
    ) -> dict[str, dict[str, Any]]: ...

    async def close(self) -> None: ...


def _build_exchange(testnet: bool) -> _ExchangeLike:
    """Construct a CCXT Bybit exchange wrapped in an async adapter.

    We use *synchronous* ccxt under the hood (not ccxt.async_support) because
    aiohttp's default aiodns resolver fails intermittently on Windows for
    api.bybit.com. Sync ccxt uses urllib3 which is reliable. Each call is
    dispatched to a worker thread via `asyncio.to_thread`, preserving the
    async public API.
    """
    import asyncio

    import ccxt  # type: ignore[import-untyped]

    config: dict[str, Any] = {
        "enableRateLimit": True,
        "options": {"defaultType": "linear"},
    }
    if testnet:
        config["urls"] = {
            "api": {
                "public": "https://api-testnet.bybit.com",
                "private": "https://api-testnet.bybit.com",
            }
        }
    sync_ex = ccxt.bybit(config)

    class _SyncAdapter:
        """Adapter exposing the async methods _ExchangeLike requires."""

        async def fetch_ohlcv(
            self,
            symbol: str,
            timeframe: str = "1m",
            since: int | None = None,
            limit: int | None = None,
            params: dict[str, Any] | None = None,
        ) -> list[list[float]]:
            return await asyncio.to_thread(
                sync_ex.fetch_ohlcv, symbol, timeframe, since, limit, params or {}
            )

        async def fetch_funding_rate_history(
            self,
            symbol: str,
            since: int | None = None,
            limit: int | None = None,
            params: dict[str, Any] | None = None,
        ) -> list[dict[str, Any]]:
            return await asyncio.to_thread(
                sync_ex.fetch_funding_rate_history, symbol, since, limit, params or {}
            )

        async def fetch_tickers(
            self,
            symbols: list[str] | None = None,
            params: dict[str, Any] | None = None,
        ) -> dict[str, dict[str, Any]]:
            return await asyncio.to_thread(
                sync_ex.fetch_tickers, symbols, params or {}
            )

        async def close(self) -> None:
            # Sync ccxt has no async close. Underlying urllib3 pool is GC'd.
            return None

    return _SyncAdapter()


def _to_ccxt_symbol(venue_symbol: str) -> str:
    """`BTCUSDT` -> `BTC/USDT:USDT` (Bybit USDT-perp unified form)."""
    if not venue_symbol.endswith("USDT"):
        raise ValueError(
            f"expected Bybit USDT-linear symbol ending in USDT, got {venue_symbol!r}"
        )
    base = venue_symbol[: -len("USDT")]
    if not base:
        raise ValueError(f"empty base in symbol {venue_symbol!r}")
    return f"{base}/USDT:USDT"


class BybitReadClient:
    """Read-only Bybit market data via CCXT."""

    venue = "bybit"

    def __init__(
        self,
        *,
        testnet: bool = False,
        exchange: _ExchangeLike | None = None,
    ) -> None:
        self._exchange: _ExchangeLike = (
            exchange if exchange is not None else _build_exchange(testnet)
        )
        self._testnet = testnet

    # ── Lifecycle ───────────────────────────────────────────────────────────
    async def aclose(self) -> None:
        await self._exchange.close()

    async def __aenter__(self) -> BybitReadClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.aclose()

    # ── Candles ─────────────────────────────────────────────────────────────
    async def fetch_candles(
        self,
        symbol: str,
        timeframe: str,
        start_ms: int,
        end_ms: int,
    ) -> list[Candle]:
        """Fetch candles in [start_ms, end_ms]. Paginates as needed."""
        if end_ms < start_ms:
            raise ValueError("end_ms must be >= start_ms")
        tf = validate_timeframe(timeframe)
        venue_sym = normalize_symbol("bybit", symbol)
        ccxt_sym = _to_ccxt_symbol(venue_sym)
        interval_ms = _INTERVAL_MS[tf]

        all_raw: list[list[float]] = []
        seen_ts: set[int] = set()
        cursor = start_ms

        while cursor <= end_ms:
            batch = await self._exchange.fetch_ohlcv(
                ccxt_sym,
                timeframe=tf,
                since=cursor,
                limit=_BYBIT_MAX_CANDLES_PER_REQUEST,
            )
            if not batch:
                break
            new = [c for c in batch if int(c[0]) not in seen_ts and int(c[0]) <= end_ms]
            if not new:
                break
            all_raw.extend(new)
            seen_ts.update(int(c[0]) for c in new)

            last_ts = int(batch[-1][0])
            if last_ts <= cursor:
                break  # no forward progress
            cursor = last_ts + interval_ms

            if len(batch) < _BYBIT_MAX_CANDLES_PER_REQUEST:
                break

        return [self._parse_candle(row, venue_sym, tf) for row in all_raw]

    @staticmethod
    def _parse_candle(
        row: list[float], venue_symbol: str, timeframe: Timeframe
    ) -> Candle:
        ts_ms, op, hi, lo, cl, vol = row[:6]
        return Candle(
            venue="bybit",
            symbol=venue_symbol,
            timeframe=timeframe,
            timestamp=datetime.fromtimestamp(int(ts_ms) / 1000, tz=UTC),
            open=float(op),
            high=float(hi),
            low=float(lo),
            close=float(cl),
            volume=float(vol),
        )

    # ── Funding ─────────────────────────────────────────────────────────────
    async def fetch_funding_history(
        self,
        symbol: str,
        start_ms: int,
        end_ms: int | None = None,
    ) -> list[FundingRate]:
        venue_sym = normalize_symbol("bybit", symbol)
        ccxt_sym = _to_ccxt_symbol(venue_sym)
        params: dict[str, Any] = {}
        if end_ms is not None:
            params["endTime"] = end_ms
        rows = await self._exchange.fetch_funding_rate_history(
            ccxt_sym, since=start_ms, limit=200, params=params
        )
        out: list[FundingRate] = []
        for row in rows:
            ts_ms = int(row["timestamp"])
            rate = float(row["fundingRate"])
            out.append(
                FundingRate(
                    venue="bybit",
                    symbol=venue_sym,
                    timestamp=datetime.fromtimestamp(ts_ms / 1000, tz=UTC),
                    rate=rate,
                )
            )
        return out

    # ── Tickers / universe expansion ────────────────────────────────────────
    async def fetch_tickers_by_volume(
        self, min_volume_usd: float = 0.0
    ) -> list[dict[str, Any]]:
        """All USDT-linear perp tickers with 24h quoteVolume >= threshold,
        sorted desc.

        Returns dicts of `{symbol, volume_24h_usd, mark_price}` where
        `symbol` is the venue-native form (e.g. `BTCUSDT`).
        """
        tickers = await self._exchange.fetch_tickers(params={"category": "linear"})
        # Bybit ccxt returns multiple instruments per base — perpetuals,
        # quarterly futures (with date suffixes), etc. all collapse to the
        # same `<BASE>USDT` venue-native symbol. We want PERPETUALS ONLY:
        # ccxt symbols of the form `BASE/USDT:USDT` exactly (no extra suffix).
        rows: list[dict[str, Any]] = []
        for ccxt_sym, t in tickers.items():
            # Perpetual contract pattern: exactly "BASE/USDT:USDT".
            if not ccxt_sym.endswith("/USDT:USDT"):
                continue
            vol = float(t.get("quoteVolume") or 0)
            if vol < min_volume_usd:
                continue
            base = ccxt_sym.split("/")[0]
            rows.append(
                {
                    "symbol": f"{base}USDT",
                    "volume_24h_usd": vol,
                    "mark_price": float(t.get("last") or 0),
                }
            )
        rows.sort(key=lambda r: r["volume_24h_usd"], reverse=True)
        # Deduplicate by symbol, keeping highest-volume occurrence. Belt-and-
        # braces in case ccxt ever returns the same symbol twice.
        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        for r in rows:
            if r["symbol"] in seen:
                continue
            seen.add(r["symbol"])
            out.append(r)
        return out

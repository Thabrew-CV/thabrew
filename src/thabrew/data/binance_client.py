"""Read-only Binance USDT-perp data client — BACKTEST DATA ONLY.

Per docs/05-api-integrations.md: Binance is *not* a deployment venue.
This client exists solely to source historical OHLCV with cleaner
multi-year history than Bybit/Hyperliquid offer. No credentials, no
trading code path, no live mode.

Architecture mirrors `bybit_client.py`: sync ccxt wrapped in
`asyncio.to_thread` (avoids aiodns flakiness on Windows). Public REST
only — Binance USDT-perp public endpoints require no auth.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Protocol

from thabrew.data.symbols import Timeframe, validate_timeframe
from thabrew.storage.models import Candle, FundingRate

_INTERVAL_MS: dict[str, int] = {
    "15m": 15 * 60 * 1000,
    "1h": 60 * 60 * 1000,
    "4h": 4 * 60 * 60 * 1000,
    "1d": 24 * 60 * 60 * 1000,
}

# Binance USDM klines: nominal hard cap is 1500, but ccxt frequently
# returns 1000 per call regardless. We treat fewer-than-requested as
# "more might still be available, advance cursor and keep paginating"
# rather than as an end-of-data signal.
_BINANCE_MAX_CANDLES_PER_REQUEST = 1500


class _ExchangeLike(Protocol):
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


def _build_exchange() -> _ExchangeLike:
    """Construct a sync ccxt.binanceusdm wrapped in an async adapter.

    Same shape as the Bybit adapter — sync ccxt under the hood, each
    call dispatched to a worker thread via asyncio.to_thread.
    """
    import asyncio

    import ccxt  # type: ignore[import-untyped]

    config: dict[str, Any] = {
        "enableRateLimit": True,
        # ccxt.binanceusdm targets USDT-margined perps by default; no
        # `options.defaultType` needed.
    }
    sync_ex = ccxt.binanceusdm(config)

    class _SyncAdapter:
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
            return None

    return _SyncAdapter()


def _normalize_binance_symbol(symbol: str) -> str:
    """`BTCUSDT` → venue-native id. Also accepts `BTC` and adds `USDT`.

    Different from bybit_client._to_ccxt_symbol — Binance uses the same
    CCXT shape but stores ids as `BTCUSDT` (no `_` or hyphen).
    """
    s = symbol.strip().upper()
    if s.endswith("-PERP"):
        s = s[: -len("-PERP")]
    if s.endswith("PERP"):
        s = s[: -len("PERP")]
    if not s.endswith("USDT"):
        s += "USDT"
    return s


def _to_ccxt_symbol(venue_symbol: str) -> str:
    if not venue_symbol.endswith("USDT"):
        raise ValueError(
            f"expected Binance USDT-perp symbol ending in USDT, got {venue_symbol!r}"
        )
    base = venue_symbol[: -len("USDT")]
    if not base:
        raise ValueError(f"empty base in symbol {venue_symbol!r}")
    return f"{base}/USDT:USDT"


class BinanceReadClient:
    """Read-only Binance USDT-perp market data via CCXT."""

    venue = "binance"

    def __init__(
        self,
        *,
        testnet: bool = False,
        exchange: _ExchangeLike | None = None,
    ) -> None:
        if testnet:
            raise ValueError(
                "Binance is a backtest-data-only venue. Testnet trading is "
                "out of scope; use Hyperliquid or Bybit testnet for that."
            )
        self._exchange: _ExchangeLike = (
            exchange if exchange is not None else _build_exchange()
        )

    async def aclose(self) -> None:
        await self._exchange.close()

    async def __aenter__(self) -> BinanceReadClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.aclose()

    async def fetch_candles(
        self,
        symbol: str,
        timeframe: str,
        start_ms: int,
        end_ms: int,
    ) -> list[Candle]:
        if end_ms < start_ms:
            raise ValueError("end_ms must be >= start_ms")
        tf = validate_timeframe(timeframe)
        venue_sym = _normalize_binance_symbol(symbol)
        ccxt_sym = _to_ccxt_symbol(venue_sym)
        interval_ms = _INTERVAL_MS[tf]

        all_raw: list[list[float]] = []
        seen_ts: set[int] = set()
        cursor = start_ms

        # Paginate by advancing `cursor` past the last returned bar's open
        # time. End conditions: empty batch, no new bars in batch, or no
        # forward progress on cursor. Do NOT use `len(batch) < limit` as
        # an end-of-data signal — Binance's effective per-call cap floats
        # between 500 and 1500 depending on ccxt/route and we'd terminate
        # prematurely.
        while cursor <= end_ms:
            batch = await self._exchange.fetch_ohlcv(
                ccxt_sym,
                timeframe=tf,
                since=cursor,
                limit=_BINANCE_MAX_CANDLES_PER_REQUEST,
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
                break  # no forward progress; defensive
            cursor = last_ts + interval_ms

        return [self._parse_candle(row, venue_sym, tf) for row in all_raw]

    @staticmethod
    def _parse_candle(
        row: list[float], venue_symbol: str, timeframe: Timeframe
    ) -> Candle:
        ts_ms, op, hi, lo, cl, vol = row[:6]
        return Candle(
            venue="binance",
            symbol=venue_symbol,
            timeframe=timeframe,
            timestamp=datetime.fromtimestamp(int(ts_ms) / 1000, tz=UTC),
            open=float(op),
            high=float(hi),
            low=float(lo),
            close=float(cl),
            volume=float(vol),
        )

    async def fetch_funding_history(
        self,
        symbol: str,
        start_ms: int,
        end_ms: int | None = None,
    ) -> list[FundingRate]:
        venue_sym = _normalize_binance_symbol(symbol)
        ccxt_sym = _to_ccxt_symbol(venue_sym)
        params: dict[str, Any] = {}
        if end_ms is not None:
            params["endTime"] = end_ms
        rows = await self._exchange.fetch_funding_rate_history(
            ccxt_sym, since=start_ms, limit=1000, params=params
        )
        out: list[FundingRate] = []
        for row in rows:
            ts_ms = int(row["timestamp"])
            rate = float(row["fundingRate"])
            out.append(
                FundingRate(
                    venue="binance",
                    symbol=venue_sym,
                    timestamp=datetime.fromtimestamp(ts_ms / 1000, tz=UTC),
                    rate=rate,
                )
            )
        return out

    async def fetch_tickers_by_volume(
        self, min_volume_usd: float = 0.0
    ) -> list[dict[str, Any]]:
        """All USDT-perp tickers sorted by 24h quote volume desc."""
        tickers = await self._exchange.fetch_tickers()
        rows: list[dict[str, Any]] = []
        for ccxt_sym, t in tickers.items():
            # Binance USDM perps come back as `BASE/USDT:USDT` exactly.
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
        # Deduplicate (defensive; shouldn't be needed for binanceusdm).
        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        for r in rows:
            if r["symbol"] in seen:
                continue
            seen.add(r["symbol"])
            out.append(r)
        return out

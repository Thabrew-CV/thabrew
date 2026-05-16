"""Read-only Hyperliquid data client.

Phase 1 scope: candles, funding history, and universe (top markets by 24h
USD volume). Trading lives in `src/thabrew/execution/hyperliquid_client.py`
(Phase 3+).

The Hyperliquid Python SDK's `Info` class is synchronous. We wrap calls in
`asyncio.to_thread` to keep the data layer async-first per CLAUDE.md.

**Endpoint policy — always mainnet.** Market-data reads (candles, mids,
volume, funding) always hit the mainnet info endpoint, regardless of the
`HYPERLIQUID_TESTNET` setting. The testnet flag governs *order placement*
and *authenticated account endpoints* only — see
`docs/05-api-integrations.md → Hyperliquid`. Rationale:

  1. Paper mode simulates against real market conditions; testnet has
     ~1/10,000th the liquidity, which makes the risk manager's liquidity
     checks (`docs/03-risk-rules.md` rule 10) reject every signal.
  2. Backtests + live signal evaluation need real liquidity profiles to
     be meaningful — testnet volumes aren't representative of anything.
  3. The mainnet info endpoint is public and unauthenticated; no
     credentials needed, no leak risk.

The constructor still accepts `testnet=` for backward compatibility but
ignores it for the endpoint, logging a one-time warning when called with
`testnet=True` so the operator notices.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any, Protocol

from thabrew.data.symbols import Timeframe, normalize_symbol, validate_timeframe
from thabrew.storage.models import Candle, FundingRate

_log = logging.getLogger(__name__)

# Hyperliquid intervals we use. Subset of what HL supports.
_INTERVAL_MS: dict[str, int] = {
    "15m": 15 * 60 * 1000,
    "1h": 60 * 60 * 1000,
    "4h": 4 * 60 * 60 * 1000,
    "1d": 24 * 60 * 60 * 1000,
}

# Hyperliquid's `candles_snapshot` returns at most ~5000 rows per request.
# We paginate by advancing the start cursor past the last returned candle.
_HL_MAX_CANDLES_PER_REQUEST = 5000


class _InfoLike(Protocol):
    """Minimal protocol the client needs from `hyperliquid.info.Info`."""

    def candles_snapshot(
        self, name: str, interval: str, startTime: int, endTime: int
    ) -> Any: ...

    def funding_history(
        self, name: str, startTime: int, endTime: int | None = None
    ) -> Any: ...

    def meta_and_asset_ctxs(self) -> Any: ...

    def all_mids(self) -> Any: ...


def _build_info() -> _InfoLike:
    """Construct a real Hyperliquid Info client pointed at mainnet.

    Imported lazily so unit tests that inject a stub don't have to pay
    the import cost. The endpoint is intentionally hard-coded to mainnet
    — see the module docstring for why.
    """
    from hyperliquid.info import Info
    from hyperliquid.utils import constants

    return Info(constants.MAINNET_API_URL, skip_ws=True)


class HyperliquidReadClient:
    """Read-only client for Hyperliquid market data.

    Use `async with HyperliquidReadClient(...) as client:` or call
    `await client.aclose()` explicitly. The wrapped SDK's internal HTTP
    session is closed via `disconnect_websocket()` is not relevant for
    REST; aclose() is currently a no-op but reserved for future use.

    **The `testnet` keyword argument is accepted but ignored** for the
    endpoint — market data always comes from mainnet (see module
    docstring). The argument is preserved so existing call sites
    (`HyperliquidReadClient(testnet=settings.hyperliquid_testnet)`) keep
    compiling without a global edit; a deprecation warning fires when
    `testnet=True` is passed so the operator notices the behavior change.
    """

    venue = "hyperliquid"

    def __init__(
        self,
        *,
        testnet: bool = False,
        info: _InfoLike | None = None,
    ) -> None:
        if testnet:
            _log.warning(
                "hyperliquid_read_client_testnet_ignored "
                "HYPERLIQUID_TESTNET=True passed to HyperliquidReadClient; "
                "market data always reads from mainnet (see "
                "docs/05-api-integrations.md). The testnet flag only "
                "affects order placement / signed account endpoints."
            )
        self._info: _InfoLike = info if info is not None else _build_info()
        # Retained for diagnostic/debug surface only — not used for routing.
        self._testnet_flag_input = testnet

    # ── Lifecycle ───────────────────────────────────────────────────────────
    async def aclose(self) -> None:
        # The SDK's Info class doesn't hold a long-lived HTTP session that
        # we need to close (it uses `requests` per-call). Reserved hook.
        return None

    async def __aenter__(self) -> HyperliquidReadClient:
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
        """Fetch all candles in [start_ms, end_ms] inclusive.

        Paginates internally if the range spans more than one HL response.
        Returns ORM-shaped `Candle` instances (not yet attached to a session).
        """
        tf = validate_timeframe(timeframe)
        sym = normalize_symbol("hyperliquid", symbol)
        interval_ms = _INTERVAL_MS[tf]

        if end_ms < start_ms:
            raise ValueError("end_ms must be >= start_ms")

        all_raw: list[dict[str, Any]] = []
        cursor = start_ms
        seen_open_times: set[int] = set()

        while cursor <= end_ms:
            batch = await asyncio.to_thread(
                self._info.candles_snapshot, sym, tf, cursor, end_ms
            )
            if not batch:
                break
            # De-dup: HL can return the boundary candle in successive batches.
            new = [c for c in batch if int(c["t"]) not in seen_open_times]
            if not new:
                break
            all_raw.extend(new)
            seen_open_times.update(int(c["t"]) for c in new)

            last_open_ms = int(batch[-1]["t"])
            if last_open_ms <= cursor and len(batch) > 0:
                # No forward progress — bail to avoid infinite loop.
                break
            cursor = last_open_ms + interval_ms

            if len(batch) < _HL_MAX_CANDLES_PER_REQUEST:
                # Short batch ⇒ end of available data in window.
                break

        return [self._parse_candle(raw, tf) for raw in all_raw]

    @staticmethod
    def _parse_candle(raw: dict[str, Any], timeframe: Timeframe) -> Candle:
        return Candle(
            venue="hyperliquid",
            symbol=str(raw["s"]),
            timeframe=timeframe,
            timestamp=datetime.fromtimestamp(int(raw["t"]) / 1000, tz=UTC),
            open=float(raw["o"]),
            high=float(raw["h"]),
            low=float(raw["l"]),
            close=float(raw["c"]),
            volume=float(raw["v"]),
        )

    # ── Funding ─────────────────────────────────────────────────────────────
    async def fetch_funding_history(
        self,
        symbol: str,
        start_ms: int,
        end_ms: int | None = None,
    ) -> list[FundingRate]:
        """Fetch hourly funding history. HL pays funding hourly, not 8h."""
        sym = normalize_symbol("hyperliquid", symbol)
        raw_rows = await asyncio.to_thread(
            self._info.funding_history, sym, start_ms, end_ms
        )
        out: list[FundingRate] = []
        for row in raw_rows:
            out.append(
                FundingRate(
                    venue="hyperliquid",
                    symbol=str(row["coin"]),
                    timestamp=datetime.fromtimestamp(
                        int(row["time"]) / 1000, tz=UTC
                    ),
                    rate=float(row["fundingRate"]),
                )
            )
        return out

    # ── Universe ────────────────────────────────────────────────────────────
    async def fetch_universe(self, top_n: int | None = None) -> list[dict[str, Any]]:
        """List all perp markets ranked by 24h notional USD volume, desc.

        Returns dicts of `{symbol, volume_24h_usd, mark_price}`. `top_n`
        truncates after sorting.
        """
        meta, ctxs = await asyncio.to_thread(self._info.meta_and_asset_ctxs)
        universe = meta["universe"]
        if len(universe) != len(ctxs):
            raise RuntimeError(
                f"Hyperliquid meta/ctx length mismatch: "
                f"{len(universe)} universe vs {len(ctxs)} ctxs"
            )

        rows: list[dict[str, Any]] = []
        for asset, ctx in zip(universe, ctxs, strict=True):
            rows.append(
                {
                    "symbol": asset["name"],
                    "volume_24h_usd": float(ctx.get("dayNtlVlm", 0) or 0),
                    "mark_price": float(ctx.get("markPx", 0) or 0),
                }
            )
        rows.sort(key=lambda r: r["volume_24h_usd"], reverse=True)
        if top_n is not None:
            rows = rows[:top_n]
        return rows

    # ── Mid prices (Phase 5: paper-mode fill feed) ──────────────────────────
    async def fetch_mid_prices(
        self, symbols: list[str] | None = None
    ) -> dict[str, float]:
        """Return current mid price per perp symbol.

        Used by the PaperClient as the fill-reference feed. The
        Hyperliquid SDK's `all_mids()` returns a dict of `{symbol: "price"}`
        for every listed perp; we coerce values to float and optionally
        narrow to the requested subset. Cheap call — single REST round trip,
        no auth required.
        """
        raw = await asyncio.to_thread(self._info.all_mids)
        if not isinstance(raw, dict):
            raise RuntimeError(
                f"unexpected all_mids() response shape: {type(raw).__name__}"
            )
        out: dict[str, float] = {}
        for k, v in raw.items():
            try:
                out[str(k)] = float(v)
            except (TypeError, ValueError):
                continue
        if symbols is None:
            return out
        return {s: out[s] for s in symbols if s in out}

"""Read-only Polymarket Data API client (Research Track B).

Polymarket's Data API (`https://data-api.polymarket.com`) serves public
historical trade/activity records with **no authentication** -- per
`docs/08-polymarket-integration.md` and
`docs/research/track-b-whale-persistence-prereg.md` Sec.3. This client
only *acquires* raw trades; the P1/P2 persistence analysis is the
frozen Track B plan and is deliberately NOT implemented here (no
peeking before the methodology runs).

Data-source decision (Track B Sec.3): primary = this no-key public API.
Documented fallback (only if history coverage proves insufficient on a
live run): a free-tier Goldsky/Dune key. The base URL and path are
module constants so swapping the source is a one-line change; the
client degrades gracefully (log + return []) on any transient failure,
matching the feed-client convention so a bulk pull never dies on one
bad page.

Zero auth, zero capital, zero trading. Reads only.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
from pydantic import BaseModel

_log = logging.getLogger(__name__)

_DEFAULT_BASE_URL = "https://data-api.polymarket.com"
_TRADES_PATH = "/trades"
_DEFAULT_USER_AGENT = "thabrew/0.1 (+https://github.com/dthabrew/thabrew)"
_DEFAULT_TIMEOUT_SECONDS = 20.0
_DEFAULT_PAGE_LIMIT = 500
_DEFAULT_MAX_PAGES = 200  # hard ceiling so a bulk pull cannot run away


class PmTrade(BaseModel):
    """Typed slice of one Polymarket trade -- only the fields Track B
    Sec.4 needs. Resolution outcome is intentionally absent: it is
    joined from market metadata at analysis time, not at ingest, so the
    ingester cannot leak look-ahead into the raw data."""

    wallet: str
    market: str            # market slug / condition id (source-dependent)
    asset_id: str           # ERC-1155 outcome token id
    side: str               # "BUY" | "SELL" (normalised upper)
    price: float            # per-share, 0..1
    size: float             # shares
    timestamp: datetime     # trade time, UTC
    tx_hash: str | None = None


def _coerce_float(raw: Any) -> float | None:
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _coerce_ts(raw: Any) -> datetime | None:
    # Data API timestamps are usually unix seconds (int or str). Accept
    # ISO-8601 as a fallback.
    if raw is None:
        return None
    if isinstance(raw, int | float):
        try:
            return datetime.fromtimestamp(float(raw), tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(raw, str):
        s = raw.strip()
        if s.isdigit():
            try:
                return datetime.fromtimestamp(int(s), tz=UTC)
            except (OverflowError, OSError, ValueError):
                return None
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
        except ValueError:
            return None
    return None


def parse_trade(raw: dict[str, Any]) -> PmTrade | None:
    """Shape one raw Data-API trade dict into `PmTrade`.

    Pure + sync so it is fixture-unit-testable with zero network.
    Returns None for rows missing a field Track B Sec.4 requires
    (wallet, asset, price, size, timestamp) -- a partial row is dropped,
    not guessed, so the dataset stays trustworthy.
    """
    wallet = raw.get("proxyWallet") or raw.get("wallet") or raw.get("user")
    asset_id = raw.get("asset") or raw.get("asset_id") or raw.get("tokenId")
    price = _coerce_float(raw.get("price"))
    size = _coerce_float(raw.get("size") or raw.get("shares"))
    ts = _coerce_ts(raw.get("timestamp") or raw.get("matchTime") or raw.get("time"))
    if not wallet or not asset_id or price is None or size is None or ts is None:
        return None
    side = str(raw.get("side") or raw.get("takerSide") or "").strip().upper()
    market = str(
        raw.get("market") or raw.get("slug") or raw.get("conditionId") or asset_id
    )
    return PmTrade(
        wallet=str(wallet),
        market=market,
        asset_id=str(asset_id),
        side=side,
        price=price,
        size=size,
        timestamp=ts,
        tx_hash=(str(raw["transactionHash"]) if raw.get("transactionHash") else None),
    )


class PolymarketDataApiClient:
    """Read-only paginated trade-history client. No auth."""

    source: str = "polymarket_data_api"

    def __init__(
        self,
        *,
        base_url: str = _DEFAULT_BASE_URL,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
        user_agent: str = _DEFAULT_USER_AGENT,
        page_limit: int = _DEFAULT_PAGE_LIMIT,
        max_pages: int = _DEFAULT_MAX_PAGES,
        time_provider: Callable[[], datetime] | None = None,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._http_client = http_client
        self._owns_http_client = http_client is None
        self._timeout = timeout_seconds
        self._user_agent = user_agent
        self._page_limit = page_limit
        self._max_pages = max_pages
        self._now = time_provider or (lambda: datetime.now(UTC))

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                timeout=self._timeout,
                headers={"User-Agent": self._user_agent},
                follow_redirects=True,
            )
            self._owns_http_client = True
        return self._http_client

    async def aclose(self) -> None:
        if self._http_client is not None and self._owns_http_client:
            await self._http_client.aclose()
            self._http_client = None

    async def iter_trades(
        self, *, market: str | None = None
    ) -> list[PmTrade]:
        """Page through trades (optionally filtered to one market).
        Returns [] on transient failure (logged WARNING; never raises).
        Bounded by `max_pages` so a bulk pull cannot run away."""
        client = self._ensure_client()
        out: list[PmTrade] = []
        for page in range(self._max_pages):
            params: dict[str, str] = {
                "limit": str(self._page_limit),
                "offset": str(page * self._page_limit),
            }
            if market:
                params["market"] = market
            try:
                resp = await client.get(f"{self._base}{_TRADES_PATH}", params=params)
                resp.raise_for_status()
                body = resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                _log.warning(
                    "data_api_trades_failed base=%s page=%d err=%s",
                    self._base, page, exc,
                )
                break
            rows = body if isinstance(body, list) else body.get("data") or []
            if not rows:
                break
            for raw in rows:
                if not isinstance(raw, dict):
                    continue
                t = parse_trade(raw)
                if t is not None:
                    out.append(t)
            if len(rows) < self._page_limit:
                break
        return out


__all__ = ["PmTrade", "PolymarketDataApiClient", "parse_trade"]

"""Read-only Polymarket CLOB order-book client (Research Track A).

The CLOB (`https://clob.polymarket.com`) exposes public order-book
**reads with no authentication** — auth is only needed to *place*
orders. Per `docs/08-polymarket-integration.md → API surface → CLOB
API` and `docs/research/track-a-structural-arbitrage.md §3.2` we need
true L2 depth (not Gamma's last-trade price) to compute a
friction-realistic negative-spread edge.

Endpoint used: ``GET {base}/book?token_id=<erc1155-token-id>`` →
``{"bids": [{price,size}...], "asks": [{price,size}...]}``. The path is
a module constant so a future API change is a one-line edit; the client
degrades gracefully (log + return None) on any transient failure,
mirroring the feed-client convention so a recorder loop never dies on a
single bad request.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx
from pydantic import BaseModel, Field

_log = logging.getLogger(__name__)

_DEFAULT_BASE_URL = "https://clob.polymarket.com"
_DEFAULT_USER_AGENT = "thabrew/0.1 (+https://github.com/dthabrew/thabrew)"
_DEFAULT_TIMEOUT_SECONDS = 10.0
_BOOK_PATH = "/book"


class BookLevel(BaseModel):
    price: float
    size: float


class OrderBook(BaseModel):
    token_id: str
    bids: list[BookLevel] = Field(default_factory=list)  # descending price
    asks: list[BookLevel] = Field(default_factory=list)  # ascending price

    def best_ask(self) -> BookLevel | None:
        return min(self.asks, key=lambda lv: lv.price) if self.asks else None

    def best_bid(self) -> BookLevel | None:
        return max(self.bids, key=lambda lv: lv.price) if self.bids else None

    def depth_usd_at_or_below(self, price: float) -> float:
        """USDC available to BUY at ask ≤ `price` (Track A §3.2 depth
        check — quote-edge is meaningless without fillable depth)."""
        return sum(lv.price * lv.size for lv in self.asks if lv.price <= price)


def _coerce_levels(raw: Any) -> list[BookLevel]:
    if not isinstance(raw, list):
        return []
    out: list[BookLevel] = []
    for lv in raw:
        if not isinstance(lv, dict):
            continue
        try:
            out.append(BookLevel(price=float(lv["price"]), size=float(lv["size"])))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def parse_order_book(token_id: str, raw: dict[str, Any]) -> OrderBook:
    """Pure + sync — fixture-testable with zero network."""
    return OrderBook(
        token_id=token_id,
        bids=_coerce_levels(raw.get("bids")),
        asks=_coerce_levels(raw.get("asks")),
    )


class PolymarketClobReadClient:
    """Read-only L2 order-book client. No auth (reads are public)."""

    source: str = "polymarket_clob"

    def __init__(
        self,
        *,
        base_url: str = _DEFAULT_BASE_URL,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
        user_agent: str = _DEFAULT_USER_AGENT,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._http_client = http_client
        self._owns_http_client = http_client is None
        self._timeout = timeout_seconds
        self._user_agent = user_agent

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

    async def fetch_book(self, token_id: str) -> OrderBook | None:
        """Return the L2 book for one outcome token, or None on any
        transient failure (logged WARNING; never raises)."""
        client = self._ensure_client()
        try:
            resp = await client.get(
                f"{self._base}{_BOOK_PATH}", params={"token_id": token_id}
            )
            resp.raise_for_status()
            body = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            _log.warning("clob_book_failed token=%s err=%s", token_id, exc)
            return None
        if not isinstance(body, dict):
            _log.warning("clob_book_bad_shape token=%s", token_id)
            return None
        return parse_order_book(token_id, body)


__all__ = [
    "BookLevel",
    "OrderBook",
    "PolymarketClobReadClient",
    "parse_order_book",
]

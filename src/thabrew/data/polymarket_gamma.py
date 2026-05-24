"""Read-only Polymarket Gamma API client (Research Track A).

Gamma (`https://gamma-api.polymarket.com`) is the market-metadata API.
**No auth, no keys, no capital** — pure public reads, per
`docs/08-polymarket-integration.md → API surface → Gamma API` and
`docs/research/track-a-structural-arbitrage.md §8`.

Scope here is deliberately narrow: fetch the active binary-market
universe and shape it into a typed `GammaMarket` the structural-arb
recorder can filter against the canonical risk rules
(`docs/03-risk-rules.md` Part B: 24h volume >= $50k, resolution window
1h-180d). Order-book depth is a separate concern (`polymarket_clob.py`).

Conventions mirror `data/feeds/coindesk.py`: lazy `httpx.AsyncClient`,
injectable for tests, `aclose()`, defensive log-and-return on transient
network errors, module-constant defaults (no new settings keys for a
no-auth endpoint).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
from pydantic import BaseModel, Field

_log = logging.getLogger(__name__)

_DEFAULT_BASE_URL = "https://gamma-api.polymarket.com"
_DEFAULT_USER_AGENT = "thabrew/0.1 (+https://github.com/dthabrew/thabrew)"
_DEFAULT_TIMEOUT_SECONDS = 15.0
# Gamma paginates; cap pages so a runaway loop can't hammer the API.
_DEFAULT_PAGE_LIMIT = 100
_DEFAULT_MAX_PAGES = 20


class GammaMarket(BaseModel):
    """Typed slice of a Gamma market — only the fields Track A needs."""

    slug: str
    question: str
    # On-chain CTF condition id (bytes32 hex) — needed to redeem resolved
    # winners on-chain (audit CR4). Empty when Gamma omits it.
    condition_id: str = ""
    # CLOB ERC-1155 token ids for the two binary outcomes, [YES, NO].
    token_ids: list[str] = Field(default_factory=list)
    # Best last-trade / mid prices Gamma reports, [YES, NO]; may be empty
    # for illiquid markets. The recorder uses CLOB books for true asks;
    # these are only a cheap pre-filter.
    outcome_prices: list[float] = Field(default_factory=list)
    volume_24h_usd: float | None = None
    end_date: datetime | None = None
    closed: bool = False
    active: bool = True

    def is_binary(self) -> bool:
        return len(self.token_ids) == 2


def _parse_dt(raw: Any) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        # Gamma emits ISO-8601, often Zulu. Normalise to aware UTC.
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def _parse_float_list(raw: Any) -> list[float]:
    # Gamma returns these as a JSON-encoded string OR a list depending on
    # endpoint/version. Be liberal: accept list[...] or "[...]".
    if isinstance(raw, str):
        raw = raw.strip()
        if raw.startswith("[") and raw.endswith("]"):
            raw = raw[1:-1]
            parts = [p.strip().strip('"').strip("'") for p in raw.split(",") if p.strip()]
        else:
            parts = [raw]
    elif isinstance(raw, list):
        parts = raw
    else:
        return []
    out: list[float] = []
    for p in parts:
        try:
            out.append(float(p))
        except (TypeError, ValueError):
            return []
    return out


def _parse_str_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw]
    if isinstance(raw, str):
        s = raw.strip()
        if s.startswith("[") and s.endswith("]"):
            s = s[1:-1]
            return [p.strip().strip('"').strip("'") for p in s.split(",") if p.strip()]
        return [s] if s else []
    return []


def parse_gamma_market(raw: dict[str, Any]) -> GammaMarket | None:
    """Shape one raw Gamma market dict into `GammaMarket`.

    Returns None for rows we can't use (no slug). Pure + sync so it is
    unit-testable against a fixture with zero network.
    """
    slug = raw.get("slug") or raw.get("market_slug")
    if not slug:
        return None
    return GammaMarket(
        slug=str(slug),
        question=str(raw.get("question") or raw.get("title") or "").strip(),
        condition_id=str(raw.get("conditionId") or raw.get("condition_id") or "").strip(),
        token_ids=_parse_str_list(raw.get("clobTokenIds") or raw.get("token_ids")),
        outcome_prices=_parse_float_list(raw.get("outcomePrices") or raw.get("outcome_prices")),
        volume_24h_usd=_coerce_float(raw.get("volume24hr") or raw.get("volume_24h")),
        end_date=_parse_dt(raw.get("endDate") or raw.get("end_date_iso")),
        closed=bool(raw.get("closed", False)),
        active=bool(raw.get("active", True)),
    )


def _coerce_float(raw: Any) -> float | None:
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


class PolymarketGammaClient:
    """Read-only Gamma market-universe client. No auth."""

    source: str = "polymarket_gamma"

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

    async def fetch_active_markets(self) -> list[GammaMarket]:
        """Page through active, open markets. Returns [] on transient
        network failure (logged WARNING) — never raises for that, per
        the feed-client convention."""
        client = self._ensure_client()
        out: list[GammaMarket] = []
        for page in range(self._max_pages):
            params = {
                "active": "true",
                "closed": "false",
                "limit": str(self._page_limit),
                "offset": str(page * self._page_limit),
            }
            try:
                resp = await client.get(f"{self._base}/markets", params=params)
                resp.raise_for_status()
                body = resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                _log.warning(
                    "gamma_fetch_failed base=%s page=%d err=%s",
                    self._base, page, exc,
                )
                break
            rows = body if isinstance(body, list) else body.get("data") or []
            if not rows:
                break
            for raw in rows:
                if not isinstance(raw, dict):
                    continue
                m = parse_gamma_market(raw)
                if m is not None:
                    out.append(m)
            if len(rows) < self._page_limit:
                break
        return out

    async def fetch_market(self, slug: str) -> GammaMarket | None:
        """Fetch a single market by slug **including resolved/closed ones**
        (no ``closed`` filter), so the reconciler can detect resolution and
        read the winning ``outcome_prices``. Returns None on miss or transient
        failure (logged WARNING) — never raises, per the feed convention."""
        client = self._ensure_client()
        params = {"slug": slug, "limit": "1"}
        try:
            resp = await client.get(f"{self._base}/markets", params=params)
            resp.raise_for_status()
            body = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            _log.warning(
                "gamma_fetch_market_failed base=%s slug=%s err=%s",
                self._base, slug, exc,
            )
            return None
        rows = body if isinstance(body, list) else body.get("data") or []
        for raw in rows:
            if isinstance(raw, dict):
                m = parse_gamma_market(raw)
                if m is not None and m.slug == slug:
                    return m
        return None


__all__ = ["GammaMarket", "PolymarketGammaClient", "parse_gamma_market"]

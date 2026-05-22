"""X API v2 recent-search fetcher — backend for the X catalyst feed when the
operator has X-API pay-per-use credit (POLYMARKET-STRATEGY §3).

Implements `XSearchFetcher` against the verified endpoint
`GET https://api.x.com/2/tweets/search/recent` (last-7-days search, Bearer
auth, ~$0.005 per post read on pay-per-use). Unlike Grok's agentic x_search,
this returns **structured tweets directly**, so parsing is clean. The query
string from `build_x_query` is already valid X-API-v2 search syntax
(`(from:a OR from:b) (cpi OR "rate cut")`).

Cost control lives in two places the operator tunes: the feed's poll
**throttle** (how often we call) and **max_results** (how many posts per call,
each a billed read). Both default low. All HTTP is isolated here so the feed
stays network-free + unit-tested; this module is MockTransport-tested with no
token.

Dormant by design: only constructed when `X_API_BEARER_TOKEN` is set.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import httpx

from thabrew.data.feeds.x_catalyst import XPost

_log = logging.getLogger(__name__)

_DEFAULT_BASE_URL = "https://api.x.com"
_SEARCH_PATH = "/2/tweets/search/recent"
_DEFAULT_TIMEOUT_SECONDS = 30.0


class XApiV2Fetcher:
    """`XSearchFetcher` backed by the X API v2 recent-search endpoint."""

    def __init__(
        self,
        *,
        bearer_token: str,
        base_url: str = _DEFAULT_BASE_URL,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if not bearer_token:
            raise ValueError("XApiV2Fetcher requires a bearer_token")
        self._bearer = bearer_token
        self._base = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._http_client = http_client
        self._owns_http_client = http_client is None

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=self._timeout)
            self._owns_http_client = True
        return self._http_client

    async def aclose(self) -> None:
        if self._http_client is not None and self._owns_http_client:
            await self._http_client.aclose()
            self._http_client = None

    async def search(
        self, query: str, *, since: datetime, max_results: int
    ) -> list[XPost]:
        """Run one recent-search and return parsed posts. Raises on
        transport/HTTP error (the feed's poll() catches + returns [])."""
        # X API requires max_results in [10, 100]; clamp (each post is a
        # billed read, so the feed keeps this low for cost).
        capped = max(10, min(int(max_results), 100))
        params = {
            "query": query,
            "max_results": str(capped),
            "start_time": since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "tweet.fields": "created_at,author_id",
            "expansions": "author_id",
            "user.fields": "username",
        }
        client = self._ensure_client()
        resp = await client.get(
            f"{self._base}{_SEARCH_PATH}", params=params,
            headers={"Authorization": f"Bearer {self._bearer}"},
        )
        resp.raise_for_status()
        return _parse_search(resp.json())


def _parse_search(payload: Any) -> list[XPost]:
    """Map an X-API-v2 recent-search payload into XPosts. Defensive: a missing
    field skips that post, never raises."""
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if not isinstance(data, list):
        return []
    users: dict[str, str] = {}
    includes = payload.get("includes")
    if isinstance(includes, dict):
        for u in includes.get("users") or []:
            if isinstance(u, dict) and u.get("id"):
                users[str(u["id"])] = str(u.get("username") or "")
    out: list[XPost] = []
    for t in data:
        if not isinstance(t, dict):
            continue
        text = str(t.get("text") or "").strip()
        pid = str(t.get("id") or "").strip()
        if not text or not pid:
            continue
        author = users.get(str(t.get("author_id") or "")) or None
        url = f"https://x.com/{author}/status/{pid}" if author else None
        out.append(XPost(
            id=pid, text=text,
            created_at=_parse_ts(t.get("created_at")) or datetime.now(UTC),
            author=author, url=url,
        ))
    return out


def _parse_ts(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


__all__ = ["XApiV2Fetcher"]

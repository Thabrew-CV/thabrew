"""Generic RSS news feed client.

One implementation class, configurable via constructor:

  RSSNewsFeed(source="cointelegraph",
              url="https://cointelegraph.com/rss")

Same `FeedClient` protocol as `CoinDeskRSSFeed`. Same dedup, same
age-filter, same parse-in-thread, same transient-error behavior.

Created during the Phase A volume boost (2026-05) so adding the
4 sister sources (Decrypt, CoinTelegraph, The Block, Bitcoin
Magazine, CryptoSlate) is a single line of wiring each instead of
five near-identical 250-line files.

`CoinDeskRSSFeed` remains its own module for backward compatibility
with existing tests + the existing `source="coindesk"` tag the
dashboard renders against.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import feedparser
import httpx

from thabrew.llm.schemas import FeedItem

_log = logging.getLogger(__name__)


_DEFAULT_USER_AGENT = "thabrew/0.1 (+https://github.com/Thabrew-CV/thabrew)"
_DEFAULT_TIMEOUT_SECONDS = 15.0
_DEFAULT_MAX_AGE = timedelta(minutes=60)
_DEDUP_WINDOW_SIZE = 500


class RSSNewsFeed:
    """Generic RSS news feed. Polls one URL, emits FeedItems."""

    def __init__(
        self,
        *,
        source: str,
        url: str,
        http_client: httpx.AsyncClient | None = None,
        max_age: timedelta = _DEFAULT_MAX_AGE,
        time_provider: Callable[[], datetime] | None = None,
        user_agent: str = _DEFAULT_USER_AGENT,
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if not source:
            raise ValueError("source tag must be a non-empty string")
        if not url:
            raise ValueError("url must be a non-empty string")
        self.source = source
        self._url = url
        self._max_age = max_age
        self._now = time_provider or (lambda: datetime.now(UTC))
        self._user_agent = user_agent
        self._timeout = timeout_seconds
        self._http_client = http_client
        self._owns_http_client = http_client is None
        self._seen: deque[str] = deque(maxlen=_DEDUP_WINDOW_SIZE)
        self._seen_set: set[str] = set()

    # ── Lifecycle ──────────────────────────────────────────────────────────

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

    # ── Polling ────────────────────────────────────────────────────────────

    async def poll(self) -> list[FeedItem]:
        """Fetch, parse, emit FeedItems for new entries.

        Transient errors return [] (logged, never raised). Hard config
        errors are surfaced at construction time, not poll time, so
        operators see them as a startup failure instead of silent
        zero-emit.
        """
        try:
            raw = await self._fetch_bytes()
        except httpx.HTTPError as exc:
            _log.warning(
                "rss_fetch_failed source=%s url=%s err=%s",
                self.source, self._url, exc,
            )
            return []

        try:
            parsed = await asyncio.to_thread(feedparser.parse, raw)
        except Exception as exc:  # pragma: no cover
            _log.warning(
                "rss_parse_failed source=%s err=%s", self.source, exc,
            )
            return []

        if parsed.get("bozo"):
            _log.warning(
                "rss_bozo source=%s url=%s reason=%s",
                self.source, self._url, parsed.get("bozo_exception"),
            )

        entries = parsed.get("entries") or []
        now = self._now()
        cutoff = now - self._max_age

        out: list[FeedItem] = []
        for entry in entries:
            item = self._entry_to_item(entry, now=now, cutoff=cutoff)
            if item is None:
                continue
            out.append(item)
            self._remember(item.id)
        return out

    # ── Internal ───────────────────────────────────────────────────────────

    async def _fetch_bytes(self) -> bytes:
        client = self._ensure_client()
        response = await client.get(self._url)
        response.raise_for_status()
        return response.content

    def _entry_to_item(
        self, entry: Any, *, now: datetime, cutoff: datetime,
    ) -> FeedItem | None:
        entry_id = self._pick_id(entry)
        if not entry_id:
            return None
        # Cross-source dedup namespace: prefix with source so the same
        # URL appearing in two RSS aggregators doesn't collide. The
        # `seen_ids` container the scanner manages is per-feed though,
        # so this prefix is belt-and-braces.
        dedup_key = f"{self.source}::{entry_id}"
        if dedup_key in self._seen_set:
            return None

        ts = self._pick_timestamp(entry)
        if ts is None:
            _log.info("rss_missing_timestamp source=%s id=%s", self.source, entry_id)
            ts = now
        if ts < cutoff:
            return None

        title = (entry.get("title") or "").strip()
        summary = (entry.get("summary") or "").strip()
        content = self._compose_content(title, summary)
        if not content:
            return None

        url = entry.get("link") or None

        # Note: emitted FeedItem.id is the raw entry id (NOT the dedup
        # key) so the cross-feed pre-filter still sees collisions
        # cleanly when multiple sources cover the same wire story.
        return FeedItem(
            id=entry_id,
            type="news",
            timestamp=ts,
            symbols=[],
            content=content,
            source=self.source,
            url=url,
        )

    @staticmethod
    def _pick_id(entry: Any) -> str:
        for key in ("id", "guid", "link"):
            val = entry.get(key)
            if val:
                return str(val)
        return ""

    @staticmethod
    def _pick_timestamp(entry: Any) -> datetime | None:
        for key in ("published_parsed", "updated_parsed"):
            parsed = entry.get(key)
            if parsed is None:
                continue
            try:
                return datetime(
                    parsed.tm_year, parsed.tm_mon, parsed.tm_mday,
                    parsed.tm_hour, parsed.tm_min, parsed.tm_sec,
                    tzinfo=UTC,
                )
            except (ValueError, AttributeError):
                continue
        return None

    @staticmethod
    def _compose_content(title: str, summary: str) -> str:
        if title and summary:
            return f"{title}. {summary}"
        return title or summary

    def _remember(self, entry_id: str) -> None:
        dedup_key = f"{self.source}::{entry_id}"
        if len(self._seen) == _DEDUP_WINDOW_SIZE:
            evicted = self._seen[0]
            self._seen_set.discard(evicted)
        self._seen.append(dedup_key)
        self._seen_set.add(dedup_key)


# ────────────────────────────────────────────────────────────────────────────
# Pre-wired sources — free RSS, no API keys. URLs verified 2026-05.
# Adding/removing sources here is the one place to touch.
# ────────────────────────────────────────────────────────────────────────────


_SOURCES: dict[str, str] = {
    # Original 5 (bitcoinmagazine removed 2026-05 — was returning 403
    # Forbidden from operator's region; not worth the log noise).
    "cointelegraph":    "https://cointelegraph.com/rss",
    "decrypt":          "https://decrypt.co/feed",
    "theblock":         "https://www.theblock.co/rss.xml",
    "cryptoslate":      "https://cryptoslate.com/feed/",
    # Aggressive volume-boost 2026-05-21 — 5 additional sources to push
    # news coverage from ~100 items/day to ~200+, increase the rate of
    # high-conviction signal events the scanner catches.
    "coingape":         "https://coingape.com/feed/",
    "utoday":           "https://u.today/rss",
    "bitcoinist":       "https://bitcoinist.com/feed/",
    "cryptobriefing":   "https://cryptobriefing.com/feed/",
    "newsbtc":          "https://www.newsbtc.com/feed/",
}


def build_default_feeds(
    *,
    http_client: httpx.AsyncClient | None = None,
    max_age: timedelta = _DEFAULT_MAX_AGE,
    time_provider: Callable[[], datetime] | None = None,
) -> list[RSSNewsFeed]:
    """Construct one RSSNewsFeed per pre-wired source.

    Used by `main.py` to wire all 5 supplemental feeds in one call.
    Each feed manages its own dedup window so they don't interfere.
    """
    return [
        RSSNewsFeed(
            source=src, url=url,
            http_client=http_client, max_age=max_age,
            time_provider=time_provider,
        )
        for src, url in _SOURCES.items()
    ]


__all__ = ["RSSNewsFeed", "build_default_feeds"]

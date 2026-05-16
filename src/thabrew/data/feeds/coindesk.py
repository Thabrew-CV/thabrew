"""CoinDesk RSS feed client.

Polls https://www.coindesk.com/arc/outboundfeeds/rss/. Unauth, free.

Per `docs/05-api-integrations.md → News / Social / On-chain sources →
CoinDesk + The Block RSS`.

Flow per `poll()`:

  1. Fetch the feed bytes via `httpx.AsyncClient.get`.
  2. Parse via `feedparser.parse(bytes)` in a worker thread (the parse
     itself is sync and CPU-cheap, but blocking; `asyncio.to_thread`
     keeps the event loop responsive).
  3. For each entry, derive a stable `id` (entry.id / entry.guid /
     entry.link in that order), check the dedup window, drop if seen
     before or older than `max_age`, otherwise emit a FeedItem.
  4. Cap the dedup window at `_DEDUP_WINDOW_SIZE` items (FIFO) so
     in-memory growth stays bounded across long-lived runs.

The CoinDesk RSS doesn't tag entries with cryptocurrency symbols;
`symbols=[]` on every emitted FeedItem and the LLM is expected to
infer them from `content`. Step 7's pre-LLM filter will gain symbol
extraction; for now the empty list is the honest signal.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import feedparser
import httpx

from thabrew.data.feeds.base import FeedFetchError
from thabrew.llm.schemas import FeedItem

_log = logging.getLogger(__name__)


_DEFAULT_URL = "https://www.coindesk.com/arc/outboundfeeds/rss/"
_DEFAULT_USER_AGENT = "thabrew/0.1 (+https://github.com/dthabrew/thabrew)"
_DEFAULT_TIMEOUT_SECONDS = 15.0
_DEFAULT_MAX_AGE = timedelta(minutes=60)
# Dedup buffer cap. ~24 hours of CoinDesk volume at ~50 items/day fits
# comfortably; the cap exists only to bound in-memory growth.
_DEDUP_WINDOW_SIZE = 500


class CoinDeskRSSFeed:
    """RSS feed client. Conforms to `FeedClient` Protocol."""

    source: str = "coindesk"

    def __init__(
        self,
        *,
        url: str = _DEFAULT_URL,
        http_client: httpx.AsyncClient | None = None,
        max_age: timedelta = _DEFAULT_MAX_AGE,
        time_provider: Callable[[], datetime] | None = None,
        user_agent: str = _DEFAULT_USER_AGENT,
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._url = url
        self._max_age = max_age
        self._now = time_provider or (lambda: datetime.now(UTC))
        self._user_agent = user_agent
        self._timeout = timeout_seconds
        # Lazily constructed unless the caller injects one for tests.
        self._http_client = http_client
        self._owns_http_client = http_client is None
        # FIFO-bounded dedup. We track full ids (URLs typically ~80
        # chars), so 500 ids is ~50KB max — trivial.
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
        """Fetch, parse, and emit FeedItems for new entries.

        Returns an empty list on transient network failure (logged at
        WARNING; raise FeedFetchError only for unrecoverable errors
        the scanner should surface to telemetry).
        """
        try:
            raw = await self._fetch_bytes()
        except httpx.HTTPError as exc:
            _log.warning(
                "coindesk_rss_fetch_failed url=%s err=%s",
                self._url, exc,
            )
            return []

        try:
            parsed = await asyncio.to_thread(feedparser.parse, raw)
        except Exception as exc:  # pragma: no cover - defensive
            _log.warning("coindesk_rss_parse_failed err=%s", exc)
            return []

        if parsed.get("bozo"):
            # feedparser flags malformed feeds but still tries to
            # extract entries — log but continue.
            _log.warning(
                "coindesk_rss_bozo url=%s reason=%s",
                self._url, parsed.get("bozo_exception"),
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

    # ── Internal: HTTP + parsing ───────────────────────────────────────────

    async def _fetch_bytes(self) -> bytes:
        client = self._ensure_client()
        response = await client.get(self._url)
        response.raise_for_status()
        return response.content

    def _entry_to_item(
        self,
        entry: Any,
        *,
        now: datetime,
        cutoff: datetime,
    ) -> FeedItem | None:
        # 1. Stable id (dedup key).
        entry_id = self._pick_id(entry)
        if not entry_id:
            return None  # unidentifiable — can't dedup, drop
        if entry_id in self._seen_set:
            return None

        # 2. Timestamp + age filter.
        ts = self._pick_timestamp(entry)
        if ts is None:
            # Feedparser sometimes can't parse the date — keep the item
            # but stamp `now` so it gets through the age filter and the
            # LLM still sees it. Log so we know if the source's date
            # format breaks.
            _log.info("coindesk_rss_missing_timestamp id=%s", entry_id)
            ts = now
        if ts < cutoff:
            return None

        # 3. Content. Combine title + summary so the LLM has both the
        # headline and the abstract.
        title = (entry.get("title") or "").strip()
        summary = (entry.get("summary") or "").strip()
        content = self._compose_content(title, summary)
        if not content:
            return None  # dropped — nothing for the LLM to read

        url = entry.get("link") or None

        return FeedItem(
            id=entry_id,
            type="news",
            timestamp=ts,
            symbols=[],  # CoinDesk RSS doesn't tag symbols
            content=content,
            source=self.source,
            url=url,
        )

    @staticmethod
    def _pick_id(entry: Any) -> str:
        # feedparser exposes entry.id when <guid> is present; otherwise
        # fall back to <link>. We never want a generated/random id —
        # that breaks dedup.
        for key in ("id", "guid", "link"):
            val = entry.get(key)
            if val:
                return str(val)
        return ""

    @staticmethod
    def _pick_timestamp(entry: Any) -> datetime | None:
        # feedparser parses RSS dates into a `time.struct_time` on
        # `*_parsed` keys. published_parsed is preferred; updated_parsed
        # is the fallback.
        for key in ("published_parsed", "updated_parsed"):
            parsed = entry.get(key)
            if parsed is None:
                continue
            try:
                # struct_time from feedparser is always UTC (it converts
                # internally). Build a tz-aware datetime in UTC.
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
        # The deque is bounded; when it's full, the leftmost id is
        # evicted automatically. Mirror evictions in the set.
        if len(self._seen) == _DEDUP_WINDOW_SIZE:
            evicted = self._seen[0]
            self._seen_set.discard(evicted)
        self._seen.append(entry_id)
        self._seen_set.add(entry_id)


# Pin the import even though we don't use it directly — keeps the
# module compatible with strict-import checkers if the file is later
# vendored.
_ = timezone

__all__ = ["CoinDeskRSSFeed", "FeedFetchError"]

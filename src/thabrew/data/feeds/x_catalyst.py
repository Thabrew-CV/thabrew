"""X (Twitter) catalyst feed for the LLM router (POLYMARKET-STRATEGY §3).

Prediction markets price real-world events that **break on X first** — a
politician's post, an exchange announcement, a breaking headline — and the
Polymarket crowd is often slower to re-price than crypto traders. So X is a
lean *catalyst* source feeding the router we already run, exactly like the RSS
feeds (avenues A/B/H), measured on the leads→proposal funnel.

This module is the feed; it is **fetcher-agnostic**. All live-API contact is
isolated behind the `XSearchFetcher` adapter (mirrors the `_ClobLike` pattern
on Polymarket), so:

  * the feed logic — query building, dedup, age-filter, FeedItem mapping — is
    fully unit-testable with a fake fetcher and **zero network**;
  * the live adapter (X API v2 vs Grok/xAI) is a one-class wire-up that lands
    **after the §8 live-API verification pass** (pricing/endpoints were on the
    [VERIFY] list when this was written);
  * with no X/Grok credential set the feed is simply never constructed
    (`build_x_catalyst_feed` returns None) — dormant, the live HL+RSS stack
    unaffected, no spend.

`FeedClient` contract (data/feeds/base.py): construct lazily, never raise from
`poll()` on transient errors (log + return []), hard config errors raise once.
"""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol, runtime_checkable

from pydantic import BaseModel

from thabrew.llm.schemas import FeedItem

_log = logging.getLogger(__name__)

_DEFAULT_MAX_AGE = timedelta(minutes=60)
_DEDUP_WINDOW_SIZE = 500
_DEFAULT_MAX_RESULTS = 50
# Cost throttle: the scanner polls every ~90s, but each X poll is a paid Grok
# x_search call (~$5/1k). Only actually hit Grok every this-many seconds; poll()
# returns [] cheaply in between. 300s caps spend ~3-5x below the scan cadence.
_DEFAULT_MIN_POLL_INTERVAL = timedelta(seconds=300)
# On each poll we fetch only posts since the last SUCCESSFUL fetch (so
# high-frequency polling pays per post once, not once-per-tick). A small
# overlap back from that mark guards against boundary gaps; dedup drops the
# repeats.
_FETCH_OVERLAP = timedelta(seconds=30)


class XPost(BaseModel):
    """One post returned by an `XSearchFetcher`. Plain types only — no
    SDK/API classes leak past the adapter boundary."""

    id: str
    text: str
    created_at: datetime
    author: str | None = None
    url: str | None = None


@runtime_checkable
class XSearchFetcher(Protocol):
    """The narrow surface the feed needs from whatever backs X access (the
    X API v2 recent-search endpoint, or Grok's real-time X tool). The real
    adapter converts these to API calls; tests implement it directly."""

    async def search(
        self, query: str, *, since: datetime, max_results: int
    ) -> list[XPost]:
        """Return recent posts matching ``query`` newer than ``since``."""
        ...

    async def aclose(self) -> None:
        """Close any underlying HTTP session. Idempotent."""
        ...


def build_x_query(
    watchlist: list[str] | None, keywords: list[str] | None
) -> str:
    """Compose a recent-search query from a handle watchlist + keywords.

    ``(from:alice OR from:bob) (cpi OR "rate cut")`` — handles are an
    author filter, keywords a topic filter; either group may be empty.
    Pure + deterministic. Returns "" when both are empty (caller skips).
    """
    handles = [h.lstrip("@").strip() for h in (watchlist or []) if h.strip()]
    terms = [k.strip() for k in (keywords or []) if k.strip()]
    parts: list[str] = []
    if handles:
        parts.append("(" + " OR ".join(f"from:{h}" for h in handles) + ")")
    if terms:
        quoted = [f'"{t}"' if " " in t else t for t in terms]
        parts.append("(" + " OR ".join(quoted) + ")")
    return " ".join(parts)


class XCatalystFeed:
    """Async-pollable X catalyst source. Emits ``type="social"`` FeedItems
    for new posts from a curated watchlist + keyword set."""

    source = "x"

    def __init__(
        self,
        *,
        fetcher: XSearchFetcher,
        watchlist: list[str] | None = None,
        keywords: list[str] | None = None,
        max_age: timedelta = _DEFAULT_MAX_AGE,
        max_results: int = _DEFAULT_MAX_RESULTS,
        min_poll_interval: timedelta = _DEFAULT_MIN_POLL_INTERVAL,
        daily_budget_usd: float = 5.0,
        hard_cap_usd: float = 10.0,
        cost_per_post_usd: float = 0.005,
        on_spend: Callable[[float], Awaitable[None]] | None = None,
        time_provider: Callable[[], datetime] | None = None,
    ) -> None:
        if fetcher is None:  # credential-gated upstream; defensive here
            raise ValueError("XCatalystFeed requires a fetcher")
        if not (watchlist or keywords):
            raise ValueError(
                "XCatalystFeed needs a watchlist and/or keywords to search"
            )
        self._fetcher = fetcher
        self._watchlist = watchlist or []
        self._keywords = keywords or []
        self._max_age = max_age
        self._max_results = max_results
        self._min_poll_interval = min_poll_interval
        self._daily_budget_usd = daily_budget_usd
        self._hard_cap_usd = hard_cap_usd
        self._cost_per_post_usd = cost_per_post_usd
        self._on_spend = on_spend
        self._now = time_provider or (lambda: datetime.now(UTC))
        self._last_fetch_at: datetime | None = None
        self._last_success_at: datetime | None = None
        # Per-UTC-day X-API spend tracking (POLYMARKET-project cost cap).
        self._spend_date = self._now().date()
        self._spent_today_usd = 0.0
        self._soft_cap_warned = False
        self._hard_cap_logged = False
        self._last_persisted_cents = -1
        self._seen: deque[str] = deque(maxlen=_DEDUP_WINDOW_SIZE)
        self._seen_set: set[str] = set()

    @property
    def spent_today_usd(self) -> float:
        """Estimated X-API spend so far this UTC day (for the dashboard)."""
        return round(self._spent_today_usd, 4)

    def _roll_day(self, now: datetime) -> None:
        if now.date() != self._spend_date:
            self._spend_date = now.date()
            self._spent_today_usd = 0.0
            self._soft_cap_warned = False
            self._hard_cap_logged = False
            self._last_persisted_cents = -1

    async def poll(self) -> list[FeedItem]:
        """Fetch new posts since the last successful check, emit FeedItems.
        Transient errors return [] (logged, never raised).

        Cost shape: throttled to ``min_poll_interval`` between real calls, and
        **incremental** — each call asks only for posts since the last
        *successful* fetch (bounded by ``max_age`` on the first call / after a
        gap), so polling fast costs per-post-once, not per-tick. A failed fetch
        does not advance the success mark, so the next success backfills the
        gap (no posts lost)."""
        query = build_x_query(self._watchlist, self._keywords)
        if not query:  # pragma: no cover - guarded at construction
            return []
        now = self._now()
        if (
            self._last_fetch_at is not None
            and (now - self._last_fetch_at) < self._min_poll_interval
        ):
            return []
        # Daily X-API budget cap (POLYMARKET-project cost). Hard-stop polling
        # for the rest of the UTC day once spend hits the ceiling.
        self._roll_day(now)
        if self._spent_today_usd >= self._hard_cap_usd:
            if not self._hard_cap_logged:
                _log.warning(
                    "x_daily_hard_cap_reached spent=$%.2f cap=$%.2f — X feed "
                    "paused until UTC midnight",
                    self._spent_today_usd, self._hard_cap_usd,
                )
                self._hard_cap_logged = True
            return []
        self._last_fetch_at = now
        age_cutoff = now - self._max_age
        # Incremental window: only what's new since the last success (with a
        # small overlap), but never reach further back than max_age.
        if self._last_success_at is not None:
            fetch_since = max(self._last_success_at - _FETCH_OVERLAP, age_cutoff)
        else:
            fetch_since = age_cutoff
        try:
            posts = await self._fetcher.search(
                query, since=fetch_since, max_results=self._max_results,
            )
        except Exception as exc:
            _log.warning("x_fetch_failed query=%r err=%s", query, exc)
            return []
        self._last_success_at = now
        # Accrue estimated spend: the API bills per post RETURNED (pre-dedup).
        self._spent_today_usd += len(posts) * self._cost_per_post_usd
        if (
            not self._soft_cap_warned
            and self._spent_today_usd >= self._daily_budget_usd
        ):
            _log.warning(
                "x_daily_soft_cap_crossed spent=$%.2f budget=$%.2f (hard cap "
                "$%.2f) — X feed still running",
                self._spent_today_usd, self._daily_budget_usd, self._hard_cap_usd,
            )
            self._soft_cap_warned = True
        # Persist spend for the dashboard (separate process) when the cent
        # value changes — best-effort, never breaks the poll. Only when we
        # actually spent (posts returned), so we never persist a $0 row.
        if self._on_spend is not None and posts:
            cents = int(self._spent_today_usd * 100)
            if cents != self._last_persisted_cents:
                self._last_persisted_cents = cents
                try:
                    await self._on_spend(self._spent_today_usd)
                except Exception as exc:  # pragma: no cover - defensive
                    _log.error("x_spend_persist_failed err=%s", exc)

        out: list[FeedItem] = []
        for post in posts:
            item = self._post_to_item(post, now=now, cutoff=age_cutoff)
            if item is None:
                continue
            out.append(item)
            self._remember(post.id)
        return out

    def _post_to_item(
        self, post: XPost, *, now: datetime, cutoff: datetime,
    ) -> FeedItem | None:
        if not post.id or not (post.text or "").strip():
            return None
        if f"x::{post.id}" in self._seen_set:
            return None
        ts = post.created_at
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        if ts < cutoff:
            return None
        author = (post.author or "").lstrip("@").strip()
        content = f"@{author}: {post.text.strip()}" if author else post.text.strip()
        return FeedItem(
            id=post.id,
            type="social",
            timestamp=ts,
            symbols=[],
            content=content,
            source=self.source,
            url=post.url,
        )

    def _remember(self, post_id: str) -> None:
        key = f"x::{post_id}"
        if len(self._seen) == _DEDUP_WINDOW_SIZE:
            self._seen_set.discard(self._seen[0])
        self._seen.append(key)
        self._seen_set.add(key)

    async def aclose(self) -> None:
        await self._fetcher.aclose()


def _secret_value(val: object) -> str | None:
    """Read a settings credential whether it's a pydantic SecretStr or a str."""
    if val is None:
        return None
    get = getattr(val, "get_secret_value", None)
    return get() if callable(get) else str(val)


def _build_live_fetcher(
    settings: object, watchlist: list[str],
) -> XSearchFetcher | None:
    """Construct the live X-backed fetcher from settings, or None.

    Two interchangeable backends (we use whichever credential is present):
      1. **X API v2** recent-search — preferred when `X_API_BEARER_TOKEN` is
         set (uses X-API pay-per-use credit; returns structured tweets).
      2. **Grok (xAI) x_search** — when `GROK_API_KEY` is set instead.
    Both return XPosts behind the same interface; cost is bounded by the feed's
    throttle + max_results.
    """
    bearer = _secret_value(getattr(settings, "x_api_bearer_token", None))
    if bearer:
        from thabrew.data.feeds.x_api_fetcher import XApiV2Fetcher
        return XApiV2Fetcher(bearer_token=bearer)
    grok_key = _secret_value(getattr(settings, "grok_api_key", None))
    if grok_key:
        from thabrew.data.feeds.grok_x_fetcher import GrokXFetcher
        return GrokXFetcher(api_key=grok_key, allowed_x_handles=watchlist)
    return None


def build_x_catalyst_feed(
    settings: object,
    *,
    on_spend: Callable[[float], Awaitable[None]] | None = None,
    time_provider: Callable[[], datetime] | None = None,
) -> XCatalystFeed | None:
    """Construct the X feed from settings, or None when it must stay dormant.

    Returns None when the feed is disabled, no credential is set, no
    watchlist/keywords are configured, or — until the live fetcher adapter
    lands — when no fetcher can be built. Honest dormancy: a key alone does
    not activate it; the adapter is the final wire-up (§8). With X disabled
    (the default) the live HL + RSS stack is completely unaffected.
    """
    if not getattr(settings, "x_feed_enabled", False):
        return None
    has_cred = bool(
        getattr(settings, "grok_api_key", None)
        or getattr(settings, "x_api_bearer_token", None)
    )
    if not has_cred:
        _log.warning(
            "x_feed_enabled but no GROK_API_KEY / X_API_BEARER_TOKEN — skipping"
        )
        return None
    watchlist = [
        h.strip() for h in (getattr(settings, "x_watchlist", "") or "").split(",")
        if h.strip()
    ]
    keywords = [
        k.strip() for k in (getattr(settings, "x_keywords", "") or "").split(",")
        if k.strip()
    ]
    if not (watchlist or keywords):
        _log.warning(
            "x_feed_enabled but no X_WATCHLIST / X_KEYWORDS set — skipping"
        )
        return None
    fetcher = _build_live_fetcher(settings, watchlist)
    if fetcher is None:
        _log.warning(
            "x_feed_enabled but no usable fetcher (set GROK_API_KEY — §3). "
            "Feed stays dormant."
        )
        return None
    interval = float(getattr(settings, "x_poll_interval_seconds", 300.0) or 300.0)
    max_results = int(getattr(settings, "x_max_results", 10) or 10)
    return XCatalystFeed(
        fetcher=fetcher, watchlist=watchlist, keywords=keywords,
        max_results=max_results,
        min_poll_interval=timedelta(seconds=max(60.0, interval)),
        daily_budget_usd=float(getattr(settings, "x_daily_budget_usd", 5.0) or 5.0),
        hard_cap_usd=float(getattr(settings, "x_daily_hard_cap_usd", 10.0) or 10.0),
        cost_per_post_usd=float(
            getattr(settings, "x_cost_per_post_usd", 0.005) or 0.005
        ),
        on_spend=on_spend,
        time_provider=time_provider,
    )


__all__ = [
    "XCatalystFeed",
    "XPost",
    "XSearchFetcher",
    "build_x_catalyst_feed",
    "build_x_query",
]

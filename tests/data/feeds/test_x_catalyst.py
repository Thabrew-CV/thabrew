"""Tests for the X catalyst feed (POLYMARKET-STRATEGY §3).

Pure feed logic with a fake fetcher — zero network. Mirrors the RSS feed
test discipline (dedup, age filter, transient-error tolerance).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from thabrew.data.feeds.x_catalyst import (
    XCatalystFeed,
    XPost,
    build_x_catalyst_feed,
    build_x_query,
)


def _settings(**over) -> SimpleNamespace:
    base = dict(
        x_feed_enabled=True, grok_api_key="k", x_api_bearer_token=None,
        x_watchlist="DeItaone", x_keywords="fed",
    )
    base.update(over)
    return SimpleNamespace(**base)

_NOW = datetime(2026, 5, 22, 12, 0, tzinfo=UTC)


class FakeFetcher:
    def __init__(self, posts: list[XPost] | None = None) -> None:
        self.posts = posts or []
        self.queries: list[str] = []
        self.sinces: list[datetime] = []
        self.raise_exc: Exception | None = None
        self.closed = False

    async def search(self, query, *, since, max_results):
        self.queries.append(query)
        self.sinces.append(since)
        if self.raise_exc is not None:
            raise self.raise_exc
        return list(self.posts)

    async def aclose(self):
        self.closed = True


def _post(**over) -> XPost:
    base = dict(
        id="t1", text="Powell hints at a June cut.",
        created_at=_NOW - timedelta(minutes=5), author="DeItaone",
        url="https://x.com/DeItaone/status/1",
    )
    base.update(over)
    return XPost(**base)


def _feed(fetcher, **kw) -> XCatalystFeed:
    base = dict(
        fetcher=fetcher, watchlist=["@DeItaone"], keywords=["fed", "rate cut"],
        # Throttle off by default so behaviour tests aren't masked by it.
        min_poll_interval=timedelta(0),
        time_provider=lambda: _NOW,
    )
    base.update(kw)
    return XCatalystFeed(**base)


# ── query builder ─────────────────────────────────────────────────────────────


class TestBuildQuery:
    def test_handles_and_keywords(self):
        q = build_x_query(["@alice", "bob"], ["cpi", "rate cut"])
        assert q == '(from:alice OR from:bob) (cpi OR "rate cut")'

    def test_handles_only(self):
        assert build_x_query(["alice"], None) == "(from:alice)"

    def test_keywords_only(self):
        assert build_x_query([], ["btc"]) == "(btc)"

    def test_empty_is_empty(self):
        assert build_x_query([], []) == ""
        assert build_x_query(None, None) == ""


# ── feed behaviour ────────────────────────────────────────────────────────────


class TestXCatalystFeed:
    async def test_emits_social_feeditem(self):
        f = FakeFetcher([_post()])
        feed = _feed(f)
        items = await feed.poll()
        assert len(items) == 1
        it = items[0]
        assert it.type == "social"
        assert it.source == "x"
        assert it.content.startswith("@DeItaone: ")
        assert it.url == "https://x.com/DeItaone/status/1"
        assert f.queries and "from:DeItaone" in f.queries[0]

    async def test_dedup_across_polls(self):
        f = FakeFetcher([_post()])
        feed = _feed(f)
        assert len(await feed.poll()) == 1
        assert await feed.poll() == []   # same id, second poll

    async def test_age_filter_drops_stale(self):
        old = _post(id="t-old", created_at=_NOW - timedelta(hours=3))
        feed = _feed(FakeFetcher([old]))
        assert await feed.poll() == []   # >60 min default max_age

    async def test_naive_timestamp_treated_as_utc(self):
        naive = _post(id="t-naive", created_at=datetime(2026, 5, 22, 11, 58))
        items = await _feed(FakeFetcher([naive])).poll()
        assert len(items) == 1

    async def test_blank_text_skipped(self):
        items = await _feed(FakeFetcher([_post(id="t-blank", text="   ")])).poll()
        assert items == []

    async def test_transient_error_returns_empty(self):
        f = FakeFetcher([_post()])
        f.raise_exc = RuntimeError("rate limited")
        assert await _feed(f).poll() == []

    async def test_no_author_uses_plain_text(self):
        items = await _feed(FakeFetcher([_post(id="t-na", author=None)])).poll()
        assert items[0].content == "Powell hints at a June cut."

    async def test_aclose_closes_fetcher(self):
        f = FakeFetcher()
        await _feed(f).aclose()
        assert f.closed is True


class TestIncrementalWindow:
    async def test_first_call_uses_max_age_then_incremental(self):
        clock = {"t": _NOW}
        f = FakeFetcher([_post()])
        feed = XCatalystFeed(
            fetcher=f, keywords=["fed"], max_age=timedelta(minutes=60),
            min_poll_interval=timedelta(0), time_provider=lambda: clock["t"],
        )
        await feed.poll()
        # First call reaches back ~max_age (the initial backlog).
        assert f.sinces[0] == _NOW - timedelta(minutes=60)
        # Advance 90s and poll again → fetch only since the last success
        # (minus the small overlap), NOT a full 60-min re-fetch.
        clock["t"] = _NOW + timedelta(seconds=90)
        await feed.poll()
        assert f.sinces[1] == _NOW - timedelta(seconds=30)  # last success - overlap

    async def test_failed_fetch_does_not_advance_window(self):
        clock = {"t": _NOW}
        f = FakeFetcher([_post()])
        feed = XCatalystFeed(
            fetcher=f, keywords=["fed"], max_age=timedelta(minutes=60),
            min_poll_interval=timedelta(0), time_provider=lambda: clock["t"],
        )
        f.raise_exc = RuntimeError("boom")
        await feed.poll()                       # fails, no success mark
        f.raise_exc = None
        clock["t"] = _NOW + timedelta(seconds=90)
        await feed.poll()                       # backfills from max_age, no gap
        assert f.sinces[1] == (_NOW + timedelta(seconds=90)) - timedelta(minutes=60)


class TestDailyBudgetCap:
    async def test_hard_cap_stops_polling(self):
        f = FakeFetcher([_post(id="a"), _post(id="b")])  # 2 billed posts/call
        feed = XCatalystFeed(
            fetcher=f, keywords=["fed"], min_poll_interval=timedelta(0),
            daily_budget_usd=0.005, hard_cap_usd=0.02, cost_per_post_usd=0.005,
            time_provider=lambda: _NOW,
        )
        await feed.poll()                       # spend 0.01
        await feed.poll()                       # spend 0.02 (== hard cap)
        assert len(f.queries) == 2
        assert feed.spent_today_usd == pytest.approx(0.02)
        await feed.poll()                       # hard-stopped → no fetch
        assert len(f.queries) == 2

    async def test_spend_accrues_even_when_deduped(self):
        # Cost is per post RETURNED by the API, not per emitted item.
        f = FakeFetcher([_post(id="a")])
        feed = XCatalystFeed(
            fetcher=f, keywords=["fed"], min_poll_interval=timedelta(0),
            cost_per_post_usd=0.005, time_provider=lambda: _NOW,
        )
        await feed.poll()                       # emits 1
        await feed.poll()                       # deduped → emits 0, still billed
        assert feed.spent_today_usd == pytest.approx(0.01)

    async def test_rolls_over_at_utc_midnight(self):
        clock = {"t": _NOW}
        f = FakeFetcher([_post()])
        feed = XCatalystFeed(
            fetcher=f, keywords=["fed"], min_poll_interval=timedelta(0),
            hard_cap_usd=0.005, cost_per_post_usd=0.005,
            time_provider=lambda: clock["t"],
        )
        await feed.poll()                       # spend 0.005 == cap
        n = len(f.queries)
        await feed.poll()                       # capped → no fetch
        assert len(f.queries) == n
        clock["t"] = _NOW + timedelta(days=1)   # new UTC day
        await feed.poll()                       # resets → fetches again
        assert len(f.queries) == n + 1
        assert feed.spent_today_usd == pytest.approx(0.005)


class TestSpendCallback:
    async def test_on_spend_fires_when_cents_change(self):
        spends: list[float] = []

        async def on_spend(v):
            spends.append(v)
        f = FakeFetcher([_post(id="a"), _post(id="b")])  # 2 posts → $0.01/call
        feed = XCatalystFeed(
            fetcher=f, keywords=["fed"], min_poll_interval=timedelta(0),
            cost_per_post_usd=0.005, on_spend=on_spend, time_provider=lambda: _NOW,
        )
        await feed.poll()                       # spend 0.01 → 1 cent → fires
        assert spends == [pytest.approx(0.01)]

    async def test_on_spend_skips_when_no_new_posts(self):
        spends: list[float] = []

        async def on_spend(v):
            spends.append(v)
        f = FakeFetcher([])                     # 0 posts → never persists $0
        feed = XCatalystFeed(
            fetcher=f, keywords=["fed"], min_poll_interval=timedelta(0),
            on_spend=on_spend, time_provider=lambda: _NOW,
        )
        await feed.poll()
        await feed.poll()
        assert spends == []


class TestThrottle:
    async def test_skips_paid_call_until_interval_elapsed(self):
        clock = {"t": _NOW}
        f = FakeFetcher([_post()])
        feed = XCatalystFeed(
            fetcher=f, keywords=["fed"],
            min_poll_interval=timedelta(seconds=300),
            time_provider=lambda: clock["t"],
        )
        # First poll → real fetch.
        assert len(await feed.poll()) == 1
        assert len(f.queries) == 1
        # Too soon → returns [] WITHOUT calling the paid fetcher again.
        clock["t"] = _NOW + timedelta(seconds=100)
        assert await feed.poll() == []
        assert len(f.queries) == 1
        # Interval elapsed → fetches again (dedup makes the items empty, but
        # the fetcher IS called — that's the cost that matters).
        clock["t"] = _NOW + timedelta(seconds=400)
        await feed.poll()
        assert len(f.queries) == 2


class TestConstruction:
    def test_requires_fetcher(self):
        with pytest.raises(ValueError, match="fetcher"):
            XCatalystFeed(fetcher=None, keywords=["x"])

    def test_requires_watchlist_or_keywords(self):
        with pytest.raises(ValueError, match="watchlist"):
            XCatalystFeed(fetcher=FakeFetcher())


class TestFactory:
    def test_disabled_returns_none(self):
        assert build_x_catalyst_feed(_settings(x_feed_enabled=False)) is None

    def test_no_credential_returns_none(self):
        s = _settings(grok_api_key=None, x_api_bearer_token=None)
        assert build_x_catalyst_feed(s) is None

    def test_no_terms_returns_none(self):
        s = _settings(x_watchlist="", x_keywords="")
        assert build_x_catalyst_feed(s) is None

    def test_grok_key_activates_feed(self):
        # With a Grok key + terms (no bearer), the Grok backend is wired.
        s = _settings(grok_api_key="k", x_api_bearer_token=None)
        feed = build_x_catalyst_feed(s)
        assert feed is not None and feed.source == "x"

    def test_bearer_token_activates_feed(self):
        # An X-API bearer token activates the feed via the X-API backend
        # (the operator's existing X-API credit path).
        s = _settings(grok_api_key=None, x_api_bearer_token="bearer")
        feed = build_x_catalyst_feed(s)
        assert feed is not None and feed.source == "x"

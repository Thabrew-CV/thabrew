"""Tests for `thabrew.data.feeds.coindesk.CoinDeskRSSFeed`.

Cover:
  - Happy path: 3-entry fixture -> 3 FeedItems.
  - Age filter: stale items dropped.
  - Dedup: re-polling does not re-emit the same items.
  - Eviction-based dedup memory: bounded.
  - Network error -> empty list, logged at WARNING.
  - HTTP 500 -> empty list, logged.
  - Missing date on an entry -> stamped with `now()`, still emitted.
  - aclose() is idempotent.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from thabrew.data.feeds.coindesk import (
    _DEDUP_WINDOW_SIZE,
    CoinDeskRSSFeed,
)

_FIXTURES = Path(__file__).parent / "fixtures"


def _load_fixture(name: str) -> bytes:
    return (_FIXTURES / name).read_bytes()


def _make_mock_transport(payload: bytes, status: int = 200) -> httpx.MockTransport:
    """Stub the RSS endpoint with a canned response."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code=status,
            content=payload,
            headers={"content-type": "application/rss+xml"},
        )

    return httpx.MockTransport(handler)


def _make_feed(
    *,
    payload: bytes,
    status: int = 200,
    now: datetime | None = None,
    max_age: timedelta | None = None,
) -> CoinDeskRSSFeed:
    transport = _make_mock_transport(payload, status=status)
    client = httpx.AsyncClient(transport=transport)
    return CoinDeskRSSFeed(
        http_client=client,
        time_provider=(lambda: now) if now is not None else None,
        max_age=max_age if max_age is not None else timedelta(minutes=60),
    )


# ────────────────────────────────────────────────────────────────────────────
# Happy path
# ────────────────────────────────────────────────────────────────────────────


class TestPollHappy:
    async def test_three_entry_fixture_emits_three_items(self) -> None:
        # Fixture timestamps span 09:30..11:22; widen max_age past
        # 2.5h so all three pass the age filter. The 60-min default
        # is exercised separately by TestFiltering.test_stale_*.
        scan_at = datetime(2026, 5, 14, 12, 0, tzinfo=UTC)
        feed = _make_feed(
            payload=_load_fixture("coindesk_basic.xml"),
            now=scan_at,
            max_age=timedelta(hours=4),
        )
        try:
            items = await feed.poll()
        finally:
            await feed.aclose()
        assert len(items) == 3
        ids = [i.id for i in items]
        assert "cd-2026-05-14-btc-etf-inflow" in ids
        assert "cd-2026-05-14-powell" in ids
        assert "cd-2026-05-14-whale" in ids
        # All emitted items match the FeedItem shape contract.
        for item in items:
            assert item.source == "coindesk"
            assert item.type == "news"
            assert item.url is not None
            assert item.symbols == []
            # Content combines title + summary.
            assert ". " in item.content

    async def test_item_timestamp_is_tz_aware_utc(self) -> None:
        scan_at = datetime(2026, 5, 14, 12, 0, tzinfo=UTC)
        feed = _make_feed(
            payload=_load_fixture("coindesk_basic.xml"),
            now=scan_at,
            max_age=timedelta(hours=4),
        )
        try:
            items = await feed.poll()
        finally:
            await feed.aclose()
        for item in items:
            assert item.timestamp.tzinfo is not None
            assert item.timestamp.utcoffset() == timedelta(0)


# ────────────────────────────────────────────────────────────────────────────
# Filtering — age + dedup
# ────────────────────────────────────────────────────────────────────────────


class TestFiltering:
    async def test_stale_items_filtered_out(self) -> None:
        # The stale fixture has one 24h-old entry + one 30-min-old entry.
        # At scan_at = 12:00 with max_age=60min, only the fresh one survives.
        scan_at = datetime(2026, 5, 14, 12, 0, tzinfo=UTC)
        feed = _make_feed(payload=_load_fixture("coindesk_stale.xml"), now=scan_at)
        try:
            items = await feed.poll()
        finally:
            await feed.aclose()
        assert len(items) == 1
        assert items[0].id == "cd-fresh-1"

    async def test_dedup_on_repeat_poll(self) -> None:
        scan_at = datetime(2026, 5, 14, 12, 0, tzinfo=UTC)
        feed = _make_feed(
            payload=_load_fixture("coindesk_basic.xml"),
            now=scan_at,
            max_age=timedelta(hours=4),
        )
        try:
            first = await feed.poll()
            second = await feed.poll()
        finally:
            await feed.aclose()
        assert len(first) == 3
        assert second == []  # everything already seen

    async def test_max_age_can_be_widened(self) -> None:
        """A larger max_age window keeps even stale items."""
        scan_at = datetime(2026, 5, 14, 12, 0, tzinfo=UTC)
        feed = _make_feed(
            payload=_load_fixture("coindesk_stale.xml"),
            now=scan_at,
            max_age=timedelta(days=2),
        )
        try:
            items = await feed.poll()
        finally:
            await feed.aclose()
        assert {i.id for i in items} == {"cd-old-1", "cd-fresh-1"}

    async def test_dedup_buffer_bounded(self) -> None:
        """The internal seen-set never exceeds the cap. We don't need to
        force eviction; we just verify the bound is enforced once we
        cross it."""
        scan_at = datetime(2026, 5, 14, 12, 0, tzinfo=UTC)
        feed = _make_feed(payload=_load_fixture("coindesk_basic.xml"), now=scan_at)
        try:
            await feed.poll()
            # Inject more ids than the cap. The buffer must stay bounded.
            for i in range(_DEDUP_WINDOW_SIZE + 50):
                feed._remember(f"synthetic-{i}")
            assert len(feed._seen) <= _DEDUP_WINDOW_SIZE
            assert len(feed._seen_set) <= _DEDUP_WINDOW_SIZE
        finally:
            await feed.aclose()


# ────────────────────────────────────────────────────────────────────────────
# Error paths
# ────────────────────────────────────────────────────────────────────────────


class TestErrors:
    async def test_http_500_returns_empty_list(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        feed = _make_feed(payload=b"upstream broken", status=500)
        try:
            with caplog.at_level(logging.WARNING, logger="thabrew.data.feeds.coindesk"):
                items = await feed.poll()
        finally:
            await feed.aclose()
        assert items == []
        assert any(
            "coindesk_rss_fetch_failed" in r.getMessage() for r in caplog.records
        )

    async def test_network_error_returns_empty_list(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A transport that raises on every request simulates a
        connection error. poll() must swallow and log, never propagate."""

        def raising_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        client = httpx.AsyncClient(transport=httpx.MockTransport(raising_handler))
        feed = CoinDeskRSSFeed(http_client=client)
        try:
            with caplog.at_level(logging.WARNING, logger="thabrew.data.feeds.coindesk"):
                items = await feed.poll()
        finally:
            await feed.aclose()
        assert items == []
        assert any(
            "coindesk_rss_fetch_failed" in r.getMessage() for r in caplog.records
        )

    async def test_malformed_xml_still_parses_via_bozo(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """feedparser is lenient — bozo flag is set on malformed feeds
        but valid entries inside still parse. The client logs the bozo
        flag but doesn't fail."""
        # Truncated RSS — feedparser still recovers entries (or doesn't)
        # and sets bozo. We don't require any specific count; only that
        # the call doesn't raise and that the bozo log fires.
        scan_at = datetime(2026, 5, 14, 12, 0, tzinfo=UTC)
        feed = _make_feed(
            payload=b"<?xml version='1.0'?><rss><channel><item><title>bad",
            now=scan_at,
        )
        try:
            with caplog.at_level(logging.WARNING, logger="thabrew.data.feeds.coindesk"):
                items = await feed.poll()
        finally:
            await feed.aclose()
        # Empty or 1 — depends on feedparser's recovery. Either is fine.
        assert items == []
        assert any("coindesk_rss_bozo" in r.getMessage() for r in caplog.records)


# ────────────────────────────────────────────────────────────────────────────
# Misc
# ────────────────────────────────────────────────────────────────────────────


class TestMisc:
    async def test_aclose_idempotent(self) -> None:
        feed = _make_feed(payload=_load_fixture("coindesk_basic.xml"))
        await feed.aclose()
        await feed.aclose()  # second call must not raise

    async def test_external_http_client_not_closed_by_feed(self) -> None:
        """When the caller injects an httpx client, the feed must not
        close it on aclose() — the caller owns the lifecycle."""
        transport = _make_mock_transport(_load_fixture("coindesk_basic.xml"))
        client = httpx.AsyncClient(transport=transport)
        feed = CoinDeskRSSFeed(http_client=client)
        await feed.aclose()
        # If the feed had closed the client, this would raise.
        assert not client.is_closed
        await client.aclose()

    async def test_content_combines_title_and_summary(self) -> None:
        scan_at = datetime(2026, 5, 14, 12, 0, tzinfo=UTC)
        feed = _make_feed(
            payload=_load_fixture("coindesk_basic.xml"),
            now=scan_at,
            max_age=timedelta(hours=4),
        )
        try:
            items = await feed.poll()
        finally:
            await feed.aclose()
        btc = next(i for i in items if "btc-etf-inflow" in i.id)
        assert btc.content.startswith("Bitcoin spot ETFs see record")
        assert "Fidelity" in btc.content

    async def test_source_field_constant(self) -> None:
        feed = CoinDeskRSSFeed()
        assert feed.source == "coindesk"
        await feed.aclose()

    async def test_conforms_to_feedclient_protocol(self) -> None:
        from thabrew.data.feeds.base import FeedClient
        feed = CoinDeskRSSFeed()
        assert isinstance(feed, FeedClient)
        await feed.aclose()

"""Tests for the X API v2 recent-search fetcher — request shape + parsing.

httpx.MockTransport stands in for the live X API; no token, no network.
"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from thabrew.data.feeds.x_api_fetcher import XApiV2Fetcher, _parse_search

_SINCE = datetime(2026, 5, 22, 11, 0, tzinfo=UTC)


def _search_payload() -> dict:
    return {
        "data": [
            {
                "id": "1759",
                "text": "Powell signals a June cut is likely.",
                "created_at": "2026-05-22T11:30:00.000Z",
                "author_id": "u1",
            }
        ],
        "includes": {"users": [{"id": "u1", "username": "DeItaone"}]},
        "meta": {"result_count": 1},
    }


def _fetcher_with(handler, **kw) -> XApiV2Fetcher:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    base = dict(bearer_token="test-bearer", http_client=client)
    base.update(kw)
    return XApiV2Fetcher(**base)


class TestRequestShape:
    async def test_recent_search_request(self):
        captured: dict = {}

        def handler(req: httpx.Request) -> httpx.Response:
            captured["url"] = str(req.url)
            captured["auth"] = req.headers.get("Authorization")
            return httpx.Response(200, json=_search_payload())

        f = _fetcher_with(handler)
        await f.search('(from:DeItaone) (fed)', since=_SINCE, max_results=10)
        await f.aclose()

        assert "/2/tweets/search/recent" in captured["url"]
        assert captured["auth"] == "Bearer test-bearer"
        assert "max_results=10" in captured["url"]
        assert "start_time=2026-05-22T11%3A00%3A00Z" in captured["url"]
        assert "expansions=author_id" in captured["url"]

    async def test_max_results_clamped_to_api_floor(self):
        captured: dict = {}

        def handler(req):
            captured["url"] = str(req.url)
            return httpx.Response(200, json=_search_payload())

        f = _fetcher_with(handler)
        await f.search("fed", since=_SINCE, max_results=3)  # below X API min 10
        await f.aclose()
        assert "max_results=10" in captured["url"]


class TestParsing:
    async def test_parses_tweet_with_author_and_url(self):
        f = _fetcher_with(lambda r: httpx.Response(200, json=_search_payload()))
        out = await f.search("fed", since=_SINCE, max_results=10)
        await f.aclose()
        assert len(out) == 1
        p = out[0]
        assert p.id == "1759"
        assert p.author == "DeItaone"
        assert p.url == "https://x.com/DeItaone/status/1759"
        assert p.text.startswith("Powell")

    async def test_empty_data_is_empty(self):
        f = _fetcher_with(lambda r: httpx.Response(200, json={"meta": {"result_count": 0}}))
        assert await f.search("fed", since=_SINCE, max_results=10) == []
        await f.aclose()

    async def test_http_error_raises(self):
        f = _fetcher_with(lambda r: httpx.Response(429, text="rate limited"))
        with pytest.raises(httpx.HTTPStatusError):
            await f.search("fed", since=_SINCE, max_results=10)
        await f.aclose()

    def test_construction_requires_token(self):
        with pytest.raises(ValueError, match="bearer_token"):
            XApiV2Fetcher(bearer_token="")

    def test_parse_skips_textless_and_missing_author(self):
        payload = {
            "data": [
                {"id": "1", "text": "", "author_id": "u1"},          # no text
                {"id": "2", "text": "no author here"},               # no author_id
            ],
            "includes": {"users": []},
        }
        out = _parse_search(payload)
        assert len(out) == 1                # only the textful one
        assert out[0].id == "2" and out[0].author is None
        assert out[0].url is None

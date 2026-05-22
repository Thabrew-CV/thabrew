"""Tests for the Grok x_search fetcher — request shape + defensive parsing.

httpx.MockTransport stands in for the live xAI Responses API; no key, no
network, no spend.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest

from thabrew.data.feeds.grok_x_fetcher import (
    GrokXFetcher,
    _extract_output_text,
    _parse_posts,
)

_SINCE = datetime(2026, 5, 22, 11, 0, tzinfo=UTC)


def _responses_payload(posts: list[dict]) -> dict:
    """A Responses-API-shaped payload whose output_text is a JSON array."""
    return {
        "output": [
            {
                "type": "message",
                "content": [
                    {"type": "output_text", "text": json.dumps(posts)},
                ],
            }
        ]
    }


def _fetcher_with(handler, **kw) -> GrokXFetcher:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    base = dict(api_key="test-key", allowed_x_handles=["@DeItaone"],
                http_client=client)
    base.update(kw)
    return GrokXFetcher(**base)


class TestRequestShape:
    async def test_posts_x_search_tool_with_handles_and_date(self):
        captured: dict = {}

        def handler(req: httpx.Request) -> httpx.Response:
            captured["url"] = str(req.url)
            captured["auth"] = req.headers.get("Authorization")
            captured["body"] = json.loads(req.content)
            return httpx.Response(200, json=_responses_payload([]))

        f = _fetcher_with(handler)
        await f.search("fed rate cut", since=_SINCE, max_results=10)
        await f.aclose()

        assert captured["url"].endswith("/responses")
        assert captured["auth"] == "Bearer test-key"
        body = captured["body"]
        assert body["model"] == "grok-4-1-fast"
        tool = body["tools"][0]
        assert tool["type"] == "x_search"
        assert tool["allowed_x_handles"] == ["DeItaone"]   # @ stripped
        assert tool["from_date"] == "2026-05-22"
        assert "fed rate cut" in body["input"][0]["content"]

    async def test_handles_capped_at_ten(self):
        f = _fetcher_with(
            lambda r: httpx.Response(200, json=_responses_payload([])),
            allowed_x_handles=[f"h{i}" for i in range(15)],
        )
        # Internal cap applied at construction.
        assert len(f._handles) == 10
        await f.aclose()

    async def test_no_handles_omits_allowed(self):
        captured: dict = {}

        def handler(req):
            captured["body"] = json.loads(req.content)
            return httpx.Response(200, json=_responses_payload([]))

        f = _fetcher_with(handler, allowed_x_handles=[])
        await f.search("btc etf", since=_SINCE, max_results=5)
        await f.aclose()
        assert "allowed_x_handles" not in captured["body"]["tools"][0]


class TestResponseParsing:
    async def test_parses_posts(self):
        posts = [{
            "id": "1", "author": "@DeItaone", "text": "Powell: June cut likely.",
            "created_at": "2026-05-22T11:30:00Z",
            "url": "https://x.com/DeItaone/status/1",
        }]
        f = _fetcher_with(
            lambda r: httpx.Response(200, json=_responses_payload(posts))
        )
        out = await f.search("fed", since=_SINCE, max_results=10)
        await f.aclose()
        assert len(out) == 1
        assert out[0].id == "1" and out[0].author == "DeItaone"
        assert out[0].text.startswith("Powell")

    async def test_http_error_raises(self):
        f = _fetcher_with(lambda r: httpx.Response(500, text="boom"))
        with pytest.raises(httpx.HTTPStatusError):
            await f.search("x", since=_SINCE, max_results=5)
        await f.aclose()

    def test_construction_requires_key(self):
        with pytest.raises(ValueError, match="api_key"):
            GrokXFetcher(api_key="")


class TestExtractAndParse:
    def test_extract_output_text_variants(self):
        assert _extract_output_text({"output_text": "hi"}) == "hi"
        nested = {"output": [{"content": [{"type": "output_text", "text": "yo"}]}]}
        assert _extract_output_text(nested) == "yo"
        chat = {"choices": [{"message": {"content": "cc"}}]}
        assert _extract_output_text(chat) == "cc"
        assert _extract_output_text("nope") == ""

    def test_parse_posts_tolerates_prose_around_json(self):
        text = 'Here are the posts:\n[{"id":"9","text":"hi","url":"u"}]\nDone.'
        out = _parse_posts(text, max_results=10)
        assert len(out) == 1 and out[0].id == "9"

    def test_parse_posts_bad_json_is_empty(self):
        assert _parse_posts("[not json", max_results=10) == []
        assert _parse_posts("no array here", max_results=10) == []

    def test_parse_posts_skips_textless_and_respects_limit(self):
        rows = [
            {"id": "1", "text": ""},          # skipped (no text)
            {"id": "2", "text": "a", "url": "u2"},
            {"id": "3", "text": "b", "url": "u3"},
        ]
        out = _parse_posts(json.dumps(rows), max_results=1)
        assert len(out) == 1 and out[0].id == "2"

    def test_parse_posts_id_falls_back_to_url(self):
        rows = [{"text": "no id", "url": "https://x.com/a/1"}]
        out = _parse_posts(json.dumps(rows), max_results=5)
        assert out[0].id == "https://x.com/a/1"

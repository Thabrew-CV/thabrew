"""Grok (xAI) live-X fetcher — the credential-gated backend for the X
catalyst feed (POLYMARKET-STRATEGY §3, verified 2026-05-22).

Implements `XSearchFetcher` against xAI's **Responses API** + the agentic
**`x_search`** tool (the old `search_parameters` Live Search API was retired
2026-01-12). Verified API surface:

  * endpoint  `POST https://api.x.ai/v1/responses`
  * model     `grok-4-1-fast`  (cheap fast model; ~$0.20/$0.50 per M tokens)
  * tool      `{"type":"x_search","allowed_x_handles":[…≤10],"from_date":…}`
  * cost      X-search tool ~$5/1k calls; xAI gives ~$175/mo free credits, so
              a lean curated-watchlist poll runs at ~$0 net.

`x_search` is agentic — Grok decides what to pull and returns a synthesised
answer + citations, not a raw post list. So we *instruct* it to return a JSON
array of recent posts and parse that defensively (the model's exact wording
varies; we never trust the shape). Everything is isolated behind this adapter
so the pure feed (`x_catalyst.py`) stays network-free and unit-tested; this
module is itself MockTransport-tested without a real key.

Dormant by design: only constructed when `GROK_API_KEY` is set (see
`build_x_catalyst_feed`). No key → never instantiated → no spend.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

import httpx

from thabrew.data.feeds.x_catalyst import XPost

_log = logging.getLogger(__name__)

_DEFAULT_BASE_URL = "https://api.x.ai/v1"
_DEFAULT_MODEL = "grok-4-1-fast"
_DEFAULT_TIMEOUT_SECONDS = 30.0


class GrokXFetcher:
    """`XSearchFetcher` backed by Grok's x_search tool."""

    def __init__(
        self,
        *,
        api_key: str,
        allowed_x_handles: list[str] | None = None,
        model: str = _DEFAULT_MODEL,
        base_url: str = _DEFAULT_BASE_URL,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if not api_key:
            raise ValueError("GrokXFetcher requires an api_key")
        self._api_key = api_key
        # x_search caps allowed_x_handles at 10; trim defensively.
        self._handles = [
            h.lstrip("@").strip()
            for h in (allowed_x_handles or []) if h.strip()
        ][:10]
        self._model = model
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
        """Run one x_search and return parsed posts. Raises on transport/HTTP
        error (the feed's poll() catches + logs + returns [])."""
        tool: dict[str, Any] = {
            "type": "x_search",
            "from_date": since.astimezone(UTC).strftime("%Y-%m-%d"),
        }
        if self._handles:
            tool["allowed_x_handles"] = self._handles
        prompt = (
            f"Find up to {max_results} of the most recent X posts relevant to "
            f"this query: {query}. Respond with ONLY a JSON array (no prose, no "
            f"markdown fences). Each element must be an object with keys: "
            f'"id" (the post id), "author" (handle without @), "text" (the post '
            f'text), "created_at" (ISO-8601 UTC), "url" (the post URL). If there '
            f"are no relevant posts, return []."
        )
        body = {
            "model": self._model,
            "input": [{"role": "user", "content": prompt}],
            "tools": [tool],
        }
        client = self._ensure_client()
        resp = await client.post(
            f"{self._base}/responses", json=body,
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
            },
        )
        resp.raise_for_status()
        text = _extract_output_text(resp.json())
        return _parse_posts(text, max_results=max_results)


def _extract_output_text(payload: Any) -> str:
    """Pull the assistant's text out of a Responses-API payload, tolerant of
    shape drift. Tries: top-level output_text; output[].content[].text;
    chat-completions choices[].message.content."""
    if not isinstance(payload, dict):
        return ""
    flat = payload.get("output_text")
    if isinstance(flat, str) and flat.strip():
        return flat
    chunks: list[str] = []
    for item in payload.get("output") or []:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if isinstance(content, str):
            chunks.append(content)
        elif isinstance(content, list):
            for c in content:
                if isinstance(c, dict) and isinstance(c.get("text"), str):
                    chunks.append(c["text"])
    if chunks:
        return "\n".join(chunks)
    # Chat-completions fallback.
    for choice in payload.get("choices") or []:
        msg = choice.get("message") if isinstance(choice, dict) else None
        if isinstance(msg, dict) and isinstance(msg.get("content"), str):
            chunks.append(msg["content"])
    return "\n".join(chunks)


def _parse_posts(text: str, *, max_results: int) -> list[XPost]:
    """Defensively extract a JSON array of posts from the model text. Returns
    [] on anything unparseable — a bad response never raises."""
    if not text:
        return []
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1 or end <= start:
        return []
    try:
        rows = json.loads(text[start:end + 1])
    except (ValueError, TypeError):
        return []
    if not isinstance(rows, list):
        return []
    out: list[XPost] = []
    for raw in rows:
        post = _row_to_post(raw)
        if post is not None:
            out.append(post)
        if len(out) >= max_results:
            break
    return out


def _row_to_post(raw: Any) -> XPost | None:
    if not isinstance(raw, dict):
        return None
    text = str(raw.get("text") or "").strip()
    if not text:
        return None
    url = raw.get("url") or None
    pid = str(raw.get("id") or url or "").strip()
    if not pid:
        return None
    ts = _parse_ts(raw.get("created_at"))
    if ts is None:
        ts = datetime.now(UTC)
    author = raw.get("author")
    return XPost(
        id=pid, text=text, created_at=ts,
        author=(str(author).lstrip("@").strip() if author else None),
        url=(str(url) if url else None),
    )


def _parse_ts(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


__all__ = ["GrokXFetcher"]

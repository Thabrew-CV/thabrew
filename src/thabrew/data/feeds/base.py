"""Base abstractions for LLM-router feed clients.

Every feed is an async-pollable source of `FeedItem` rows. The base
class here keeps the surface intentionally small so adding the next
four feeds in step 7 is mechanical:

  * `source` — the short tag every emitted FeedItem carries.
  * `async def poll() -> list[FeedItem]` — implementation-specific
    fetch + parse. Implementations are responsible for dedup against
    their last-seen state AND for converting venue-native shapes
    into the uniform `FeedItem` schema.
  * `async def aclose()` — close any underlying HTTP session.

A small `FeedFetchError` exception type lets the scanner distinguish
"this feed failed, skip and try the next one" from genuine bugs.

Implementations of this protocol should:

  - Construct lazily — credentials checked at construction; missing
    credentials raise so the scanner can drop the feed and log a
    startup warning (per ambiguity #5).
  - Be re-entrant on `poll()` — concurrent polls return separate
    item lists. The scanner doesn't pipeline today but might later.
  - Never raise from `poll()` for transient network errors. Catch +
    log + return `[]`. Hard config errors raise once at construction.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from thabrew.llm.schemas import FeedItem


class FeedFetchError(Exception):
    """Raised when a feed's underlying HTTP / parse step fails in a way
    the caller might want to surface to telemetry. Implementations
    typically catch + log + return [] from `poll()` rather than raising,
    so this is reserved for the rare hard-error case (e.g. an
    authenticated feed's credentials are revoked mid-run)."""


@runtime_checkable
class FeedClient(Protocol):
    """Async-pollable source of FeedItems."""

    source: str

    async def poll(self) -> list[FeedItem]:
        """Return new items since the last poll. May be empty."""
        ...

    async def aclose(self) -> None:
        """Close the underlying HTTP session. Idempotent."""
        ...


__all__ = ["FeedClient", "FeedFetchError"]

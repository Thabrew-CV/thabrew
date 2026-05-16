"""Phase 7 step 3+ — feed clients for the LLM event router.

Each feed exposes a `FeedClient`-shaped class with:

  * `source: str`        — short tag written to FeedItem.source.
  * `async def poll() -> list[FeedItem]` — return new items since the
    last poll. Dedup + age filtering happen here so the scanner
    receives a clean stream.
  * Optional `aclose()` — close the underlying HTTP session.

Step 3 ships only the CoinDesk RSS feed. Steps 7+ add CryptoPanic,
The Block, Whale Alert, Coinalyze, Polymarket Gamma. Each is its own
module with the same shape; the scanner composes them with no
per-feed logic.
"""

from thabrew.data.feeds.base import FeedClient, FeedFetchError
from thabrew.data.feeds.coindesk import CoinDeskRSSFeed

__all__ = ["CoinDeskRSSFeed", "FeedClient", "FeedFetchError"]

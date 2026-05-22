"""Market category classifier (POLYMARKET-STRATEGY §2I).

The operator-locked niche rule is *broad intake, edge-gated, record-proven*:
we bet broadly but **tag every bet with a category** so the calibration
scoreboard can show *where our confidence is actually honest* and let capital
follow the niches our own record proves out.

This module is the tagger. It is **pure + deterministic + offline** (no
network, no LLM) so it is trivially testable and cheap to call on every
close. Source of truth, in order of preference:

  1. The market's own **Gamma category** (Polymarket already classifies its
     markets), normalised onto our fixed bucket set.
  2. A keyword match on the market **slug + question** when Gamma's category
     is absent/unknown.
  3. ``"other"`` when nothing matches — never guessed.

The bucket set is intentionally small and stable; the scoreboard groups by
it. Misfiling one market is harmless (it's a learning signal, not a risk
gate), so we favour a simple, predictable rule over cleverness.
"""

from __future__ import annotations

# Fixed bucket set. Keep small + stable — the scoreboard groups by these.
CATEGORIES: tuple[str, ...] = (
    "crypto", "politics", "sports", "macro", "culture", "other",
)

# Normalise a raw Gamma category/tag onto our buckets.
_GAMMA_MAP: dict[str, str] = {
    "crypto": "crypto", "cryptocurrency": "crypto", "bitcoin": "crypto",
    "ethereum": "crypto", "defi": "crypto",
    "politics": "politics", "us-politics": "politics", "elections": "politics",
    "election": "politics", "geopolitics": "politics", "world": "politics",
    "sports": "sports", "nba": "sports", "nfl": "sports", "soccer": "sports",
    "football": "sports", "epl": "sports", "mlb": "sports", "ufc": "sports",
    "tennis": "sports", "f1": "sports",
    "economics": "macro", "macro": "macro", "economy": "macro",
    "fed": "macro", "inflation": "macro", "finance": "macro",
    "pop-culture": "culture", "culture": "culture", "entertainment": "culture",
    "movies": "culture", "music": "culture", "tv": "culture", "awards": "culture",
}

# Ordered keyword rules: first hit wins. Order chosen so the more specific /
# less ambiguous arenas are tested first (sports & politics terms rarely
# collide with macro/crypto; macro before crypto so "fed"/"cpi" win over a
# stray coin mention).
_KEYWORD_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("sports", (
        "nba", "nfl", "mlb", "nhl", "ufc", "soccer", "football", "super-bowl",
        "superbowl", "super bowl", "world-cup", "world cup", "champions",
        "premier-league",
        "premier league", "playoff", "finals", "match", "f1", "grand-prix",
        "tennis", "golf", "wimbledon", "olympics", "league",
    )),
    ("politics", (
        "trump", "biden", "harris", "election", "president", "senate",
        "congress", "parliament", "governor", "republican", "democrat",
        "gop", "vote", "ballot", "primary", "referendum", "putin", "zelensky",
        "war", "ceasefire", "coup", "minister", "cabinet", "impeach",
    )),
    ("macro", (
        "fed", "fomc", "powell", "cpi", "inflation", "interest-rate",
        "interest rate", "rate-cut", "rate cut", "rate-hike", "gdp",
        "recession", "unemployment", "jobs-report", "jobs report", "ecb",
        "treasury", "yield",
    )),
    ("crypto", (
        "btc", "bitcoin", "eth", "ethereum", "sol", "solana", "xrp", "doge",
        "crypto", "altcoin", "stablecoin", "halving", "defi", "etf-approval",
        "token", "coinbase", "binance", "memecoin", "nft", "airdrop",
    )),
    ("culture", (
        "oscar", "oscars", "grammy", "emmy", "box-office", "box office",
        "movie", "film", "album", "netflix", "celebrity", "award", "tv-show",
        "spotify", "taylor-swift", "concert",
    )),
)


def normalize_gamma_category(raw: str | None) -> str | None:
    """Map a raw Gamma category/tag onto our bucket set, or None if unknown."""
    if not raw:
        return None
    key = raw.strip().lower().replace(" ", "-")
    if key in _GAMMA_MAP:
        return _GAMMA_MAP[key]
    # Bare bucket name passed straight through (e.g. "crypto").
    return key if key in CATEGORIES else None


def classify_category(
    slug: str | None,
    question: str | None = None,
    gamma_category: str | None = None,
) -> str:
    """Return one of ``CATEGORIES`` for a market.

    Prefers Gamma's own category; falls back to a keyword match on
    slug+question; defaults to ``"other"``. Pure + deterministic.
    """
    from_gamma = normalize_gamma_category(gamma_category)
    if from_gamma is not None:
        return from_gamma
    haystack = f"{slug or ''} {question or ''}".lower()
    if not haystack.strip():
        return "other"
    for bucket, keywords in _KEYWORD_RULES:
        for kw in keywords:
            if kw in haystack:
                return bucket
    return "other"


__all__ = ["CATEGORIES", "classify_category", "normalize_gamma_category"]

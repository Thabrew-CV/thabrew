"""Tests for `thabrew.llm.prompts.event_analysis.render_event_analysis_prompt`.

Cover:
  - The tool schema is consumable by the LLM client (has name +
    input_schema, and the schema includes the confidence floor).
  - Golden: system + user prompt strings for a representative input
    are pinned. Prompt drift = visible PR diff.
"""

from __future__ import annotations

from datetime import UTC, datetime

from thabrew.llm.prompts import EVENT_ANALYSIS_TOOL, render_event_analysis_prompt
from thabrew.llm.schemas import FeedItem

from ._goldens import assert_golden_text

# ────────────────────────────────────────────────────────────────────────────
# Tool schema sanity
# ────────────────────────────────────────────────────────────────────────────


class TestEventAnalysisTool:
    def test_has_required_top_level_keys(self) -> None:
        assert EVENT_ANALYSIS_TOOL["name"] == "propose_trades"
        assert "description" in EVENT_ANALYSIS_TOOL
        assert "input_schema" in EVENT_ANALYSIS_TOOL

    def test_input_schema_pins_confidence_floor(self) -> None:
        schema = EVENT_ANALYSIS_TOOL["input_schema"]
        defs = schema.get("$defs", {})
        assert "LLMProposal" in defs
        assert defs["LLMProposal"]["properties"]["confidence"]["minimum"] == 0.60

    def test_input_schema_enumerates_venues(self) -> None:
        schema = EVENT_ANALYSIS_TOOL["input_schema"]
        venue_def = (
            schema["$defs"]["LLMProposal"]["properties"]["venue"]
        )
        # Pydantic emits Literal as {enum: [...]}.
        assert set(venue_def["enum"]) == {
            "hyperliquid", "bybit", "polymarket", "hedge",
        }


# ────────────────────────────────────────────────────────────────────────────
# Golden: rendered prompt
# ────────────────────────────────────────────────────────────────────────────


def _representative_fixture():
    """A canonical input mix: 2 news, 1 onchain, 1 polymarket market,
    1 open position, 1 recent trade. Stable across runs."""
    items = [
        FeedItem(
            id="cp-1",
            type="news",
            timestamp=datetime(2026, 5, 14, 9, 30, tzinfo=UTC),
            symbols=["BTC"],
            content=(
                "Spot Bitcoin ETF inflows: Fidelity reports $312M net "
                "inflow over past 24h, largest since November 2025."
            ),
            source="cryptopanic",
            url="https://cryptopanic.com/news/12345",
        ),
        FeedItem(
            id="cd-1",
            type="news",
            timestamp=datetime(2026, 5, 14, 11, 5, tzinfo=UTC),
            symbols=[],
            content=(
                "Powell testimony before Senate Banking: 'data-dependent' "
                "language replaced with 'we have made considerable progress'."
            ),
            source="coindesk",
            url="https://www.coindesk.com/markets/2026/05/14/powell",
        ),
        FeedItem(
            id="wa-1",
            type="onchain",
            timestamp=datetime(2026, 5, 14, 11, 22, tzinfo=UTC),
            symbols=["BTC"],
            content=(
                "1,200 BTC moved from a dormant 2014 wallet to Coinbase Prime."
            ),
            source="whale_alert",
        ),
        FeedItem(
            id="gamma-1",
            type="polymarket_market",
            timestamp=datetime(2026, 5, 14, 11, 30, tzinfo=UTC),
            symbols=[],
            content="Will the Fed cut rates at the June 2026 FOMC meeting?",
            source="gamma",
            polymarket_meta={
                "slug": "fed-cuts-june-2026",
                "yes_price": 0.15,
                "no_price": 0.85,
                "volume_24h_usd": 82000,
                "resolves_at": "2026-06-18T18:00:00Z",
            },
        ),
    ]
    open_positions = [
        {
            "venue": "hyperliquid", "symbol": "ETH", "side": "long",
            "quantity": 0.5, "entry_price": 3200.0, "unrealized_pnl": 24.5,
        },
    ]
    recent_trades_24h = [
        {
            "venue": "hyperliquid", "symbol": "SOL", "side": "long",
            "realized_pnl": -12.30, "exit_reason": "paper_stop_loss",
        },
    ]
    available_markets = [
        {
            "slug": "fed-cuts-june-2026",
            "title": "Fed cuts rates in June 2026?",
            "yes_price": 0.15, "no_price": 0.85,
            "volume_24h_usd": 82000,
            "resolves_at": "2026-06-18T18:00:00Z",
        },
        {
            "slug": "btc-100k-by-2026-08",
            "title": "BTC > $100k by Aug 2026?",
            "yes_price": 0.22, "no_price": 0.78,
            "volume_24h_usd": 156000,
            "resolves_at": "2026-08-31T23:59:00Z",
        },
    ]
    return items, open_positions, recent_trades_24h, available_markets


def test_render_event_analysis_prompt_golden() -> None:
    items, positions, trades, markets = _representative_fixture()
    system, user = render_event_analysis_prompt(
        items=items,
        account_equity_usd=1234.56,
        open_positions=positions,
        recent_trades_24h=trades,
        available_polymarket_markets=markets,
    )
    assert_golden_text("event_analysis_basic.system.txt", system)
    assert_golden_text("event_analysis_basic.user.txt", user)


def test_render_event_analysis_prompt_empty_context() -> None:
    """Renders cleanly with no positions / trades / markets / items —
    represents the cold-start case. Also pinned as a golden."""
    system, user = render_event_analysis_prompt(
        items=[],
        account_equity_usd=1000.0,
    )
    # System prompt is the same regardless of inputs (per-call config
    # only lives in user content), so don't duplicate the golden.
    assert system == render_event_analysis_prompt(items=[], account_equity_usd=1.0)[0]
    assert_golden_text("event_analysis_empty.user.txt", user)

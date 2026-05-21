"""End-to-end smoke test for the Phase 7 step 5 scanner.

The full pipeline runs from CoinDesk RSS bytes -> FeedItems ->
pre-LLM filter -> rendered prompt -> stubbed LLM call returning a
canned tool response -> parser -> risk-manager pre-check -> rendered
Telegram approval card.

Nothing leaves the process: the HTTP layer is `httpx.MockTransport`,
the Anthropic SDK is replaced by a `_FakeAnthropic` returning a
hand-written tool response, and the risk manager runs against an
in-memory `AccountState`.

This test is what the step-5 checkpoint shows: the operator can read
exactly what the scanner would have sent to Telegram given a known
feed payload + LLM response.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from thabrew.data.feeds.coindesk import CoinDeskRSSFeed
from thabrew.llm.client import LLMClient
from thabrew.storage.models import Base
from thabrew.storage.schemas import (
    AccountState,
    ProposedOrder,
)
from thabrew.strategies.event_scanner import EventScanner

_FIXTURES = Path(__file__).parent.parent / "data" / "feeds" / "fixtures"
# The fixture's most recent item is 11:22 UTC. Run scan at 12:00 with
# a 4h max_age so all three items are inside the window.
_SCAN_AT = datetime(2026, 5, 14, 12, 0, tzinfo=UTC)


# ────────────────────────────────────────────────────────────────────────────
# Stubs
# ────────────────────────────────────────────────────────────────────────────


@dataclass
class _FakeUsage:
    input_tokens: int
    output_tokens: int


@dataclass
class _FakeToolUseBlock:
    type: str = "tool_use"
    name: str = "propose_trades"
    id: str = "tu_1"
    input: dict[str, Any] | None = None


@dataclass
class _FakeResponse:
    content: list[Any]
    usage: _FakeUsage
    stop_reason: str = "tool_use"


class _FakeMessages:
    def __init__(self, response: _FakeResponse) -> None:
        self.response = response
        self.captured_call: dict[str, Any] | None = None

    async def create(self, **kwargs: Any) -> _FakeResponse:
        self.captured_call = kwargs
        return self.response


class _FakeAnthropic:
    def __init__(self, messages: _FakeMessages) -> None:
        self.messages = messages


# Canonical canned response: one perp proposal that the operator would
# expect the LLM to emit given a CoinDesk feed full of ETF-inflow and
# Powell-pivot items.
_CANNED_PROPOSAL = {
    "item_ids": ["cd-2026-05-14-btc-etf-inflow", "cd-2026-05-14-powell"],
    "venue": "hyperliquid",
    "symbol_or_market": "BTC",
    "side": "long",
    "thesis": (
        "BTC trades above $82,000 by Friday close. The combination of "
        "the largest single-day ETF inflow since November 2025 with a "
        "Fed chair explicitly retiring the 'data-dependent' framing "
        "rarely fires together without a directional follow-through."
    ),
    "catalyst": "Fidelity $312M ETF inflow + Powell drops 'data-dependent'.",
    "confidence": 0.85,
    "time_horizon_hours": 72,
    "suggested_stop_pct": 0.03,
    "suggested_tp_pct": 0.07,
    "risk_flags": [
        "fomc_in_3_weeks_could_overshadow",
        "thin_orderbook_below_77k",
    ],
}


# ────────────────────────────────────────────────────────────────────────────
# Test
# ────────────────────────────────────────────────────────────────────────────


@pytest.fixture
async def session_factory():
    eng = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        eng, expire_on_commit=False,
    )
    yield factory
    await eng.dispose()


def _make_coindesk_feed() -> CoinDeskRSSFeed:
    """Build a CoinDeskRSSFeed wired to the basic fixture via MockTransport."""
    raw = (_FIXTURES / "coindesk_basic.xml").read_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code=200, content=raw,
            headers={"content-type": "application/rss+xml"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return CoinDeskRSSFeed(
        http_client=client,
        time_provider=lambda: _SCAN_AT,
        max_age=timedelta(hours=4),
    )


def _running_state() -> AccountState:
    return AccountState(
        equity=1000.0,
        high_water_mark=1000.0,
        daily_starting_equity=1000.0,
        bot_status="running",
        open_positions=[],
        cooldown_until_by_symbol={},
        market_24h_volume_usd=2_100_000_000.0,
        market_last_hour_volume_usd=80_000_000.0,
        exchange_min_notional_usd=10.0,
    )


async def test_end_to_end_smoke(session_factory) -> None:
    """Drive CoinDesk -> prefilter -> stubbed LLM -> risk -> approval card.

    Asserts the structural outcome and captures the rendered card so a
    failure shows the operator-facing surface in the test log.
    """
    feed = _make_coindesk_feed()
    try:
        # 1. LLM client with a fake Anthropic returning the canned proposal.
        fake_msgs = _FakeMessages(_FakeResponse(
            content=[_FakeToolUseBlock(input={"proposals": [_CANNED_PROPOSAL]})],
            usage=_FakeUsage(input_tokens=950, output_tokens=420),
        ))
        llm = LLMClient(
            api_key="test-key",
            session_factory=session_factory,
            primary_model="claude-sonnet-4-6",
            fallback_model="claude-haiku-4-5",
            daily_budget_usd=5.0,
            client_factory=lambda: _FakeAnthropic(fake_msgs),
        )

        # 2. Risk-manager pre-check provider — just returns a healthy state.
        async def state_provider(_p: ProposedOrder) -> AccountState:
            return _running_state()

        async def price_provider(_p) -> float | None:
            return 80_000.0

        # 3. Capture approval submits.
        submitted: list[tuple[str, str, str]] = []

        async def submit_fn(p, card, signal_id):
            submitted.append((p.venue, card, signal_id))

        # 4. Scanner.
        scanner = EventScanner(
            feeds=[feed],
            llm_client=llm,
            account_state_provider=state_provider,
            current_price_provider=price_provider,
            approval_submit=submit_fn,
            time_provider=lambda: _SCAN_AT,
        )

        # 5. Drive one full pass.
        result = await scanner.scan_once(
            seen_ids=set(),
            account_equity_usd=1000.0,
            open_positions=[],
            recent_trades_24h=[],
            available_polymarket_markets=[],
        )
    finally:
        await feed.aclose()

    # ── Structural assertions ──────────────────────────────────────────
    # CoinDesk fixture has 3 items at 09:30 / 11:05 / 11:22. The feed's
    # own max_age (4h here) lets all three through, then the scanner's
    # pre-filter applies the spec-mandated 60-min cap (docs/02-strategies.md
    # -> Strategy 2 -> Pre-LLM filter) and drops the 09:30 item. Demonstrates
    # that the two-layer filter (feed-level + scanner-level) composes
    # correctly.
    assert result.items_polled == 3, result
    assert result.items_after_prefilter == 2
    assert result.llm_batches == 1
    assert result.proposals_emitted == 1

    outcome = result.outcomes[0]
    assert outcome.status == "surfaced"
    assert outcome.approval_card is not None

    # ── The LLM call used the real prompt template ────────────────────
    call = fake_msgs.captured_call
    assert call is not None
    system = call["system"]
    # Prior round (UAT in-flight at step 5):
    assert "venture-style high-variance book" in system
    assert "Anti-anchoring rule for Polymarket" in system
    assert "thesis` field must describe what observable outcome" in system
    # UAT-close round (three final refinements):
    assert "Spread your confidence to match conviction" in system
    assert "When in doubt, skip" in system
    assert "Volume of opinion is not a substitute" in system
    assert call["tool_choice"] == {"type": "tool", "name": "propose_trades"}
    # User content references the actual feed items. The LLM client
    # passes user content as messages=[{"role": "user", "content": ...}].
    user_content = call["messages"][0]["content"]
    # The 09:30 ETF item is filtered as stale (>60 min). The 11:05
    # Powell item should still be in the user content sent to the LLM.
    assert "data-dependent" in user_content
    assert "Powell" in user_content

    # ── Approval submit invoked exactly once with the rendered card ───
    assert len(submitted) == 1
    venue, card, signal_id = submitted[0]
    assert venue == "hyperliquid"
    assert signal_id  # uuid generated by the scanner
    assert "BTC LONG (Hyperliquid)" in card
    assert "Confidence: 0.85" in card
    assert "Phase 7.5" not in card  # perp -> no gating notice
    # Risk-flag lineage surfaced.
    assert "thin_orderbook_below_77k" in card
    assert "Lineage (feed item ids)" in card
    assert "cd-2026-05-14-btc-etf-inflow" in card


async def test_smoke_run_renders_to_print(session_factory, capsys) -> None:
    """Same smoke pipeline, but prints the rendered card so the test
    log contains it. Run with `pytest -s` to see the output during
    development — operator-facing checkpoint surface."""
    feed = _make_coindesk_feed()
    try:
        fake_msgs = _FakeMessages(_FakeResponse(
            content=[_FakeToolUseBlock(input={"proposals": [_CANNED_PROPOSAL]})],
            usage=_FakeUsage(input_tokens=950, output_tokens=420),
        ))
        llm = LLMClient(
            api_key="test-key",
            session_factory=session_factory,
            primary_model="claude-sonnet-4-6",
            fallback_model="claude-haiku-4-5",
            daily_budget_usd=5.0,
            client_factory=lambda: _FakeAnthropic(fake_msgs),
        )

        async def state_provider(_p: ProposedOrder) -> AccountState:
            return _running_state()

        async def price_provider(_p) -> float | None:
            return 80_000.0

        scanner = EventScanner(
            feeds=[feed],
            llm_client=llm,
            account_state_provider=state_provider,
            current_price_provider=price_provider,
            time_provider=lambda: _SCAN_AT,
        )
        result = await scanner.scan_once(
            seen_ids=set(), account_equity_usd=1000.0,
        )
    finally:
        await feed.aclose()

    card = result.outcomes[0].approval_card
    assert card is not None
    print("\n----- BEGIN APPROVAL CARD -----")
    print(card)
    print("------ END APPROVAL CARD ------")
    captured = capsys.readouterr()
    assert "BEGIN APPROVAL CARD" in captured.out

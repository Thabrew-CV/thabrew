"""Tests for `thabrew.strategies.event_scanner.EventScanner`.

Cover the orchestration paths:
  - Empty feed -> no LLM call, empty outcomes.
  - One feed item -> LLM called with the real prompt + tool, parsed
    proposals surface as outcomes with rendered approval cards.
  - Pre-LLM filter applied between feed + LLM.
  - Risk manager pre-check at scanner emit time rejects bad perp
    proposals before the operator sees them (decision (i) from the
    Phase 7 ambiguity round).
  - account_state_provider returning None -> no_perp_risk_state.
  - Polymarket / hedge proposals skip the perp risk manager and
    surface with `skipped_execution` status.
  - Batching: > batch_size items splits into multiple LLM calls.
  - max_proposals_per_scan cap applied.
  - LLM scanner halt (budget exceeded) propagates to the caller.
  - ApprovalSubmitFn invoked when proposal is surfaced.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from freezegun import freeze_time
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from thabrew.llm.client import LLMClient, LLMScannerHalted
from thabrew.llm.schemas import FeedItem
from thabrew.storage.models import Base
from thabrew.storage.schemas import (
    AccountState,
    OpenPositionView,
    ProposedOrder,
)
from thabrew.strategies.event_scanner import EventScanner

# ────────────────────────────────────────────────────────────────────────────
# Fixtures + fakes
# ────────────────────────────────────────────────────────────────────────────


_NOW = datetime(2026, 5, 14, 12, 0, tzinfo=UTC)


def _feed_item(
    *,
    id: str = "i-1",
    type: str = "news",
    age_minutes: float = 5.0,
    symbols: list[str] | None = None,
    content: str = "BTC ETF inflow data: $312M net inflow over past 24h.",
    source: str = "coindesk",
) -> FeedItem:
    return FeedItem(
        id=id, type=type,  # type: ignore[arg-type]
        timestamp=_NOW - timedelta(minutes=age_minutes),
        symbols=symbols if symbols is not None else ["BTC"],
        content=content, source=source,
    )


class _FakeFeed:
    """Async FeedClient that returns a canned item list."""

    def __init__(self, *, source: str = "coindesk", items: list[FeedItem] | None = None) -> None:
        self.source = source
        self._items = list(items or [])
        self.poll_count = 0

    async def poll(self) -> list[FeedItem]:
        self.poll_count += 1
        return list(self._items)

    async def aclose(self) -> None:
        pass


@dataclass
class _FakeUsage:
    input_tokens: int
    output_tokens: int


@dataclass
class _FakeToolUseBlock:
    type: str
    name: str
    input: dict[str, Any]
    id: str = "tu_1"


@dataclass
class _FakeResponse:
    content: list[Any]
    usage: _FakeUsage
    stop_reason: str = "tool_use"


class _FakeMessages:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> _FakeResponse:
        self.calls.append(kwargs)
        if not self.responses:
            raise AssertionError("no canned responses left")
        return self.responses.pop(0)


class _FakeAnthropicClient:
    def __init__(self, messages: _FakeMessages) -> None:
        self.messages = messages


def _make_response(*, proposals: list[dict[str, Any]]) -> _FakeResponse:
    return _FakeResponse(
        content=[
            _FakeToolUseBlock(
                type="tool_use", name="propose_trades",
                input={"proposals": proposals},
            )
        ],
        usage=_FakeUsage(input_tokens=500, output_tokens=200),
    )


def _good_perp_proposal(**overrides: Any) -> dict[str, Any]:
    base = {
        "item_ids": ["i-1"],
        "venue": "hyperliquid",
        "symbol_or_market": "BTC",
        "side": "long",
        "thesis": "BTC trades above $82,000 by Friday close.",
        "catalyst": "Fidelity reports $312M ETF inflow.",
        "confidence": 0.85,
        "time_horizon_hours": 48,
        "suggested_stop_pct": 0.03,
        "suggested_tp_pct": 0.07,
        "risk_flags": [],
    }
    base.update(overrides)
    return base


def _good_polymarket_proposal(**overrides: Any) -> dict[str, Any]:
    base = {
        "item_ids": ["i-2"],
        "venue": "polymarket",
        "symbol_or_market": "fed-cuts-june-2026",
        "side": "yes",
        "thesis": "Polymarket 'Fed cuts June' YES resolves to $1.00.",
        "catalyst": "Powell dovish testimony + soft CPI.",
        "confidence": 0.85,
        "time_horizon_hours": 36 * 24,
        "polymarket_entry_price_max": 0.15,
        "polymarket_target_price": 0.40,
        "risk_flags": [],
    }
    base.update(overrides)
    return base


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


def _build_llm_client(
    session_factory: async_sessionmaker[AsyncSession],
    responses: list[_FakeResponse],
    *,
    daily_budget_usd: float = 5.0,
) -> tuple[LLMClient, _FakeMessages]:
    msgs = _FakeMessages(responses)
    client = LLMClient(
        api_key="test-key",
        session_factory=session_factory,
        primary_model="claude-sonnet-4-6",
        fallback_model="claude-haiku-4-5",
        daily_budget_usd=daily_budget_usd,
        client_factory=lambda: _FakeAnthropicClient(msgs),
    )
    return client, msgs


async def _fixed_price_provider(_proposal) -> float | None:
    """Returns a deterministic mid for tests — enough for the risk
    manager's entry_price_ref guard to pass and for sizing math to
    produce well-defined stop/TP prices."""
    return 80_000.0


def _running_account_state(
    *,
    equity: float = 1000.0,
    open_positions: list[OpenPositionView] | None = None,
) -> AccountState:
    return AccountState(
        equity=equity,
        high_water_mark=equity,
        daily_starting_equity=equity,
        bot_status="running",
        open_positions=open_positions or [],
        cooldown_until_by_symbol={},
        market_24h_volume_usd=1_000_000_000.0,
        market_last_hour_volume_usd=50_000_000.0,
        exchange_min_notional_usd=10.0,
    )


# ────────────────────────────────────────────────────────────────────────────
# Empty / trivial paths
# ────────────────────────────────────────────────────────────────────────────


class TestEmptyPaths:
    async def test_no_feeds_rejected(self, session_factory) -> None:
        client, _ = _build_llm_client(session_factory, [])
        with pytest.raises(ValueError, match="at least one feed"):
            EventScanner(feeds=[], llm_client=client, time_provider=lambda: _NOW)

    async def test_empty_feed_skips_llm_call(self, session_factory) -> None:
        feed = _FakeFeed(items=[])
        client, msgs = _build_llm_client(session_factory, [])
        scanner = EventScanner(
            feeds=[feed], llm_client=client, time_provider=lambda: _NOW,
        )
        result = await scanner.scan_once(seen_ids=set(), account_equity_usd=1000.0)
        assert result.items_polled == 0
        assert result.items_after_prefilter == 0
        assert result.llm_batches == 0
        assert result.proposals_emitted == 0
        # SDK was never called.
        assert msgs.calls == []

    async def test_all_items_filtered_out_skips_llm(self, session_factory) -> None:
        # Stale items get dropped by the pre-filter.
        feed = _FakeFeed(items=[_feed_item(age_minutes=120)])
        client, msgs = _build_llm_client(session_factory, [])
        scanner = EventScanner(
            feeds=[feed], llm_client=client, time_provider=lambda: _NOW,
        )
        result = await scanner.scan_once(seen_ids=set(), account_equity_usd=1000.0)
        assert result.items_polled == 1
        assert result.items_after_prefilter == 0
        assert result.llm_batches == 0
        assert msgs.calls == []


# ────────────────────────────────────────────────────────────────────────────
# Happy paths
# ────────────────────────────────────────────────────────────────────────────


class TestHappyPath:
    async def test_perp_proposal_surfaces_with_card(self, session_factory) -> None:
        feed = _FakeFeed(items=[_feed_item(id="cp-1")])
        client, msgs = _build_llm_client(
            session_factory,
            [_make_response(proposals=[_good_perp_proposal()])],
        )
        scanner = EventScanner(
            feeds=[feed], llm_client=client, time_provider=lambda: _NOW,
        )
        result = await scanner.scan_once(
            seen_ids=set(), account_equity_usd=1000.0,
        )
        assert result.items_polled == 1
        assert result.items_after_prefilter == 1
        assert result.llm_batches == 1
        assert result.proposals_emitted == 1
        assert len(msgs.calls) == 1
        # Real prompt template used: system contains the venture-style
        # risk philosophy text.
        call = msgs.calls[0]
        assert "venture-style high-variance book" in call["system"]
        assert call["tool_choice"]["name"] == "propose_trades"
        # Outcome: surfaced + has approval card.
        outcome = result.outcomes[0]
        assert outcome.status == "surfaced"
        assert outcome.approval_card is not None
        assert "BTC LONG (Hyperliquid)" in outcome.approval_card
        assert "Confidence: 0.85" in outcome.approval_card

    async def test_polymarket_proposal_skipped_execution(self, session_factory) -> None:
        feed = _FakeFeed(items=[_feed_item(id="i-2", symbols=[], type="polymarket_market")])
        client, _ = _build_llm_client(
            session_factory,
            [_make_response(proposals=[_good_polymarket_proposal()])],
        )
        scanner = EventScanner(
            feeds=[feed], llm_client=client, time_provider=lambda: _NOW,
        )
        result = await scanner.scan_once(
            seen_ids=set(), account_equity_usd=1000.0,
        )
        outcome = result.outcomes[0]
        assert outcome.status == "skipped_execution"
        assert outcome.detail is not None
        assert "Phase 7.5" in outcome.detail
        # Card still rendered for operator visibility.
        assert outcome.approval_card is not None
        assert "Polymarket" in outcome.approval_card
        assert "Phase 7.5" in outcome.approval_card


# ────────────────────────────────────────────────────────────────────────────
# Pre-filter integration
# ────────────────────────────────────────────────────────────────────────────


class TestPrefilterApplied:
    async def test_dedup_removes_seen_items(self, session_factory) -> None:
        feed = _FakeFeed(items=[_feed_item(id="seen-1"), _feed_item(id="new-1")])
        client, msgs = _build_llm_client(
            session_factory,
            [_make_response(proposals=[])],
        )
        scanner = EventScanner(
            feeds=[feed], llm_client=client, time_provider=lambda: _NOW,
        )
        result = await scanner.scan_once(
            seen_ids={"seen-1"}, account_equity_usd=1000.0,
        )
        assert result.items_polled == 2
        assert result.items_after_prefilter == 1
        # The LLM was called once with only the new item.
        assert len(msgs.calls) == 1


# ────────────────────────────────────────────────────────────────────────────
# Risk pre-check at emit time (decision (i))
# ────────────────────────────────────────────────────────────────────────────


class TestRiskPreCheck:
    async def test_perp_rejected_does_not_surface_card(self, session_factory) -> None:
        """A perp proposal that parses cleanly but fails the risk
        pre-check must NOT surface a Telegram card. The operator sees
        only approvable setups.

        Schema constraints (stop in [0.003, 0.10], tp in (0, 0.30])
        mostly mirror the risk manager, so we exercise the path via
        INSUFFICIENT_RR: stop=0.05, tp=0.05 -> RR=1.0 < 1.2 cutoff.
        """
        feed = _FakeFeed(items=[_feed_item(id="i-1")])
        client, _ = _build_llm_client(
            session_factory,
            [_make_response(proposals=[
                _good_perp_proposal(suggested_stop_pct=0.05, suggested_tp_pct=0.05)
            ])],
        )

        async def state_provider(_p: ProposedOrder):
            return _running_account_state()

        scanner = EventScanner(
            feeds=[feed], llm_client=client, time_provider=lambda: _NOW,
            account_state_provider=state_provider,
            current_price_provider=_fixed_price_provider,
        )
        result = await scanner.scan_once(
            seen_ids=set(), account_equity_usd=1000.0,
        )
        outcome = result.outcomes[0]
        assert outcome.status == "rejected_risk"
        assert outcome.approval_card is None
        assert "INSUFFICIENT_RR" in (outcome.detail or "")

    async def test_perp_approved_surfaces_card(self, session_factory) -> None:
        feed = _FakeFeed(items=[_feed_item(id="i-1")])
        client, _ = _build_llm_client(
            session_factory,
            [_make_response(proposals=[_good_perp_proposal()])],
        )
        captured: list[ProposedOrder] = []

        async def state_provider(p: ProposedOrder):
            captured.append(p)
            return _running_account_state()

        scanner = EventScanner(
            feeds=[feed], llm_client=client, time_provider=lambda: _NOW,
            account_state_provider=state_provider,
            current_price_provider=_fixed_price_provider,
        )
        result = await scanner.scan_once(
            seen_ids=set(), account_equity_usd=1000.0,
        )
        outcome = result.outcomes[0]
        assert outcome.status == "surfaced"
        assert outcome.approval_card is not None
        # The pre-check provider was called with a ProposedOrder
        # carrying the LLM-emitted confidence + source_strategy="event".
        assert len(captured) == 1
        assert captured[0].confidence == 0.85
        assert captured[0].source_strategy == "event"

    async def test_polymarket_skips_perp_pre_check(self, session_factory) -> None:
        """Polymarket proposals must not be evaluated against the perp
        risk manager (the perp manager doesn't know about polymarket)."""
        feed = _FakeFeed(items=[_feed_item(id="i-2", type="polymarket_market")])
        client, _ = _build_llm_client(
            session_factory,
            [_make_response(proposals=[_good_polymarket_proposal()])],
        )
        called = False

        async def state_provider(_p: ProposedOrder):
            nonlocal called
            called = True
            return _running_account_state()

        scanner = EventScanner(
            feeds=[feed], llm_client=client, time_provider=lambda: _NOW,
            account_state_provider=state_provider,
        )
        result = await scanner.scan_once(
            seen_ids=set(), account_equity_usd=1000.0,
        )
        assert called is False  # perp provider never invoked
        assert result.outcomes[0].status == "skipped_execution"

    async def test_no_state_provider_surfaces_with_no_perp_risk_state(
        self, session_factory,
    ) -> None:
        """When the scanner has no account_state_provider configured, perp
        proposals surface anyway — operator sees them with the missing-
        state tag in outcomes for debugging."""
        feed = _FakeFeed(items=[_feed_item(id="i-1")])
        client, _ = _build_llm_client(
            session_factory,
            [_make_response(proposals=[_good_perp_proposal()])],
        )
        scanner = EventScanner(
            feeds=[feed], llm_client=client, time_provider=lambda: _NOW,
            account_state_provider=None,
        )
        result = await scanner.scan_once(
            seen_ids=set(), account_equity_usd=1000.0,
        )
        # No provider == no pre-check; the scanner surfaces the card.
        outcome = result.outcomes[0]
        assert outcome.status == "surfaced"
        assert outcome.approval_card is not None

    async def test_provider_returns_none_marks_no_perp_risk_state(
        self, session_factory,
    ) -> None:
        feed = _FakeFeed(items=[_feed_item(id="i-1")])
        client, _ = _build_llm_client(
            session_factory,
            [_make_response(proposals=[_good_perp_proposal()])],
        )

        async def state_provider(_p: ProposedOrder):
            return None  # caller couldn't build state for this symbol

        scanner = EventScanner(
            feeds=[feed], llm_client=client, time_provider=lambda: _NOW,
            account_state_provider=state_provider,
        )
        result = await scanner.scan_once(
            seen_ids=set(), account_equity_usd=1000.0,
        )
        outcome = result.outcomes[0]
        assert outcome.status == "no_perp_risk_state"
        assert outcome.approval_card is None


# ────────────────────────────────────────────────────────────────────────────
# Batching + caps
# ────────────────────────────────────────────────────────────────────────────


class TestBatchingAndCaps:
    async def test_oversize_window_splits_into_batches(self, session_factory) -> None:
        # 25 items -> two batches at default batch size 20.
        items = [_feed_item(id=f"i-{i}") for i in range(25)]
        feed = _FakeFeed(items=items)
        client, msgs = _build_llm_client(
            session_factory,
            [
                _make_response(proposals=[]),
                _make_response(proposals=[]),
            ],
        )
        scanner = EventScanner(
            feeds=[feed], llm_client=client, time_provider=lambda: _NOW,
        )
        result = await scanner.scan_once(
            seen_ids=set(), account_equity_usd=1000.0,
        )
        assert result.items_polled == 25
        assert result.llm_batches == 2
        assert len(msgs.calls) == 2

    async def test_proposal_cap_applied(self, session_factory) -> None:
        """If the LLM somehow returns more than max_proposals_per_scan,
        the scanner caps the tail."""
        feed = _FakeFeed(items=[_feed_item(id="i-1")])
        client, _ = _build_llm_client(
            session_factory,
            [_make_response(proposals=[
                _good_perp_proposal(item_ids=["i-1"]),
                _good_perp_proposal(item_ids=["i-1"]),
                _good_perp_proposal(item_ids=["i-1"]),
                _good_perp_proposal(item_ids=["i-1"]),  # 4th — over cap of 3
            ])],
        )
        scanner = EventScanner(
            feeds=[feed], llm_client=client, time_provider=lambda: _NOW,
            max_proposals_per_scan=3,
        )
        result = await scanner.scan_once(
            seen_ids=set(), account_equity_usd=1000.0,
        )
        assert result.proposals_emitted == 3


# ────────────────────────────────────────────────────────────────────────────
# Halt + approval submit
# ────────────────────────────────────────────────────────────────────────────


class TestHaltAndSubmit:
    @freeze_time(_NOW)
    async def test_budget_halt_propagates(self, session_factory) -> None:
        """LLMScannerHalted from the client must propagate from
        scan_once() so the caller (or run() loop) can handle it."""
        from thabrew.storage.models import LLMCall

        # Seed an llm_calls row past the halt threshold so the client
        # raises before issuing any call.
        async with session_factory() as session:
            session.add(
                LLMCall(
                    id="seed-halt",
                    timestamp=_NOW,
                    model="claude-sonnet-4-6",
                    purpose="seed",
                    input_tokens=0, output_tokens=0,
                    cost_usd=999.0,  # well past 2x of any reasonable budget
                    latency_ms=0,
                    request_hash="seed",
                    response={},
                )
            )
            await session.commit()

        feed = _FakeFeed(items=[_feed_item(id="i-1")])
        client, _ = _build_llm_client(
            session_factory, [], daily_budget_usd=5.0,
        )
        scanner = EventScanner(
            feeds=[feed], llm_client=client, time_provider=lambda: _NOW,
        )
        with pytest.raises(LLMScannerHalted):
            await scanner.scan_once(
                seen_ids=set(), account_equity_usd=1000.0,
            )

    async def test_approval_submit_invoked_on_surfaced(self, session_factory) -> None:
        feed = _FakeFeed(items=[_feed_item(id="i-1")])
        client, _ = _build_llm_client(
            session_factory,
            [_make_response(proposals=[_good_perp_proposal()])],
        )

        captured: list[tuple[str, str, str]] = []  # (venue, card-head, signal_id)

        async def submit_fn(p, card, signal_id):
            captured.append((p.venue, card.splitlines()[0], signal_id))

        scanner = EventScanner(
            feeds=[feed], llm_client=client, time_provider=lambda: _NOW,
            approval_submit=submit_fn,
        )
        await scanner.scan_once(
            seen_ids=set(), account_equity_usd=1000.0,
        )
        assert len(captured) == 1
        venue, header, signal_id = captured[0]
        assert venue == "hyperliquid"
        assert "BTC LONG" in header
        assert signal_id  # uuid threaded through to the submit callback


# ────────────────────────────────────────────────────────────────────────────
# Phase 7.6d: system_events persistence
# ────────────────────────────────────────────────────────────────────────────


class TestSystemEventPersistence:
    """When constructed with a session_factory, each scan_once() tick
    writes a `kind="scanner"` row summarising the pass — items polled,
    proposals emitted, batches. The dashboard's bot-status panel
    surfaces this as a scanner heartbeat proxy."""

    async def test_scan_writes_scanner_row(self, session_factory) -> None:
        from sqlalchemy import select

        from thabrew.storage.models import SystemEvent

        feed = _FakeFeed(items=[_feed_item()])
        client, _ = _build_llm_client(
            session_factory,
            [_make_response(proposals=[])],
        )
        scanner = EventScanner(
            feeds=[feed], llm_client=client, time_provider=lambda: _NOW,
            session_factory=session_factory,
        )
        await scanner.scan_once(seen_ids=set(), account_equity_usd=1000.0)

        async with session_factory() as s:
            rows = (await s.execute(
                select(SystemEvent).where(SystemEvent.kind == "scanner")
            )).scalars().all()
        assert len(rows) == 1
        payload = rows[0].payload
        assert payload["items_polled"] == 1
        assert payload["proposals_emitted"] == 0
        assert payload["llm_batches"] == 1
        assert rows[0].source == "event_scanner"
        assert rows[0].severity == "info"

    async def test_no_session_factory_skips_persistence(
        self, session_factory,
    ) -> None:
        """Pre-7.6d behaviour: when no session_factory passed for
        persistence, the scanner still runs but writes nothing to
        system_events."""
        from sqlalchemy import select

        from thabrew.storage.models import SystemEvent

        feed = _FakeFeed(items=[_feed_item()])
        client, _ = _build_llm_client(
            session_factory,
            [_make_response(proposals=[])],
        )
        # NOTE: session_factory passed to LLMClient for cost tracking,
        # but NOT to the EventScanner — so no scanner row gets written.
        scanner = EventScanner(
            feeds=[feed], llm_client=client, time_provider=lambda: _NOW,
        )
        await scanner.scan_once(seen_ids=set(), account_equity_usd=1000.0)

        async with session_factory() as s:
            rows = (await s.execute(
                select(SystemEvent).where(SystemEvent.kind == "scanner")
            )).scalars().all()
        assert rows == []

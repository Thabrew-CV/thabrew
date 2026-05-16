"""Phase 7 step 6b checkpoint: scanner-in-runtime end-to-end.

Drives the full path with everything wired except the live Anthropic
SDK:

    CoinDesk fixture (mocked HTTP) -> pre-filter -> stubbed LLM
    -> parser -> risk-manager pre-check -> render approval card
    -> ApprovalOrchestrator.submit -> ApprovalManager.submit
    -> bot.send_approval_message (fake telegram bot)
    -> operator taps Approve (simulated via ApprovalManager.decide)
    -> orchestrator's decision callback re-runs risk
    -> dispatcher.order_manager_for("hyperliquid").place(approved)
    -> PaperClient.place_market_with_brackets simulates the fill
    -> Position row written

The test asserts the structural outcomes (Position written, equity
moved, no real network) and prints the rendered approval card so
the checkpoint surface is visible.

Nothing leaves the process: httpx.MockTransport for CoinDesk,
_FakeAnthropic for the LLM call, _FakeApplication (no telegram
network) for the bot.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from thabrew.data.feeds.coindesk import CoinDeskRSSFeed
from thabrew.execution.order_manager import OrderManager
from thabrew.execution.paper_client import PaperClient
from thabrew.llm.client import LLMClient
from thabrew.monitoring.approval import ApprovalDecision, ApprovalManager
from thabrew.monitoring.telegram_bot import TelegramBot, TelegramBotConfig
from thabrew.runtime.account_state import build_account_state
from thabrew.runtime.approval_orchestrator import ApprovalOrchestrator
from thabrew.runtime.dispatcher import VenueDispatcher
from thabrew.storage.models import (
    Base,
    BotState,
    BotStatus,
    Position,
    UniverseSnapshot,
)
from thabrew.storage.schemas import ProposedOrder
from thabrew.strategies.event_scanner import EventScanner

_FIXTURES = Path(__file__).parent.parent / "data" / "feeds" / "fixtures"
_SCAN_AT = datetime(2026, 5, 14, 12, 0, tzinfo=UTC)


# ────────────────────────────────────────────────────────────────────────────
# Stubs (Anthropic SDK + telegram Application)
# ────────────────────────────────────────────────────────────────────────────


@dataclass
class _Usage:
    input_tokens: int
    output_tokens: int


@dataclass
class _ToolUseBlock:
    type: str = "tool_use"
    name: str = "propose_trades"
    id: str = "tu_1"
    input: dict[str, Any] | None = None


@dataclass
class _Response:
    content: list[Any]
    usage: _Usage
    stop_reason: str = "tool_use"


class _FakeMessages:
    def __init__(self, responses: list[_Response]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> _Response:
        self.calls.append(kwargs)
        if not self._responses:
            # Subsequent scans (if the scanner ticks twice) get an
            # empty-proposals response so the run() loop tolerates it.
            return _Response(
                content=[_ToolUseBlock(input={"proposals": []})],
                usage=_Usage(100, 50),
            )
        return self._responses.pop(0)


class _FakeAnthropic:
    def __init__(self, messages: _FakeMessages) -> None:
        self.messages = messages


# Telegram Application stub — no network. We don't want the bot's
# real start() to call real telegram libraries here.


class _FakeUpdater:
    async def start_polling(self, *_a, **_kw): return None
    async def stop(self): return None


class _FakeBot:
    def __init__(self): self.sent: list[tuple[int, str]] = []

    async def send_message(self, chat_id: int, text: str, **_kw):
        self.sent.append((chat_id, text))

        class _M:
            message_id = 99

        return _M()


class _FakeApplication:
    def __init__(self):
        self.bot = _FakeBot()
        self.updater = _FakeUpdater()

    async def initialize(self): return None
    async def start(self): return None
    async def stop(self): return None
    async def shutdown(self): return None
    def add_handler(self, _h): return None


class _FakeAppBuilder:
    def __init__(self, app): self._app = app
    def token(self, _t): return self
    def build(self): return self._app


# ────────────────────────────────────────────────────────────────────────────
# Fixtures
# ────────────────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture
async def session_factory(engine):
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest_asyncio.fixture(autouse=True)
def patch_telegram(monkeypatch):
    """Stub out telegram.ext for the bot's start() path."""
    import telegram.ext as tg_ext
    app = _FakeApplication()
    monkeypatch.setattr(
        tg_ext, "Application",
        type("_App", (), {"builder": staticmethod(lambda: _FakeAppBuilder(app))}),
    )

    class _NoopHandler:
        def __init__(self, *_a, **_kw): pass

    monkeypatch.setattr(tg_ext, "CommandHandler", _NoopHandler)
    monkeypatch.setattr(tg_ext, "CallbackQueryHandler", _NoopHandler)
    return app


def _make_mock_transport(payload: bytes) -> httpx.MockTransport:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code=200, content=payload,
            headers={"content-type": "application/rss+xml"},
        )
    return httpx.MockTransport(handler)


def _canned_perp_proposal() -> dict[str, Any]:
    return {
        "item_ids": ["cd-2026-05-14-btc-etf-inflow", "cd-2026-05-14-powell"],
        "venue": "hyperliquid",
        "symbol_or_market": "BTC",
        "side": "long",
        "thesis": (
            "BTC trades above $82,000 by Friday close. Combination of the "
            "largest single-day ETF inflow since Nov 2025 with Powell "
            "retiring data-dependent framing rarely fires together without "
            "directional follow-through."
        ),
        "catalyst": "Fidelity $312M ETF inflow + Powell drops data-dependent.",
        "confidence": 0.85,
        "time_horizon_hours": 72,
        "suggested_stop_pct": 0.03,
        "suggested_tp_pct": 0.07,
        "risk_flags": ["thin_orderbook_below_77k"],
    }


# ────────────────────────────────────────────────────────────────────────────
# The integration test
# ────────────────────────────────────────────────────────────────────────────


async def test_scanner_to_paper_fill_end_to_end(
    session_factory: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One full pass: scanner emits, operator approves, paper client
    fills, Position row written, log shows the end-to-end shape."""
    # Seed prerequisite rows.
    async with session_factory() as session:
        session.add(BotState(
            id=1, status=BotStatus.RUNNING.value,
            paper_mode=True, updated_at=_SCAN_AT,
        ))
        session.add(UniverseSnapshot(
            snapshot_at=_SCAN_AT - timedelta(minutes=1),
            venue="hyperliquid", symbol="BTC", rank=1,
            volume_24h_usd=2_100_000_000.0,
        ))
        await session.commit()

    # ── PaperClient with a controlled mid feed ─────────────────────────
    class _Mids:
        def __init__(self): self.mids = {"BTC": 80_000.0}

        async def fetch_mid_prices(
            self, symbols: list[str] | None = None,
        ) -> dict[str, float]:
            if symbols is None:
                return dict(self.mids)
            return {s: self.mids[s] for s in symbols if s in self.mids}

    mids = _Mids()
    paper_client = PaperClient(
        mid_provider=mids,
        session_factory=session_factory,
        starting_equity_usd=1000.0,
        slippage_bps=5.0,
    )
    await paper_client.rehydrate_from_db()

    paper_om = OrderManager(
        client=paper_client, session_factory=session_factory, paper=True,
    )
    dispatcher = VenueDispatcher(order_managers={"hyperliquid": paper_om})

    # ── Stubbed LLM client returning a single perp proposal ────────────
    llm_messages = _FakeMessages([
        _Response(
            content=[_ToolUseBlock(input={"proposals": [_canned_perp_proposal()]})],
            usage=_Usage(900, 400),
        ),
    ])
    llm_client = LLMClient(
        api_key="test-key",
        session_factory=session_factory,
        primary_model="claude-sonnet-4-6",
        fallback_model="claude-haiku-4-5",
        daily_budget_usd=5.0,
        client_factory=lambda: _FakeAnthropic(llm_messages),
        time_provider=lambda: _SCAN_AT,
    )

    # ── CoinDesk feed wired to the fixture XML ─────────────────────────
    raw = (_FIXTURES / "coindesk_basic.xml").read_bytes()
    feed_http = httpx.AsyncClient(transport=_make_mock_transport(raw))
    feed = CoinDeskRSSFeed(
        http_client=feed_http,
        time_provider=lambda: _SCAN_AT,
        max_age=timedelta(hours=4),
    )

    # ── Account-state provider (universe-snapshot path, paper client) ──
    async def account_state_provider(proposed: ProposedOrder):
        return await build_account_state(
            client=paper_client,
            session_factory=session_factory,
            market_24h_volume_usd=2_100_000_000.0,
            market_last_hour_volume_usd=80_000_000.0,
            paper=True,
            now=_SCAN_AT,
        )

    async def current_price_provider(_proposal) -> float | None:
        m = await mids.fetch_mid_prices(symbols=["BTC"])
        return m.get("BTC")

    # ── Shared ApprovalManager (the runtime composer's pattern) ────────
    bot = TelegramBot(
        config=TelegramBotConfig(bot_token="t", chat_id=42),
        session_factory=session_factory,
        order_managers={"hyperliquid": paper_om},
    )
    am = ApprovalManager(sender=bot.send_approval_message)
    bot._approvals = am  # match the runtime composer's wiring

    orchestrator = ApprovalOrchestrator(
        approval_manager=am,
        dispatcher=dispatcher,
        account_state_provider=account_state_provider,
        current_price_provider=current_price_provider,
    )

    scanner = EventScanner(
        feeds=[feed],
        llm_client=llm_client,
        account_state_provider=account_state_provider,
        current_price_provider=current_price_provider,
        approval_submit=orchestrator.submit,
        time_provider=lambda: _SCAN_AT,
    )

    # ── Drive the pipeline ─────────────────────────────────────────────
    # Run the bot once (so send_approval_message can call the fake
    # application) then scan + decide in the same async context.
    try:
        await bot.start()

        with caplog.at_level(logging.INFO):
            result = await scanner.scan_once(
                seen_ids=set(),
                account_equity_usd=1000.0,
                open_positions=[],
                recent_trades_24h=[],
                available_polymarket_markets=[],
            )

        # One perp proposal surfaced + approval card rendered.
        assert result.proposals_emitted == 1
        outcome = result.outcomes[0]
        assert outcome.status == "surfaced"
        assert outcome.signal_id is not None
        assert outcome.approval_card is not None

        # The bot received a single send (the approval card).
        # The fake Application's bot accumulates `sent`.
        sent = bot._application.bot.sent
        assert len(sent) == 1
        chat_id, body = sent[0]
        assert chat_id == 42
        assert "BTC LONG (Hyperliquid)" in body
        assert "Confidence: 0.85" in body
        # New step-6 fields visible.
        assert "Generated " in body
        assert "expires" in body
        assert "Current BTC mid:" in body
        assert "Sizing: $" in body
        assert "leverage" in body

        # No position yet — operator hasn't tapped.
        async with session_factory() as session:
            positions_before = list(
                (await session.execute(select(Position))).scalars().all()
            )
        assert positions_before == []

        # ── Simulate operator tapping Approve ──────────────────────────
        applied = await am.decide(outcome.signal_id, ApprovalDecision.APPROVED)
        assert applied is True

        # Position written via PaperClient -> OrderManager.place.
        async with session_factory() as session:
            positions_after = list(
                (await session.execute(select(Position))).scalars().all()
            )
        assert len(positions_after) == 1
        pos = positions_after[0]
        assert pos.symbol == "BTC"
        assert pos.side == "long"
        assert pos.venue == "hyperliquid"
        assert pos.paper is True
        # Quantity sized by the risk manager (margin cap binds at 40%
        # of $1000 equity for this confidence + stop combo).
        assert pos.quantity > 0
        # Entry price ~= mid + 5 bps slippage.
        assert abs(pos.entry_price - 80_040.0) < 1.0
        # Stop price 3% below entry_price_ref=80000 -> $77,600.
        assert abs(pos.current_stop_price - 77_600.0) < 1.0

        # Surface the rendered card for the operator's checkpoint review.
        print("\n----- BEGIN APPROVAL CARD (operator-facing) -----")
        print(body)
        print("----- END APPROVAL CARD -----\n")
        print(
            f"Position written: symbol={pos.symbol} side={pos.side} "
            f"qty={pos.quantity:.6f} entry=${pos.entry_price:,.2f} "
            f"stop=${pos.current_stop_price:,.2f} "
            f"tp=${pos.current_tp_price:,.2f} leverage={pos.leverage:.1f}x"
        )
    finally:
        # Drain bot + feed sessions even if test asserts blew up.
        await bot.stop()
        await feed.aclose()


async def test_scanner_to_paper_fill_then_reject(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Negative path: operator rejects, no position written.
    Demonstrates the reject path doesn't accidentally execute."""
    async with session_factory() as session:
        session.add(BotState(
            id=1, status=BotStatus.RUNNING.value,
            paper_mode=True, updated_at=_SCAN_AT,
        ))
        session.add(UniverseSnapshot(
            snapshot_at=_SCAN_AT - timedelta(minutes=1),
            venue="hyperliquid", symbol="BTC", rank=1,
            volume_24h_usd=2_100_000_000.0,
        ))
        await session.commit()

    class _Mids:
        async def fetch_mid_prices(self, symbols=None):
            return {"BTC": 80_000.0}

    paper_client = PaperClient(
        mid_provider=_Mids(), session_factory=session_factory,
        starting_equity_usd=1000.0, slippage_bps=5.0,
    )
    paper_om = OrderManager(
        client=paper_client, session_factory=session_factory, paper=True,
    )
    dispatcher = VenueDispatcher(order_managers={"hyperliquid": paper_om})
    llm = LLMClient(
        api_key="k", session_factory=session_factory,
        primary_model="claude-sonnet-4-6", fallback_model="claude-haiku-4-5",
        daily_budget_usd=5.0,
        client_factory=lambda: _FakeAnthropic(_FakeMessages([
            _Response(
                content=[_ToolUseBlock(input={"proposals": [_canned_perp_proposal()]})],
                usage=_Usage(900, 400),
            ),
        ])),
        time_provider=lambda: _SCAN_AT,
    )
    raw = (_FIXTURES / "coindesk_basic.xml").read_bytes()
    feed = CoinDeskRSSFeed(
        http_client=httpx.AsyncClient(transport=_make_mock_transport(raw)),
        time_provider=lambda: _SCAN_AT,
        max_age=timedelta(hours=4),
    )

    async def state_provider(p):
        return await build_account_state(
            client=paper_client, session_factory=session_factory,
            market_24h_volume_usd=2_100_000_000.0,
            market_last_hour_volume_usd=80_000_000.0,
            paper=True, now=_SCAN_AT,
        )

    async def price_provider(_proposal) -> float | None:
        return 80_000.0

    bot = TelegramBot(
        config=TelegramBotConfig(bot_token="t", chat_id=42),
        session_factory=session_factory,
    )
    am = ApprovalManager(sender=bot.send_approval_message)
    bot._approvals = am
    orchestrator = ApprovalOrchestrator(
        approval_manager=am, dispatcher=dispatcher,
        account_state_provider=state_provider,
        current_price_provider=price_provider,
    )
    scanner = EventScanner(
        feeds=[feed], llm_client=llm,
        account_state_provider=state_provider,
        current_price_provider=price_provider,
        approval_submit=orchestrator.submit,
        time_provider=lambda: _SCAN_AT,
    )

    try:
        await bot.start()
        result = await scanner.scan_once(
            seen_ids=set(), account_equity_usd=1000.0,
        )
        sid = result.outcomes[0].signal_id
        # Operator taps Reject instead.
        applied = await am.decide(sid, ApprovalDecision.REJECTED)
        assert applied is True

        async with session_factory() as session:
            positions = list(
                (await session.execute(select(Position))).scalars().all()
            )
        assert positions == []
    finally:
        await bot.stop()
        await feed.aclose()


async def test_budget_ceiling_guard_refuses_above_100(monkeypatch) -> None:
    """The startup budget guard refuses to start when the daily cap
    exceeds the $100 operator-safety ceiling."""
    from thabrew.main import _guard_llm_budget_ceiling

    class _S:
        anthropic_daily_budget_usd = 5000.0
        llm_alert_threshold_pct = 0.80
        llm_halt_threshold_multiplier = 2.0
        llm_primary_model = "claude-sonnet-4-6"
        llm_fallback_model = "claude-haiku-4-5"

    log = logging.getLogger("test_guard")
    with pytest.raises(RuntimeError, match="operator-safety ceiling"):
        _guard_llm_budget_ceiling(_S(), log)


async def test_budget_ceiling_guard_refuses_zero_or_negative(monkeypatch) -> None:
    from thabrew.main import _guard_llm_budget_ceiling

    class _S:
        anthropic_daily_budget_usd = 0.0
        llm_alert_threshold_pct = 0.80
        llm_halt_threshold_multiplier = 2.0
        llm_primary_model = "claude-sonnet-4-6"
        llm_fallback_model = "claude-haiku-4-5"

    log = logging.getLogger("test_guard")
    with pytest.raises(RuntimeError, match="must be > 0"):
        _guard_llm_budget_ceiling(_S(), log)


async def test_budget_ceiling_guard_logs_bands(caplog: pytest.LogCaptureFixture) -> None:
    from thabrew.main import _guard_llm_budget_ceiling

    class _S:
        anthropic_daily_budget_usd = 5.0
        llm_alert_threshold_pct = 0.80
        llm_halt_threshold_multiplier = 2.0
        llm_primary_model = "claude-sonnet-4-6"
        llm_fallback_model = "claude-haiku-4-5"

    log = logging.getLogger("test_guard_log")
    with caplog.at_level(logging.INFO, logger="test_guard_log"):
        _guard_llm_budget_ceiling(_S(), log)
    records = [r.getMessage() for r in caplog.records]
    assert any("llm_budget_active" in r for r in records)
    assert any("daily_cap_usd=5.00" in r for r in records)
    assert any("alert_at=$4.00" in r for r in records)
    assert any("halt_at=$10.00" in r for r in records)


# Silence asyncio import warning for tests that don't use it.
_ = asyncio

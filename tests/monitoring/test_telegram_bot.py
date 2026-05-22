"""Tests for thabrew.monitoring.telegram_bot.

The bulk of the bot's behaviour is the view-formatting + approval state
machine, both tested separately. Here we cover:
  - chat-id authorisation gate (the trust anchor)
  - /halt and /resume DB writes
  - config construction from settings
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    async_sessionmaker,
    create_async_engine,
)

from thabrew.monitoring.telegram_bot import (
    TelegramBot,
    TelegramBotConfig,
    _set_bot_status,
)
from thabrew.storage.models import Base, BotState, BotStatus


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


# Minimal Update-shaped fake (we don't need the real telegram.Update).
@dataclass
class _FakeChat:
    id: int


@dataclass
class _FakeUpdate:
    effective_chat: _FakeChat | None


# ── Authorisation ──────────────────────────────────────────────────────────


class TestAuthorize:
    def test_accepts_configured_chat(self, session_factory):
        bot = TelegramBot(
            config=TelegramBotConfig(bot_token="x", chat_id=12345),
            session_factory=session_factory,
        )
        update = _FakeUpdate(effective_chat=_FakeChat(id=12345))
        assert bot._authorize(update) is True

    def test_rejects_other_chat(self, session_factory):
        bot = TelegramBot(
            config=TelegramBotConfig(bot_token="x", chat_id=12345),
            session_factory=session_factory,
        )
        update = _FakeUpdate(effective_chat=_FakeChat(id=99999))
        assert bot._authorize(update) is False

    def test_rejects_no_chat(self, session_factory):
        bot = TelegramBot(
            config=TelegramBotConfig(bot_token="x", chat_id=12345),
            session_factory=session_factory,
        )
        update = _FakeUpdate(effective_chat=None)
        assert bot._authorize(update) is False


# ── /halt and /resume DB transitions ──────────────────────────────────────


class TestHaltTransitions:
    async def test_set_status_creates_row_if_missing(self, session_factory):
        await _set_bot_status(session_factory, BotStatus.HALTED_MANUAL, reason="testing")
        async with session_factory() as session:
            state = await session.get(BotState, 1)
            assert state is not None
            assert state.status == "halted_manual"
            assert state.halt_reason == "testing"
            assert state.halted_at is not None

    async def test_resume_clears_halt_metadata(self, session_factory):
        await _set_bot_status(session_factory, BotStatus.HALTED_MANUAL, reason="prior")
        await _set_bot_status(session_factory, BotStatus.RUNNING, reason=None)
        async with session_factory() as session:
            state = await session.get(BotState, 1)
            assert state.status == "running"
            assert state.halt_reason is None
            assert state.halted_at is None


# ── Config construction ───────────────────────────────────────────────────


class TestConfigFromSettings:
    def test_missing_token_raises(self):
        class FakeSettings:
            telegram_bot_token = None
            telegram_chat_id = "12345"
        with pytest.raises(ValueError, match="TELEGRAM_BOT_TOKEN"):
            TelegramBotConfig.from_settings(FakeSettings())

    def test_missing_chat_id_raises(self):
        from pydantic import SecretStr

        class FakeSettings:
            telegram_bot_token = SecretStr("dummy-token")
            telegram_chat_id = None
        with pytest.raises(ValueError, match="TELEGRAM_CHAT_ID"):
            TelegramBotConfig.from_settings(FakeSettings())

    def test_happy_path(self):
        from pydantic import SecretStr

        class FakeSettings:
            telegram_bot_token = SecretStr("token-abc")
            telegram_chat_id = "12345"
        cfg = TelegramBotConfig.from_settings(FakeSettings())
        assert cfg.bot_token == "token-abc"
        assert cfg.chat_id == 12345


# ── /close order-manager registration (regression) ─────────────────────────
#
# The composer builds the bot before the OrderManagers exist, so without
# register_order_managers() the /close command failed live with
# "no order manager registered for venue 'hyperliquid'". These lock the fix.


@dataclass
class _FakeMessage:
    sent: list[str]

    async def reply_text(self, text: str) -> None:
        self.sent.append(text)


@dataclass
class _FakeUpdateMsg:
    effective_chat: _FakeChat | None
    message: _FakeMessage


@dataclass
class _FakeCtx:
    args: list[str]


@dataclass
class _FakeTrade:
    side: str = "short"
    entry_price: float = 9.43
    exit_price: float = 9.40
    realized_pnl: float = 0.0


class _FakeOM:
    def __init__(self) -> None:
        self.closed: list[tuple[str, str]] = []

    async def force_close(self, symbol: str, *, reason: str) -> _FakeTrade:
        self.closed.append((symbol, reason))
        return _FakeTrade()


async def _seed_position(session_factory, *, symbol="AVAX", venue="hyperliquid"):
    from datetime import UTC, datetime

    from thabrew.storage.models import Position

    async with session_factory() as s:
        s.add(Position(
            id="p1", signal_id=None, symbol=symbol, venue=venue, side="short",
            entry_time=datetime.now(UTC), entry_price=9.43, quantity=0.01,
            leverage=2.0, current_stop_price=9.9, current_tp_price=8.5,
        ))
        await s.commit()


class TestCloseCommandWiring:
    def _bot(self, session_factory):
        return TelegramBot(
            config=TelegramBotConfig(bot_token="x", chat_id=1),
            session_factory=session_factory,
        )

    async def test_close_fails_without_registered_managers(self, session_factory):
        # Reproduces the live bug: no managers registered -> command errors.
        await _seed_position(session_factory)
        bot = self._bot(session_factory)
        msg = _FakeMessage(sent=[])
        update = _FakeUpdateMsg(effective_chat=_FakeChat(id=1), message=msg)
        await bot._cmd_close(update, _FakeCtx(args=["AVAX"]))
        assert any("no order manager registered" in m for m in msg.sent)

    async def test_register_then_close_invokes_force_close(self, session_factory):
        # The fix: after register_order_managers, /close flattens the position.
        await _seed_position(session_factory)
        bot = self._bot(session_factory)
        om = _FakeOM()
        bot.register_order_managers({"hyperliquid": om})  # type: ignore[dict-item]
        msg = _FakeMessage(sent=[])
        update = _FakeUpdateMsg(effective_chat=_FakeChat(id=1), message=msg)
        await bot._cmd_close(update, _FakeCtx(args=["AVAX"]))
        assert om.closed == [("AVAX", "manual_telegram")]
        assert any("closed hyperliquid:AVAX" in m for m in msg.sent)

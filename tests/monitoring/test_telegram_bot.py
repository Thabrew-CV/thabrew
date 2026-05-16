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

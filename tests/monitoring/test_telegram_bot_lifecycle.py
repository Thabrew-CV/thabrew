"""Lifecycle tests for `TelegramBot` (Phase 7 step 6b additions).

Cover:
  - run() / request_stop() drive start -> wait -> stop cleanly.
  - request_stop() called before run() is a no-op (not an error).
  - send_text + send_approval_message raise when called before start().
  - External ApprovalManager + AlertRouter passed at construction are
    preserved (not overwritten) at start().
  - Internal ApprovalManager + AlertRouter are constructed at start()
    when no external instance is supplied.

The python-telegram-bot Application is replaced with a fake that
records the start/stop/initialize sequence without opening any
network sockets.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    async_sessionmaker,
    create_async_engine,
)

from thabrew.monitoring.alerts import AlertRouter
from thabrew.monitoring.approval import ApprovalManager
from thabrew.monitoring.telegram_bot import TelegramBot, TelegramBotConfig
from thabrew.storage.models import Base

# ────────────────────────────────────────────────────────────────────────────
# Fake telegram Application — no network, records lifecycle calls
# ────────────────────────────────────────────────────────────────────────────


class _FakeUpdater:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def start_polling(self, *_a: Any, **_kw: Any) -> None:
        self.calls.append("start_polling")

    async def stop(self) -> None:
        self.calls.append("stop")


class _FakeBot:
    """python-telegram-bot's app.bot exposes send_message. Tests don't
    exercise that path here (it's only invoked when send_text /
    send_approval_message are called *after* start)."""

    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, chat_id: int, text: str, **kwargs: Any):
        self.sent.append((chat_id, text))

        class _Msg:
            message_id = 42

        return _Msg()


class _FakeApplication:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.bot = _FakeBot()
        self.updater = _FakeUpdater()
        self._handlers: list[Any] = []

    async def initialize(self) -> None:
        self.calls.append("initialize")

    async def start(self) -> None:
        self.calls.append("start")

    async def stop(self) -> None:
        self.calls.append("stop")

    async def shutdown(self) -> None:
        self.calls.append("shutdown")

    def add_handler(self, h: Any) -> None:
        self._handlers.append(h)


class _FakeAppBuilder:
    """Mimics `Application.builder().token(...).build()`."""

    def __init__(self, app: _FakeApplication) -> None:
        self._app = app

    def token(self, _t: str) -> _FakeAppBuilder:
        return self

    def build(self) -> _FakeApplication:
        return self._app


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


def _patch_application(monkeypatch: pytest.MonkeyPatch) -> _FakeApplication:
    """Patch `telegram.ext.Application.builder` to return a fake builder
    that produces a recordable _FakeApplication. CallbackQueryHandler
    and CommandHandler are patched to no-op classes so add_handler
    accepts them."""
    fake_app = _FakeApplication()

    # The bot imports these lazily inside start(); patch the source
    # module attributes the bot reads.
    import telegram.ext as tg_ext

    monkeypatch.setattr(
        tg_ext, "Application",
        type("_AppStatic", (), {"builder": staticmethod(lambda: _FakeAppBuilder(fake_app))}),
    )

    class _NoopHandler:
        def __init__(self, *_a: Any, **_kw: Any) -> None: pass

    monkeypatch.setattr(tg_ext, "CommandHandler", _NoopHandler)
    monkeypatch.setattr(tg_ext, "CallbackQueryHandler", _NoopHandler)
    return fake_app


def _make_bot(session_factory, **kwargs) -> TelegramBot:
    return TelegramBot(
        config=TelegramBotConfig(bot_token="test-token", chat_id=42),
        session_factory=session_factory,
        **kwargs,
    )


# ────────────────────────────────────────────────────────────────────────────
# Lazy-sender guards
# ────────────────────────────────────────────────────────────────────────────


class TestLazySendersGuardBeforeStart:
    async def test_send_text_raises_before_start(self, session_factory) -> None:
        bot = _make_bot(session_factory)
        with pytest.raises(RuntimeError, match="not started"):
            await bot.send_text("hi")

    async def test_send_approval_raises_before_start(self, session_factory) -> None:
        bot = _make_bot(session_factory)
        with pytest.raises(RuntimeError, match="not started"):
            await bot.send_approval_message("hi", None)


# ────────────────────────────────────────────────────────────────────────────
# External AM / AlertRouter injection
# ────────────────────────────────────────────────────────────────────────────


class TestExternalInjection:
    async def test_external_approval_manager_preserved(
        self, session_factory, monkeypatch,
    ) -> None:
        """When constructed with an external ApprovalManager, start()
        must NOT overwrite it. The same instance the caller holds is
        what the bot's callback handler dispatches to."""
        _patch_application(monkeypatch)
        external_am = ApprovalManager(
            sender=lambda text, kb: _async_noop(1),  # type: ignore[arg-type]
        )
        bot = _make_bot(session_factory, approval_manager=external_am)
        await bot.start()
        try:
            assert bot.approvals is external_am
        finally:
            await bot.stop()

    async def test_external_alert_router_preserved(
        self, session_factory, monkeypatch,
    ) -> None:
        _patch_application(monkeypatch)
        external_router = AlertRouter(
            send=lambda text: _async_noop(None),  # type: ignore[arg-type]
        )
        bot = _make_bot(session_factory, alert_router=external_router)
        await bot.start()
        try:
            assert bot.alerts is external_router
        finally:
            await bot.stop()

    async def test_internal_am_constructed_when_none_passed(
        self, session_factory, monkeypatch,
    ) -> None:
        _patch_application(monkeypatch)
        bot = _make_bot(session_factory)  # no external instances
        await bot.start()
        try:
            assert isinstance(bot.approvals, ApprovalManager)
            assert isinstance(bot.alerts, AlertRouter)
        finally:
            await bot.stop()


# ────────────────────────────────────────────────────────────────────────────
# run() / request_stop() lifecycle
# ────────────────────────────────────────────────────────────────────────────


class TestRunLifecycle:
    async def test_run_starts_waits_stops(
        self, session_factory, monkeypatch,
    ) -> None:
        """run() must call start() (initialize + app.start +
        updater.start_polling), then block on the stop event, then call
        stop() (updater.stop + app.stop + app.shutdown). We verify by
        kicking request_stop() from a sibling task after a short
        delay."""
        fake_app = _patch_application(monkeypatch)
        bot = _make_bot(session_factory)

        async def stopper():
            await asyncio.sleep(0.01)
            bot.request_stop()

        async with asyncio.TaskGroup() as tg:
            tg.create_task(bot.run())
            tg.create_task(stopper())

        # Lifecycle order assertions.
        assert fake_app.calls == ["initialize", "start", "stop", "shutdown"]
        assert fake_app.updater.calls == ["start_polling", "stop"]

    async def test_request_stop_before_run_is_noop(self, session_factory) -> None:
        """request_stop() must not raise when run() never started.
        Defensive — a signal handler could fire before the bot task
        is scheduled."""
        bot = _make_bot(session_factory)
        # Should be a clean no-op.
        bot.request_stop()
        bot.request_stop()

    async def test_send_works_after_start_via_run(
        self, session_factory, monkeypatch,
    ) -> None:
        """Once run() has started the app, send_text and
        send_approval_message route through to the underlying bot.
        Verify by inspecting the fake bot's sent log."""
        fake_app = _patch_application(monkeypatch)
        bot = _make_bot(session_factory)
        sent_events = asyncio.Event()

        async def driver():
            # Wait until start() has progressed past application init.
            for _ in range(50):
                if "start" in fake_app.calls:
                    break
                await asyncio.sleep(0.005)
            assert "start" in fake_app.calls
            # Now sends should work.
            await bot.send_text("hello operator")
            await bot.send_approval_message("proposal body", None)
            sent_events.set()
            bot.request_stop()

        async with asyncio.TaskGroup() as tg:
            tg.create_task(bot.run())
            tg.create_task(driver())

        assert sent_events.is_set()
        # The fake bot recorded both messages with the right chat id.
        chat_ids = {chat for chat, _ in fake_app.bot.sent}
        assert chat_ids == {42}
        bodies = [text for _, text in fake_app.bot.sent]
        assert "hello operator" in bodies
        assert "proposal body" in bodies


# ────────────────────────────────────────────────────────────────────────────
# Helpers
# ────────────────────────────────────────────────────────────────────────────


async def _async_noop(value):
    return value

"""Telegram bot — operator interface for the running system.

Per docs/05-api-integrations.md → "Telegram Bot". Single-process model:
this runs as an asyncio task inside the main bot runtime, sharing the DB
session factory and the live `OrderManager` / `AlertRouter` instances.

Chat-ID lock: every incoming update is gated through `_authorize()`,
which silently drops any message from a chat ID other than the
configured operator chat. This is the only authorisation check the bot
performs — the operator's Telegram account is the sole trust anchor.

Commands implemented (full list in docs/05-api-integrations.md):
  /status, /positions, /pnl, /trades, /halt, /resume, /close,
  /close_all, /budget, /redemptions

The /close family integrates with the per-venue `OrderManager.force_close`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.monitoring import views
from thabrew.monitoring.alerts import AlertLevel, AlertRouter
from thabrew.monitoring.approval import ApprovalManager
from thabrew.storage.models import BotState, BotStatus, Position
from thabrew.storage.schemas import OrderPlacementError

if TYPE_CHECKING:
    from telegram import Update
    from telegram.ext import Application, ContextTypes

    from thabrew.execution.order_manager import OrderManager

_log = logging.getLogger(__name__)


SessionFactory = async_sessionmaker[AsyncSession] | Callable[[], Any]


@dataclass
class TelegramBotConfig:
    bot_token: str
    chat_id: int  # operator's chat id; bot ignores all others

    @classmethod
    def from_settings(cls, settings) -> TelegramBotConfig:
        token = settings.telegram_bot_token
        if token is None:
            raise ValueError("TELEGRAM_BOT_TOKEN not configured in settings")
        chat_raw = settings.telegram_chat_id
        if chat_raw is None:
            raise ValueError("TELEGRAM_CHAT_ID not configured in settings")
        return cls(bot_token=token.get_secret_value(), chat_id=int(chat_raw))


class TelegramBot:
    """Async Telegram bot wired into the rest of Thabrew.

    Two equivalent lifecycle entry points:

      - Manual: ``await bot.start()`` then ``await bot.stop()``.
      - Composable: ``await bot.run()`` — starts polling, waits on the
        internal stop event, then stops. Pair with ``request_stop()``
        from a signal handler or sibling task. This is what the
        ``asyncio.TaskGroup`` in ``main.py`` uses.

    ApprovalManager and AlertRouter can be supplied externally. The
    Phase-7 runtime composer constructs an `ApprovalManager` first
    (so the `ApprovalOrchestrator` can hold the same instance), then
    hands it to the bot via the constructor. When omitted, the bot
    constructs its own at start() — preserving the original Phase-4
    self-contained pattern for tests + simpler deployments.

    The lazy ``send_approval_message`` and ``send_text`` instance
    methods are what externally-constructed ApprovalManagers /
    AlertRouters should bind as their senders. They raise a clear
    ``RuntimeError`` if invoked before ``start()`` has brought the
    Application online.
    """

    def __init__(
        self,
        *,
        config: TelegramBotConfig,
        session_factory: SessionFactory,
        order_managers: dict[str, OrderManager] | None = None,
        approval_manager: ApprovalManager | None = None,
        alert_router: AlertRouter | None = None,
    ) -> None:
        self._config = config
        self._session_factory = session_factory
        self._order_managers = order_managers or {}
        self._application: Application | None = None
        # Both internal-or-external. When None at __init__, start()
        # builds its own; when supplied, the supplied instance is used
        # and the bot acts as the IO half (sender) for it.
        self._alerts: AlertRouter | None = alert_router
        self._approvals: ApprovalManager | None = approval_manager
        # run()/request_stop() coordination.
        self._stop_event: asyncio.Event | None = None

    def register_order_managers(
        self, order_managers: dict[str, OrderManager],
    ) -> None:
        """Attach the per-venue OrderManagers after construction.

        The composer builds the bot *before* the OrderManagers exist, so
        without this they default to an empty dict and the /close + /close_all
        commands fail with "no order manager registered for venue ...". This
        wires them in once the runtime has built them."""
        self._order_managers = dict(order_managers)

    # ── Lazy senders (callable before start; raise if invoked early) ───────

    async def send_text(self, text: str) -> None:
        """Bound sender for AlertRouter. Raises if bot not started."""
        if self._application is None:
            raise RuntimeError("telegram bot not started — cannot send")
        await self._application.bot.send_message(
            chat_id=self._config.chat_id, text=text,
        )

    async def send_approval_message(
        self, text: str, kb: dict[str, Any] | None,
    ) -> int:
        """Bound sender for ApprovalManager. Returns the sent message id.
        Raises if bot not started."""
        if self._application is None:
            raise RuntimeError("telegram bot not started — cannot send")
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        markup = None
        if kb is not None:
            rows = []
            for r in kb["inline_keyboard"]:
                rows.append([
                    InlineKeyboardButton(b["text"], callback_data=b["callback_data"])
                    for b in r
                ])
            markup = InlineKeyboardMarkup(rows)
        msg = await self._application.bot.send_message(
            chat_id=self._config.chat_id, text=text, reply_markup=markup,
        )
        return msg.message_id

    # ── Lifecycle ──────────────────────────────────────────────────────────

    async def start(self) -> None:
        from telegram.ext import Application, CallbackQueryHandler, CommandHandler

        app = (
            Application.builder()
            .token(self._config.bot_token)
            .build()
        )
        self._application = app
        # Construct internal AlertRouter + ApprovalManager only when
        # the caller didn't supply external ones. The bound senders
        # below will see `self._application` as non-None now.
        if self._alerts is None:
            # Phase 7.6d: hand the session factory to the internal
            # AlertRouter so every notify() call appends a row to
            # `system_events` for the dashboard's bot-status panel.
            self._alerts = AlertRouter(
                send=self.send_text,
                session_factory=self._session_factory,
            )
        if self._approvals is None:
            self._approvals = ApprovalManager(sender=self.send_approval_message)

        # Register handlers.
        for command, handler in self._command_handlers().items():
            app.add_handler(CommandHandler(command, handler))
        app.add_handler(CallbackQueryHandler(self._on_callback))

        await app.initialize()
        await app.start()
        await app.updater.start_polling(drop_pending_updates=True)
        _log.info("telegram_bot_started chat_id=%s", self._config.chat_id)

    async def stop(self) -> None:
        if self._application is None:
            return
        try:
            await self._application.updater.stop()
            await self._application.stop()
            await self._application.shutdown()
        finally:
            self._application = None
        _log.info("telegram_bot_stopped")

    async def run(self) -> None:
        """Start, serve until stop is requested, then stop. The
        TaskGroup-friendly entry point used by main.py."""
        # Lazily construct the stop event on the running loop so the
        # caller doesn't need an event loop at __init__ time.
        if self._stop_event is None:
            self._stop_event = asyncio.Event()
        self._stop_event.clear()
        await self.start()
        try:
            await self._stop_event.wait()
        finally:
            await self.stop()

    def request_stop(self) -> None:
        """Signal `run()` to drain. Idempotent."""
        if self._stop_event is None:
            # Bot may have been constructed but never run; nothing to do.
            return
        self._stop_event.set()

    @property
    def alerts(self) -> AlertRouter:
        if self._alerts is None:
            raise RuntimeError("bot not started — call start() first")
        return self._alerts

    @property
    def approvals(self) -> ApprovalManager:
        if self._approvals is None:
            raise RuntimeError("bot not started — call start() first")
        return self._approvals

    # ── Authorisation gate ────────────────────────────────────────────────

    def _authorize(self, update: Update) -> bool:
        """Chat-ID lock. Returns True if the message is from the operator."""
        chat = update.effective_chat
        if chat is None or chat.id != self._config.chat_id:
            _log.warning(
                "telegram_auth_rejected chat_id=%s expected=%s",
                getattr(chat, "id", None), self._config.chat_id,
            )
            return False
        return True

    # ── Command handlers ──────────────────────────────────────────────────

    def _command_handlers(self) -> dict[str, Callable[..., Any]]:
        return {
            "status": self._cmd_status,
            "positions": self._cmd_positions,
            "pnl": self._cmd_pnl,
            "trades": self._cmd_trades,
            "halt": self._cmd_halt,
            "resume": self._cmd_resume,
            "close": self._cmd_close,
            "close_all": self._cmd_close_all,
            "budget": self._cmd_budget,
            "redemptions": self._cmd_redemptions,
        }

    async def _reply(self, update: Update, text: str) -> None:
        if update.message is not None:
            await update.message.reply_text(text)

    async def _cmd_status(self, update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorize(update):
            return
        await self._reply(update, await views.render_status(self._session_factory))

    async def _cmd_positions(self, update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorize(update):
            return
        await self._reply(update, await views.render_positions(self._session_factory))

    async def _cmd_pnl(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorize(update):
            return
        args = ctx.args or []
        window = (args[0] if args else "day").lower()
        await self._reply(update, await views.render_pnl(self._session_factory, window))

    async def _cmd_trades(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorize(update):
            return
        args = ctx.args or []
        try:
            n = int(args[0]) if args else 10
        except ValueError:
            await self._reply(update, "usage: /trades [n]")
            return
        await self._reply(update, await views.render_trades(self._session_factory, n))

    async def _cmd_halt(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorize(update):
            return
        reason = " ".join(ctx.args or []) or "manual"
        await _set_bot_status(
            self._session_factory, BotStatus.HALTED_MANUAL, reason=reason,
        )
        await self._reply(
            update,
            f"bot halted (manual): {reason}\n"
            "no new entries will be taken. existing positions keep their stops.\n"
            "use /resume to clear, or /close_all to flatten everything.",
        )

    async def _cmd_resume(self, update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorize(update):
            return
        async with self._session_factory() as session:
            state = await session.get(BotState, 1)
            if state is None:
                state = BotState(
                    id=1, status=BotStatus.RUNNING.value, halt_reason=None,
                    halted_at=None, paper_mode=True,
                    updated_at=datetime.now(UTC),
                )
                session.add(state)
                await session.commit()
                await self._reply(update, "bot was uninitialised; now: running.")
                return
            if state.status != BotStatus.HALTED_MANUAL.value:
                await self._reply(
                    update,
                    f"bot is in {state.status!r}. /resume only clears halted_manual.\n"
                    "drawdown / daily-loss halts have their own resume paths "
                    "(see docs/03-risk-rules.md).",
                )
                return
            state.status = BotStatus.RUNNING.value
            state.halt_reason = None
            state.halted_at = None
            state.updated_at = datetime.now(UTC)
            await session.commit()
        await self._reply(update, "bot resumed: status=running.")

    async def _cmd_close(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorize(update):
            return
        args = ctx.args or []
        if not args:
            await self._reply(update, "usage: /close <symbol>")
            return
        symbol = args[0].upper()
        # Find which venue holds this symbol.
        async with self._session_factory() as session:
            pos = (await session.execute(
                select(Position).where(Position.symbol == symbol)
            )).scalar_one_or_none()
        if pos is None:
            await self._reply(update, f"no open position on {symbol}.")
            return
        mgr = self._order_managers.get(pos.venue)
        if mgr is None:
            await self._reply(update, f"no order manager registered for venue {pos.venue!r}.")
            return
        try:
            trade = await mgr.force_close(symbol, reason="manual_telegram")
        except OrderPlacementError as exc:
            await self._reply(update, f"close failed: {exc.kind} — {exc}")
            return
        except LookupError:
            await self._reply(update, f"no open position on {symbol} (race).")
            return
        sign = "+" if trade.realized_pnl >= 0 else ""
        await self._reply(
            update,
            f"closed {pos.venue}:{symbol} {trade.side}\n"
            f"  entry ${trade.entry_price:,.4f} → exit ${trade.exit_price:,.4f}\n"
            f"  pnl   {sign}${trade.realized_pnl:,.2f}",
        )

    async def _cmd_close_all(self, update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorize(update):
            return
        async with self._session_factory() as session:
            positions = (await session.execute(select(Position))).scalars().all()
        if not positions:
            await self._reply(update, "no open positions to close.")
            return
        results: list[str] = [f"closing {len(positions)} position(s)..."]
        for pos in positions:
            mgr = self._order_managers.get(pos.venue)
            if mgr is None:
                results.append(f"  {pos.venue}:{pos.symbol} — no manager registered, skipping")
                continue
            try:
                trade = await mgr.force_close(pos.symbol, reason="manual_telegram_close_all")
                sign = "+" if trade.realized_pnl >= 0 else ""
                results.append(f"  {pos.venue}:{pos.symbol} closed {sign}${trade.realized_pnl:,.2f}")
            except (OrderPlacementError, LookupError) as exc:
                results.append(f"  {pos.venue}:{pos.symbol} FAILED: {exc}")
        await self._reply(update, "\n".join(results))

    async def _cmd_budget(self, update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorize(update):
            return
        await self._reply(update, await views.render_budget(self._session_factory))

    async def _cmd_redemptions(self, update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorize(update):
            return
        await self._reply(update, await views.render_redemptions(self._session_factory))

    # ── Callback handler (for inline keyboards) ──────────────────────────

    async def _on_callback(self, update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorize(update):
            return
        cb = update.callback_query
        if cb is None or cb.data is None:
            return
        await cb.answer()  # ack the click so Telegram clears the spinner
        action, _, signal_id = cb.data.partition(":")
        if not signal_id:
            return
        from thabrew.monitoring.approval import ApprovalDecision

        mapping = {
            "approve": ApprovalDecision.APPROVED,
            "reject": ApprovalDecision.REJECTED,
            "snooze": ApprovalDecision.SNOOZED,
        }
        decision = mapping.get(action)
        if decision is None:
            return
        if self._approvals is None:
            return
        applied = await self._approvals.decide(signal_id, decision)
        if applied:
            verb = {
                ApprovalDecision.APPROVED: "approved",
                ApprovalDecision.REJECTED: "rejected",
                ApprovalDecision.SNOOZED: "snoozed",
            }[decision]
            if cb.message is not None:
                await cb.message.reply_text(f"signal {signal_id[:8]} {verb}.")
            return
        # Polite-reject for stale / unknown proposals. `applied=False`
        # means the proposal had already timed out, been decided, or
        # was never registered. The operator gets a clear explanation
        # rather than silence (step-6 stale-approval requirement).
        if cb.message is not None:
            await cb.message.reply_text(
                f"signal {signal_id[:8]} is no longer pending "
                f"(expired or already decided). a fresh scan will "
                f"re-evaluate the setup."
            )


# ────────────────────────────────────────────────────────────────────────────
# Helpers shared with tests
# ────────────────────────────────────────────────────────────────────────────


async def _set_bot_status(
    session_factory: SessionFactory,
    status: BotStatus,
    *,
    reason: str | None = None,
) -> None:
    """Single-row update of bot_state. Caller already authorised."""
    async with session_factory() as session:
        state = await session.get(BotState, 1)
        now = datetime.now(UTC)
        if state is None:
            state = BotState(
                id=1, status=status.value, halt_reason=reason,
                halted_at=now if status != BotStatus.RUNNING else None,
                paper_mode=True, updated_at=now,
            )
            session.add(state)
        else:
            state.status = status.value
            state.halt_reason = reason
            state.halted_at = now if status != BotStatus.RUNNING else None
            state.updated_at = now
        await session.commit()


__all__ = ["TelegramBot", "TelegramBotConfig"]


# Avoid unused-import lint for the AlertLevel re-export.
_ = AlertLevel

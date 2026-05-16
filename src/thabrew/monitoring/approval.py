"""Event-signal approval flow — in-memory state machine.

For event-driven signals (Strategy 2, Phase 7), the bot proposes a trade
to the operator via Telegram with an inline keyboard. The operator taps
Approve / Reject / Snooze 30m; the bot acts on the decision.

Phase 4 wires the *mechanism*. The event scanner that creates these
proposals is Phase 7, so for now this module is exercised only by tests
and by the Telegram bot's `/test_approval` debug command (if added).

State storage: in-memory dict keyed by `signal_id`. A bot restart loses
pending proposals — acceptable per docs/05-api-integrations.md (15-min
timeouts mean stale state would be re-evaluated anyway).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

_log = logging.getLogger(__name__)


class ApprovalDecision(StrEnum):
    APPROVED = "approved"
    REJECTED = "rejected"
    SNOOZED = "snoozed"
    TIMEOUT = "timeout"


# Caller-supplied callback. Invoked with the decision; can be async.
DecisionCallback = Callable[["PendingApproval", ApprovalDecision], Awaitable[None]]
# Message-sender, typically bound to `bot.send_message` with chat_id pre-filled.
MessageSender = Callable[[str, dict[str, Any] | None], Awaitable[int]]
# Returns the sent message's id.


@dataclass
class PendingApproval:
    signal_id: str
    proposal: dict[str, Any]
    sent_at: datetime
    expires_at: datetime
    message_id: int | None = None
    decision: ApprovalDecision | None = None
    decided_at: datetime | None = None
    snooze_count: int = 0
    on_decision: DecisionCallback | None = field(default=None, repr=False)


def make_inline_keyboard(signal_id: str) -> dict[str, Any]:
    """Inline-keyboard payload for python-telegram-bot's send_message.

    Callback data carries `<action>:<signal_id>`. Caller's
    CallbackQueryHandler parses this.
    """
    return {
        "inline_keyboard": [[
            {"text": "Approve", "callback_data": f"approve:{signal_id}"},
            {"text": "Reject", "callback_data": f"reject:{signal_id}"},
            {"text": "Snooze 30m", "callback_data": f"snooze:{signal_id}"},
        ]]
    }


class ApprovalManager:
    """In-memory pending-approval state with timeout-driven expiry.

    Public surface:
      - `submit(proposal, message, on_decision)`: send to Telegram with
        inline keyboard, start a timeout task.
      - `decide(signal_id, decision)`: called by the Telegram bot's
        callback handler when the operator taps a button. Cancels the
        timeout, fires `on_decision`.
      - `pending()`: snapshot of currently-pending proposals.
      - `cancel(signal_id)`: forget about it (used when shutting down).
    """

    def __init__(
        self,
        *,
        sender: MessageSender,
        timeout_s: float = 15 * 60.0,
        snooze_s: float = 30 * 60.0,
        time_provider: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._sender = sender
        self._timeout = timedelta(seconds=timeout_s)
        self._snooze = timedelta(seconds=snooze_s)
        self._now = time_provider
        self._pending: dict[str, PendingApproval] = {}
        self._timeout_tasks: dict[str, asyncio.Task[None]] = {}
        self._lock = asyncio.Lock()

    async def submit(
        self,
        *,
        signal_id: str,
        proposal: dict[str, Any],
        message: str,
        on_decision: DecisionCallback,
    ) -> PendingApproval:
        """Send the approval prompt and register the pending state.

        Raises `ValueError` if a proposal with the same `signal_id` is
        already pending — duplicates are caller-bug, not a state we want
        to silently overwrite.
        """
        async with self._lock:
            if signal_id in self._pending:
                raise ValueError(f"approval already pending for {signal_id!r}")

            now = self._now()
            keyboard = make_inline_keyboard(signal_id)
            try:
                message_id = await self._sender(message, keyboard)
            except Exception as exc:
                _log.error("approval_send_failed signal=%s: %s", signal_id, exc)
                raise

            pa = PendingApproval(
                signal_id=signal_id,
                proposal=proposal,
                sent_at=now,
                expires_at=now + self._timeout,
                message_id=message_id,
                on_decision=on_decision,
            )
            self._pending[signal_id] = pa

        # Timer is set OUTSIDE the lock so the task isn't created with the
        # lock held (would self-deadlock if the timeout fires immediately
        # in some edge case).
        self._timeout_tasks[signal_id] = asyncio.create_task(
            self._timeout_after(signal_id, self._timeout)
        )
        return pa

    async def decide(self, signal_id: str, decision: ApprovalDecision) -> bool:
        """Apply the operator's decision. Returns True if the call
        actually transitioned a pending proposal; False if it was already
        decided / unknown."""
        async with self._lock:
            pa = self._pending.get(signal_id)
            if pa is None or pa.decision is not None:
                return False

            # Snooze does not finalise; it just postpones.
            if decision == ApprovalDecision.SNOOZED:
                pa.snooze_count += 1
                pa.expires_at = self._now() + self._snooze
                # Replace timeout task with a fresh one.
                self._cancel_timeout_task(signal_id)
                # Schedule new timeout outside the lock at end.
            else:
                pa.decision = decision
                pa.decided_at = self._now()
                self._cancel_timeout_task(signal_id)

        # Fire callback and clean up outside the lock.
        if decision != ApprovalDecision.SNOOZED:
            assert pa is not None
            cb = pa.on_decision
            if cb is not None:
                try:
                    await cb(pa, decision)
                except Exception as exc:
                    _log.error(
                        "approval_callback_failed signal=%s decision=%s: %s",
                        signal_id, decision.value, exc, exc_info=True,
                    )
            async with self._lock:
                self._pending.pop(signal_id, None)
        else:
            # Snooze: re-arm the timeout task.
            self._timeout_tasks[signal_id] = asyncio.create_task(
                self._timeout_after(signal_id, self._snooze)
            )
        return True

    async def cancel(self, signal_id: str) -> None:
        """Drop a pending proposal without firing the decision callback.
        Used at shutdown."""
        async with self._lock:
            self._pending.pop(signal_id, None)
            self._cancel_timeout_task(signal_id)

    async def pending(self) -> list[PendingApproval]:
        async with self._lock:
            return list(self._pending.values())

    # ── Internal ───────────────────────────────────────────────────────────

    def _cancel_timeout_task(self, signal_id: str) -> None:
        task = self._timeout_tasks.pop(signal_id, None)
        if task is not None and not task.done():
            task.cancel()

    async def _timeout_after(self, signal_id: str, delay: timedelta) -> None:
        try:
            await asyncio.sleep(delay.total_seconds())
        except asyncio.CancelledError:
            return
        # Fire timeout decision if still pending.
        await self.decide(signal_id, ApprovalDecision.TIMEOUT)


__all__ = [
    "ApprovalDecision",
    "ApprovalManager",
    "PendingApproval",
    "make_inline_keyboard",
]

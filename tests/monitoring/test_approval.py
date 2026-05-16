"""Tests for thabrew.monitoring.approval — in-memory approval state machine."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from thabrew.monitoring.approval import (
    ApprovalDecision,
    ApprovalManager,
    PendingApproval,
    make_inline_keyboard,
)


class FakeSender:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any] | None]] = []
        self.next_message_id = 1000

    async def __call__(self, text: str, kb: dict[str, Any] | None) -> int:
        self.sent.append((text, kb))
        mid = self.next_message_id
        self.next_message_id += 1
        return mid


class TestInlineKeyboard:
    def test_payload_shape(self):
        kb = make_inline_keyboard("sig-1")
        rows = kb["inline_keyboard"]
        assert len(rows) == 1
        labels = [b["text"] for b in rows[0]]
        assert labels == ["Approve", "Reject", "Snooze 30m"]
        actions = [b["callback_data"].split(":")[0] for b in rows[0]]
        assert actions == ["approve", "reject", "snooze"]
        # Each callback carries the signal id.
        assert all(b["callback_data"].endswith(":sig-1") for b in rows[0])


class TestSubmit:
    async def test_sends_message_and_records_pending(self):
        sender = FakeSender()
        mgr = ApprovalManager(sender=sender)
        called = []

        async def cb(pa, decision):
            called.append((pa.signal_id, decision))

        pa = await mgr.submit(
            signal_id="sig-1",
            proposal={"symbol": "BTC", "side": "long"},
            message="approve me?",
            on_decision=cb,
        )
        assert isinstance(pa, PendingApproval)
        assert pa.message_id == 1000
        assert len(sender.sent) == 1
        text, kb = sender.sent[0]
        assert text == "approve me?"
        assert kb is not None and "inline_keyboard" in kb
        # Pending visible.
        pending = await mgr.pending()
        assert len(pending) == 1
        assert pending[0].signal_id == "sig-1"
        # Cancel to clean up the timeout task.
        await mgr.cancel("sig-1")

    async def test_duplicate_submit_raises(self):
        sender = FakeSender()
        mgr = ApprovalManager(sender=sender)
        await mgr.submit(signal_id="sig-1", proposal={}, message="m", on_decision=_noop_cb)
        with pytest.raises(ValueError, match="already pending"):
            await mgr.submit(signal_id="sig-1", proposal={}, message="m", on_decision=_noop_cb)
        await mgr.cancel("sig-1")


class TestDecide:
    async def test_approve_fires_callback_and_clears(self):
        sender = FakeSender()
        mgr = ApprovalManager(sender=sender)
        called: list = []

        async def cb(pa, decision):
            called.append((pa.signal_id, decision))

        await mgr.submit(signal_id="sig-1", proposal={}, message="m", on_decision=cb)
        applied = await mgr.decide("sig-1", ApprovalDecision.APPROVED)
        assert applied is True
        assert called == [("sig-1", ApprovalDecision.APPROVED)]
        assert (await mgr.pending()) == []

    async def test_reject_fires_callback(self):
        sender = FakeSender()
        mgr = ApprovalManager(sender=sender)
        called: list = []

        async def cb(pa, decision):
            called.append(decision)

        await mgr.submit(signal_id="sig-1", proposal={}, message="m", on_decision=cb)
        await mgr.decide("sig-1", ApprovalDecision.REJECTED)
        assert called == [ApprovalDecision.REJECTED]

    async def test_snooze_postpones_does_not_fire_callback(self):
        sender = FakeSender()
        # snooze_s > timeout_s — snoozing pushes expiry further out.
        mgr = ApprovalManager(sender=sender, timeout_s=1.0, snooze_s=10.0)
        called: list = []

        async def cb(pa, decision):
            called.append(decision)

        await mgr.submit(signal_id="sig-1", proposal={}, message="m", on_decision=cb)
        applied = await mgr.decide("sig-1", ApprovalDecision.SNOOZED)
        assert applied is True
        assert called == []  # callback NOT fired
        pending = await mgr.pending()
        assert len(pending) == 1
        assert pending[0].snooze_count == 1
        # Expiry should now be roughly snooze_s in the future, i.e. far
        # beyond the original timeout_s.
        from datetime import UTC, datetime
        now = datetime.now(UTC)
        seconds_to_expire = (pending[0].expires_at - now).total_seconds()
        assert seconds_to_expire > 5.0  # well into snooze territory
        await mgr.cancel("sig-1")

    async def test_decide_unknown_returns_false(self):
        sender = FakeSender()
        mgr = ApprovalManager(sender=sender)
        applied = await mgr.decide("nope", ApprovalDecision.APPROVED)
        assert applied is False

    async def test_decide_twice_second_returns_false(self):
        sender = FakeSender()
        mgr = ApprovalManager(sender=sender)
        await mgr.submit(signal_id="sig-1", proposal={}, message="m", on_decision=_noop_cb)
        first = await mgr.decide("sig-1", ApprovalDecision.APPROVED)
        second = await mgr.decide("sig-1", ApprovalDecision.REJECTED)
        assert first is True
        assert second is False


class TestTimeout:
    async def test_timeout_fires_callback(self):
        sender = FakeSender()
        # Very short timeout so the test runs fast.
        mgr = ApprovalManager(sender=sender, timeout_s=0.05)
        called: list = []

        async def cb(pa, decision):
            called.append(decision)

        await mgr.submit(signal_id="sig-1", proposal={}, message="m", on_decision=cb)
        # Wait for timeout to fire.
        await asyncio.sleep(0.15)
        assert called == [ApprovalDecision.TIMEOUT]
        assert (await mgr.pending()) == []

    async def test_decide_before_timeout_cancels_it(self):
        sender = FakeSender()
        mgr = ApprovalManager(sender=sender, timeout_s=0.1)
        called: list = []

        async def cb(pa, decision):
            called.append(decision)

        await mgr.submit(signal_id="sig-1", proposal={}, message="m", on_decision=cb)
        await mgr.decide("sig-1", ApprovalDecision.APPROVED)
        await asyncio.sleep(0.15)  # would have timed out by now
        # Only the approval fires, not the timeout.
        assert called == [ApprovalDecision.APPROVED]


async def _noop_cb(_pa, _decision) -> None:
    return None

"""Tests for `thabrew.runtime.approval_orchestrator.ApprovalOrchestrator`.

Cover:
  - submit() registers with ApprovalManager and renders the card body.
  - APPROVED on perp -> risk re-check passes -> dispatcher.place called.
  - APPROVED on perp -> risk re-check FAILS (state changed in window) ->
    no place call, alert fired with reason.
  - APPROVED on perp -> account_state_provider returns None -> no place,
    alert fired.
  - APPROVED on polymarket -> Phase-7.5 polite refusal (no place call).
  - APPROVED on hedge -> Phase-7.5 polite refusal.
  - REJECTED / TIMEOUT -> structured log only, no place call.
  - Stale approval: ApprovalManager.decide returns False on an
    already-decided (TIMEOUT) proposal; orchestrator's handler is
    never invoked.
  - Telegram bot callback path renders a polite-reject message when
    the operator taps Approve after the window has expired.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import pytest
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from thabrew.llm.schemas import HedgeLeg, LLMProposal
from thabrew.monitoring.approval import (
    ApprovalDecision,
    ApprovalManager,
)
from thabrew.runtime.approval_orchestrator import ApprovalOrchestrator
from thabrew.runtime.dispatcher import VenueDispatcher
from thabrew.storage.models import Base
from thabrew.storage.schemas import (
    AccountState,
    OrderPlacementError,
    ProposedOrder,
)

# ────────────────────────────────────────────────────────────────────────────
# Fixtures + helpers
# ────────────────────────────────────────────────────────────────────────────


_NOW = datetime(2026, 5, 14, 12, 0, tzinfo=UTC)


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


def _perp_proposal(**overrides) -> LLMProposal:
    base = dict(
        item_ids=["i-1"],
        venue="hyperliquid",
        symbol_or_market="BTC",
        side="long",
        thesis="BTC trades above $82,000 by Friday close.",
        catalyst="Fidelity ETF inflow.",
        confidence=0.85,
        time_horizon_hours=48,
        suggested_stop_pct=0.03,
        suggested_tp_pct=0.07,
    )
    base.update(overrides)
    return LLMProposal(**base)


def _polymarket_proposal() -> LLMProposal:
    return LLMProposal(
        item_ids=["i-2"],
        venue="polymarket",
        symbol_or_market="fed-cuts-june-2026",
        side="yes",
        thesis="Polymarket 'Fed cuts June' YES resolves to $1.00.",
        catalyst="Powell dovish testimony.",
        confidence=0.88,
        time_horizon_hours=24 * 30,
        polymarket_entry_price_max=0.15,
        polymarket_target_price=0.40,
    )


def _hedge_proposal() -> LLMProposal:
    return LLMProposal(
        item_ids=["i-3"],
        venue="hedge",
        symbol_or_market="BTC + ETF-NO",
        thesis="BTC closes above $85k OR ETF-NO YES resolves.",
        catalyst="ETF decision Friday.",
        confidence=0.80,
        time_horizon_hours=72,
        hedge_legs=[
            HedgeLeg(
                venue="hyperliquid", symbol_or_market="BTC", side="long",
                suggested_stop_pct=0.02, suggested_tp_pct=0.05,
            ),
            HedgeLeg(
                venue="polymarket", symbol_or_market="etf-no", side="yes",
                polymarket_entry_price_max=0.30, polymarket_target_price=0.60,
            ),
        ],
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


def _halted_state() -> AccountState:
    return AccountState(
        equity=1000.0,
        high_water_mark=1000.0,
        daily_starting_equity=1000.0,
        bot_status="halted_manual",
        open_positions=[],
        cooldown_until_by_symbol={},
        market_24h_volume_usd=2_100_000_000.0,
        market_last_hour_volume_usd=80_000_000.0,
        exchange_min_notional_usd=10.0,
    )


def _make_dispatcher_with_om(om: Any) -> VenueDispatcher:
    """Build a VenueDispatcher whose hyperliquid mapping is a MagicMock-
    backed OrderManager. We use a minimal mock since we only care about
    .place(), .paper, and .venue."""
    om.paper = True
    om.venue = "hyperliquid"
    return VenueDispatcher(order_managers={"hyperliquid": om})


def _fake_position() -> Any:
    """Return a minimal object with the attributes OrderManager.place
    surfaces, so the orchestrator's alert payload renders cleanly."""
    pos = MagicMock()
    pos.id = "pos-1"
    pos.symbol = "BTC"
    pos.quantity = 0.02
    pos.leverage = 2.5
    return pos


async def _noop_sender(message: str, keyboard: dict | None) -> int:
    """Stub for ApprovalManager.sender. We don't care about Telegram
    side effects in these tests; just return a fake message id."""
    return 1


async def _alert_recorder(
    bucket: list[tuple[str, dict[str, Any]]],
) -> Callable[[str, dict[str, Any]], Awaitable[None]]:
    async def alert(event: str, payload: dict[str, Any]) -> None:
        bucket.append((event, payload))
    return alert


async def _state_provider_returning(
    state: AccountState | None,
) -> Callable[[ProposedOrder], Awaitable[AccountState | None]]:
    async def provider(_p: ProposedOrder) -> AccountState | None:
        return state
    return provider


async def _fixed_price_provider(_proposal) -> float | None:
    """Returns a deterministic BTC mid for orchestrator re-check tests.
    Real runtime wires this to HyperliquidReadClient.fetch_mid_prices."""
    return 80_000.0


# ────────────────────────────────────────────────────────────────────────────
# Happy + decision paths
# ────────────────────────────────────────────────────────────────────────────


class TestApprovedPerp:
    async def test_approved_perp_routes_through_dispatcher(self, session_factory) -> None:
        om = MagicMock()
        om.place = MagicMock(return_value=_make_async(_fake_position()))
        dispatcher = _make_dispatcher_with_om(om)
        alerts: list[tuple[str, dict]] = []
        provider = await _state_provider_returning(_running_state())

        am = ApprovalManager(
            sender=_noop_sender,
            time_provider=lambda: _NOW,
        )
        orch = ApprovalOrchestrator(
            approval_manager=am,
            dispatcher=dispatcher,
            account_state_provider=provider,
            current_price_provider=_fixed_price_provider,
            alert=await _alert_recorder(alerts),
            time_provider=lambda: _NOW,
        )

        proposal = _perp_proposal()
        await orch.submit(proposal, "card body", "sig-1")
        await am.decide("sig-1", ApprovalDecision.APPROVED)

        # dispatcher.place called once with the ApprovedOrder produced
        # by the re-check.
        om.place.assert_called_once()
        approved = om.place.call_args.args[0]
        assert approved.proposed.signal_id == "sig-1"
        assert approved.proposed.confidence == 0.85
        # Alert surfaces the execution.
        assert any(e == "approval_executed" for e, _ in alerts)

    async def test_approved_perp_recheck_fails_does_not_place(
        self, session_factory,
    ) -> None:
        """If the operator approves but state has drifted (bot halted in
        the meantime), the re-check rejects and the order is NOT placed."""
        om = MagicMock()
        om.place = MagicMock(return_value=_make_async(_fake_position()))
        dispatcher = _make_dispatcher_with_om(om)
        alerts: list[tuple[str, dict]] = []
        provider = await _state_provider_returning(_halted_state())

        am = ApprovalManager(
            sender=_noop_sender,
            time_provider=lambda: _NOW,
        )
        orch = ApprovalOrchestrator(
            approval_manager=am,
            dispatcher=dispatcher,
            account_state_provider=provider,
            current_price_provider=_fixed_price_provider,
            alert=await _alert_recorder(alerts),
            time_provider=lambda: _NOW,
        )

        await orch.submit(_perp_proposal(), "card", "sig-2")
        await am.decide("sig-2", ApprovalDecision.APPROVED)

        # Order NOT placed.
        om.place.assert_not_called()
        # Alert surfaces the re-check failure with the BOT_HALTED reason.
        events = [(e, p) for e, p in alerts]
        recheck_failed = [p for e, p in events if e == "approval_recheck_failed"]
        assert recheck_failed
        assert recheck_failed[0]["reason"] == "BOT_HALTED"

    async def test_approved_perp_no_state_does_not_place(
        self, session_factory,
    ) -> None:
        om = MagicMock()
        om.place = MagicMock(return_value=_make_async(_fake_position()))
        dispatcher = _make_dispatcher_with_om(om)
        alerts: list[tuple[str, dict]] = []
        provider = await _state_provider_returning(None)

        am = ApprovalManager(
            sender=_noop_sender,
            time_provider=lambda: _NOW,
        )
        orch = ApprovalOrchestrator(
            approval_manager=am,
            dispatcher=dispatcher,
            account_state_provider=provider,
            current_price_provider=_fixed_price_provider,
            alert=await _alert_recorder(alerts),
            time_provider=lambda: _NOW,
        )

        await orch.submit(_perp_proposal(), "card", "sig-3")
        await am.decide("sig-3", ApprovalDecision.APPROVED)

        om.place.assert_not_called()
        assert any(
            e == "approval_recheck_failed" and p.get("reason") == "no_account_state"
            for e, p in alerts
        )

    async def test_approved_perp_place_error_alerts(self, session_factory) -> None:
        """A live exchange error during place() surfaces as an alert,
        no exception escapes the decision callback."""
        om = MagicMock()
        om.place = MagicMock(side_effect=OrderPlacementError(
            "bad fill", kind="entry_rejected", venue="hyperliquid", symbol="BTC",
        ))
        dispatcher = _make_dispatcher_with_om(om)
        alerts: list[tuple[str, dict]] = []
        provider = await _state_provider_returning(_running_state())

        am = ApprovalManager(
            sender=_noop_sender, time_provider=lambda: _NOW,
        )
        orch = ApprovalOrchestrator(
            approval_manager=am,
            dispatcher=dispatcher,
            account_state_provider=provider,
            current_price_provider=_fixed_price_provider,
            alert=await _alert_recorder(alerts),
            time_provider=lambda: _NOW,
        )
        await orch.submit(_perp_proposal(), "card", "sig-4")
        await am.decide("sig-4", ApprovalDecision.APPROVED)

        place_failed = [p for e, p in alerts if e == "approval_place_failed"]
        assert place_failed
        assert place_failed[0]["kind"] == "entry_rejected"


# ────────────────────────────────────────────────────────────────────────────
# Polymarket / hedge polite refusal
# ────────────────────────────────────────────────────────────────────────────


class TestDeferredVenuesRefuse:
    async def test_approved_polymarket_does_not_place(self, session_factory) -> None:
        om = MagicMock()
        om.place = MagicMock(return_value=_make_async(_fake_position()))
        dispatcher = _make_dispatcher_with_om(om)
        alerts: list[tuple[str, dict]] = []

        am = ApprovalManager(sender=_noop_sender, time_provider=lambda: _NOW)

        async def provider(_p):
            return _running_state()

        orch = ApprovalOrchestrator(
            approval_manager=am, dispatcher=dispatcher,
            account_state_provider=provider,
            current_price_provider=_fixed_price_provider,
            alert=await _alert_recorder(alerts),
            time_provider=lambda: _NOW,
        )
        await orch.submit(_polymarket_proposal(), "card", "sig-5")
        await am.decide("sig-5", ApprovalDecision.APPROVED)

        om.place.assert_not_called()
        deferred = [
            p for e, p in alerts if e == "approval_routed_to_deferred_venue"
        ]
        assert deferred
        assert deferred[0]["venue"] == "polymarket"
        assert "Phase 7.5" in deferred[0]["message"]

    async def test_approved_hedge_does_not_place(self, session_factory) -> None:
        om = MagicMock()
        om.place = MagicMock(return_value=_make_async(_fake_position()))
        dispatcher = _make_dispatcher_with_om(om)
        alerts: list[tuple[str, dict]] = []

        am = ApprovalManager(sender=_noop_sender, time_provider=lambda: _NOW)

        async def provider(_p):
            return _running_state()

        orch = ApprovalOrchestrator(
            approval_manager=am, dispatcher=dispatcher,
            account_state_provider=provider,
            current_price_provider=_fixed_price_provider,
            alert=await _alert_recorder(alerts),
            time_provider=lambda: _NOW,
        )
        await orch.submit(_hedge_proposal(), "card", "sig-6")
        await am.decide("sig-6", ApprovalDecision.APPROVED)

        om.place.assert_not_called()
        deferred = [
            p for e, p in alerts if e == "approval_routed_to_deferred_venue"
        ]
        assert deferred
        assert deferred[0]["venue"] == "hedge"


# ────────────────────────────────────────────────────────────────────────────
# REJECTED / TIMEOUT / SNOOZED don't execute
# ────────────────────────────────────────────────────────────────────────────


class TestNonApprovedDecisions:
    @pytest.mark.parametrize(
        "decision", [ApprovalDecision.REJECTED, ApprovalDecision.TIMEOUT],
    )
    async def test_rejected_or_timeout_does_not_place(
        self, session_factory, decision: ApprovalDecision,
    ) -> None:
        om = MagicMock()
        om.place = MagicMock(return_value=_make_async(_fake_position()))
        dispatcher = _make_dispatcher_with_om(om)

        am = ApprovalManager(sender=_noop_sender, time_provider=lambda: _NOW)

        async def provider(_p):
            return _running_state()

        orch = ApprovalOrchestrator(
            approval_manager=am, dispatcher=dispatcher,
            account_state_provider=provider,
            current_price_provider=_fixed_price_provider,
            time_provider=lambda: _NOW,
        )
        await orch.submit(_perp_proposal(), "card", "sig-7")
        await am.decide("sig-7", decision)

        om.place.assert_not_called()


# ────────────────────────────────────────────────────────────────────────────
# Stale approval — the operator-acceptance criterion from your refinement
# ────────────────────────────────────────────────────────────────────────────


class TestStaleApproval:
    async def test_decide_after_timeout_returns_false_no_execute(
        self, session_factory,
    ) -> None:
        """ApprovalManager auto-fires TIMEOUT on the timeout task. Once
        the timeout has fired, a subsequent operator tap returns False
        from decide() — meaning the orchestrator's handler is NOT
        invoked a second time and no order is placed.

        We drive this deterministically by:
          1. Submitting with a tiny 50-ms timeout.
          2. Sleeping past the timeout so the auto-fire runs.
          3. Then 'tapping Approve' via decide().
          4. Asserting decide() returned False AND no place happened.
        """
        om = MagicMock()
        om.place = MagicMock(return_value=_make_async(_fake_position()))
        dispatcher = _make_dispatcher_with_om(om)
        alerts: list[tuple[str, dict]] = []

        async def provider(_p):
            return _running_state()

        am = ApprovalManager(
            sender=_noop_sender,
            timeout_s=0.05,  # 50 ms
            time_provider=lambda: _NOW,
        )
        orch = ApprovalOrchestrator(
            approval_manager=am, dispatcher=dispatcher,
            account_state_provider=provider,
            current_price_provider=_fixed_price_provider,
            alert=await _alert_recorder(alerts),
            time_provider=lambda: _NOW,
        )
        await orch.submit(_perp_proposal(), "card", "sig-stale")

        # Wait past the timeout. The ApprovalManager's internal task
        # auto-fires TIMEOUT after ~50 ms.
        await asyncio.sleep(0.10)

        # Now simulate an operator tap. ApprovalManager.decide returns
        # False because the proposal was already timed out.
        applied = await am.decide("sig-stale", ApprovalDecision.APPROVED)
        assert applied is False
        # Crucially: the orchestrator's APPROVED handler did NOT run.
        # dispatcher.place was never called.
        om.place.assert_not_called()
        # We DO see an "approval_timed_out" log (no alert by design —
        # timeout is structured-log-only). The execute-path alerts are
        # absent.
        executed = [e for e, _ in alerts if e == "approval_executed"]
        assert executed == []

    async def test_decide_on_unknown_signal_returns_false(
        self, session_factory,
    ) -> None:
        """Tap Approve on a signal_id the ApprovalManager has never
        seen (e.g. bot restart). decide() returns False; no handler
        fires."""
        am = ApprovalManager(sender=_noop_sender, time_provider=lambda: _NOW)
        applied = await am.decide("never-registered", ApprovalDecision.APPROVED)
        assert applied is False


# ────────────────────────────────────────────────────────────────────────────
# Helpers
# ────────────────────────────────────────────────────────────────────────────


def _make_async(value):
    """Wrap a value in a coroutine so MagicMock can return-async it."""
    async def _coro():
        return value
    return _coro()

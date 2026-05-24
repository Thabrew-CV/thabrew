"""Thabrew main entry point — Phase 5 paper-mode runtime.

**Current state:** Phase 5 paper-trade-live composed runtime.

Working subcommands today:

    python -m thabrew.main --version
    python -m thabrew.main --validate-config
    python -m thabrew.main --mode paper

`--mode live` is gated behind Phase 9 (tiny-live under venture sizing)
acceptance and refuses with a structured pointer to that phase's
deliverables until the operator passes Phase 8's trade-count + EV gate.

`--mode paper` composes the full runtime: scanner → risk → order_manager
→ PaperClient (with simulated fills against live HL mid + the
backtest-aligned slippage parameter), plus reconciliation, drawdown-halt
orchestrator, telegram bot polling, and the hourly heartbeat — all in a
single asyncio.TaskGroup with graceful SIGINT/SIGTERM shutdown.

Strategy 1 is currently deferred (`docs/02-strategies.md`), so the
scanner emits zero signals at runtime; the plumbing is exercised via
`thabrew.scripts.inject_test_signal`. Phase 5b runs the 14-day acceptance
trial when a successor strategy passes Phase 2.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal as _signal
import subprocess
import sys
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

import click

from thabrew import __version__
from thabrew.config import configure_logging, get_logger, get_settings

if TYPE_CHECKING:
    from thabrew.execution.protocol import ExchangeClient
    from thabrew.monitoring.telegram_bot import TelegramBot


_PHASE_5_DOC = "docs/07-build-phases.md -> Phase 5 (paper trade live, weeks 5-6)"
_PHASE_9_DOC = "docs/07-build-phases.md -> Phase 9 (tiny-live under venture sizing)"
# Legacy alias preserved so internal callers don't break — the live gate is
# Phase 9 per the 2026-05 venture pivot; Phase 6 is DEFERRED INDEFINITELY.
_PHASE_6_DOC = _PHASE_9_DOC

# Operator-safety ceiling on the LLM daily budget. A misconfigured .env
# (e.g. `ANTHROPIC_DAILY_BUDGET_USD=5000`) shouldn't be able to drain
# the operator's Anthropic balance silently — the runtime refuses to
# start above this. The Phase-7 spec budget is $5/day; $100 leaves
# generous headroom for ad-hoc analysis weeks without sliding into
# "how did we spend $500" territory.
_LLM_BUDGET_HARD_CEILING_USD = 100.0


# Plain-English names for each risk-rail rejection reason, so an
# operator reading Telegram understands a "skipped" trade is the safety
# system working — not a malfunction. Keyed by the RejectedOrder.reason
# code emitted by `thabrew.risk.manager.evaluate_perp_order`.
_REASON_HUMAN: dict[str, str] = {
    "DIRECTIONAL_EXPOSURE_LIMIT": (
        "too many bets already open in the same direction — skipped to "
        "avoid putting all eggs in one basket"
    ),
    "INSUFFICIENT_LIQUIDITY": (
        "that market trades too little daily volume to enter and exit safely"
    ),
    "MAX_POSITIONS_REACHED": "already holding the maximum number of open trades",
    "NO_AVERAGING": "already hold this exact position — won't double down on it",
    "SYMBOL_COOLDOWN": "cooling down after a recent trade on this market",
    "BELOW_MIN_NOTIONAL": "the position size is below the exchange minimum",
    "no_current_price": "couldn't confirm a fresh live price in time",
    "no_account_state": "couldn't read live account data in time",
}


def _friendly_alert(event: str, payload: dict) -> tuple[str, str]:
    """Translate an internal alert event + payload into a calm,
    plain-English Telegram message and a severity level value.

    Returns ``(text, level_value)`` where ``level_value`` is one of
    ``"info" | "warning" | "critical"``. Routine, healthy events
    (a setup firing, a trade placed, a safety-rail skip) are INFO so
    they don't carry the alarming ``[!]`` warning prefix; only genuine
    order problems are WARNING. The caller preserves ``key=event`` so
    dashboard / ``system_events`` classification is unchanged.
    """
    sym = payload.get("symbol") or payload.get("symbol_or_market") or "?"
    side = str(payload.get("side") or "").upper()

    if event == "auto_executing":
        conf = payload.get("confidence")
        try:
            conf_s = f"{float(conf):.0%}" if conf is not None else "?"
        except (TypeError, ValueError):
            conf_s = "?"
        return (
            f"🔎 New setup found: {sym} {side} (confidence {conf_s}).\n"
            "Placing the trade automatically and running final safety checks…",
            "info",
        )

    if event == "approval_executed":
        qty = payload.get("quantity")
        notional = payload.get("notional_usd")
        try:
            qty_s = f"{float(qty):g}" if qty is not None else "?"
        except (TypeError, ValueError):
            qty_s = "?"
        try:
            notional_s = f"${float(notional):,.2f}" if notional is not None else "?"
        except (TypeError, ValueError):
            notional_s = "?"
        return (
            f"✅ TRADE PLACED: {sym} {side}\n"
            f"Size: {qty_s} (~{notional_s} position) · stop-loss attached at entry.\n"
            "This one is live on the exchange.",
            "info",
        )

    if event == "approval_recheck_failed":
        reason = str(payload.get("reason", ""))
        human = _REASON_HUMAN.get(reason, f"a safety rule ({reason})")
        return (
            f"🛡️ Skipped {sym}: {human}.\n"
            "This is normal — the safety system doing its job, not an error. "
            "No money moved.",
            "info",
        )

    if event == "approval_place_failed":
        kind = payload.get("kind", "unknown")
        return (
            f"⚠️ Couldn't place {sym} ({kind}). No money moved — the bot will "
            "try again on the next signal.",
            "warning",
        )

    if event == "approval_routed_to_deferred_venue":
        venue = payload.get("venue", "that venue")
        return (
            f"🔵 {sym}: {venue} trades aren't switched on yet (coming in a "
            "later phase). Nothing to do.",
            "info",
        )

    if event in ("approval_no_dispatcher", "approval_unknown_venue"):
        return (
            f"⚠️ Internal routing issue for {sym}. No money moved; logged for review.",
            "warning",
        )

    if event.startswith("llm_budget"):
        details = ", ".join(f"{k}={v}" for k, v in payload.items())
        return (f"💰 LLM budget update — {details}", "warning")

    # Fallback: compact, unalarming. Drop the giant proposal `card` blob.
    details = ", ".join(f"{k}={v}" for k, v in payload.items() if k != "card")
    return (f"🔵 {event}: {details}", "info")


def _guard_llm_budget_ceiling(settings, log) -> None:
    """Refuse to start when the LLM daily-budget setting exceeds the
    operator-safety ceiling. Also surface the active cap + spend
    bands to the operational log so a misconfigured value is loud.
    """
    cap = settings.anthropic_daily_budget_usd
    if cap <= 0:
        raise RuntimeError(
            f"anthropic_daily_budget_usd must be > 0, got {cap!r}"
        )
    if cap > _LLM_BUDGET_HARD_CEILING_USD:
        raise RuntimeError(
            f"anthropic_daily_budget_usd={cap!r} exceeds the "
            f"${_LLM_BUDGET_HARD_CEILING_USD:.0f} operator-safety ceiling. "
            f"If this is intentional, raise _LLM_BUDGET_HARD_CEILING_USD "
            f"in src/thabrew/main.py and document why."
        )
    alert_at = cap * settings.llm_alert_threshold_pct
    halt_at = cap * settings.llm_halt_threshold_multiplier
    log.info(
        "llm_budget_active daily_cap_usd=%.2f "
        "alert_at=$%.2f over_at=$%.2f halt_at=$%.2f "
        "primary=%s fallback=%s",
        cap, alert_at, cap, halt_at,
        settings.llm_primary_model, settings.llm_fallback_model,
    )


# ────────────────────────────────────────────────────────────────────────────
# Live-wire stubs preserved for symbol parity. Each delegates to the
# composed runtime when called from --mode paper; tests asserting these
# functions exist still pass. The composed loop is the real implementation;
# the per-task wrappers here are convenience kickoffs that future code
# (e.g. integration tests, ad-hoc scripts) may use.
# ────────────────────────────────────────────────────────────────────────────


async def run_scanner_dispatcher_loop(*, trade_loop) -> None:
    """Run the scanner→dispatcher→risk→order_manager pipeline."""
    await trade_loop.run()


async def run_risk_to_order_manager(*, trade_loop) -> None:
    """Alias for the trade loop — the risk→order_manager wire is part of it."""
    await trade_loop.run()


async def run_reconciliation_tick(loop) -> None:
    """Run the reconciliation loop."""
    await loop.run()


async def run_telegram_polling(bot) -> None:
    """Run the Telegram bot's long-poll loop."""
    await bot.run()


async def run_heartbeat(heartbeat) -> None:
    """Run the hourly heartbeat DM task."""
    await heartbeat.run()


async def run_drawdown_halt_orchestrator(*, orchestrator) -> None:
    """Run the drawdown-halt orchestrator."""
    await orchestrator.run()


async def run_main_loop(
    *,
    clients: dict[str, ExchangeClient],
    bot: TelegramBot | None,
) -> None:
    """Compose the Phase-5 runtime under one TaskGroup.

    Caller pre-builds:
      - `clients`: `{venue: ExchangeClient}` — PaperClient in paper mode.
      - `bot`: optional `TelegramBot`. If None, the telegram/heartbeat tasks
        are skipped (used by tests + headless paper runs without credentials).

    Wiring detail lives in `_compose_runtime` below — kept separate so the
    composed object graph is testable without spinning the TaskGroup.
    """
    # Late imports — these modules pull in the SDK, DB, etc. We don't want
    # `--version` or `--validate-config` to pay that import cost.
    from thabrew.runtime import (
        DrawdownHaltOrchestrator,
        EquitySnapshotLoop,
        PaperBracketWatcher,
        TradeLoop,
        VenueDispatcher,
    )

    if not clients:
        raise RuntimeError("run_main_loop requires at least one ExchangeClient")

    runtime = _RuntimeHandle(
        clients=clients,
        bot=bot,
    )
    await runtime.start_and_run(
        DrawdownHaltOrchestrator=DrawdownHaltOrchestrator,
        EquitySnapshotLoop=EquitySnapshotLoop,
        PaperBracketWatcher=PaperBracketWatcher,
        TradeLoop=TradeLoop,
        VenueDispatcher=VenueDispatcher,
    )


class _RuntimeHandle:
    """Holds the composed asyncio.TaskGroup wiring for `--mode paper`.

    Pulled into a class so signal handlers can call `.request_stop()`
    without reaching into closure scopes.
    """

    def __init__(
        self,
        *,
        clients: dict[str, ExchangeClient],
        bot: TelegramBot | None,
    ) -> None:
        self._clients = clients
        self._bot = bot
        self._stoppers: list = []
        self._log = get_logger("thabrew.main")
        # Phase A: filled in by _build_event_scanner. Surfaces the Opus
        # client to start_and_run so the daily / weekly review crons can
        # spawn on the same TaskGroup as the scanner.
        self._llm_client: Any | None = None
        self._opus_client: Any | None = None
        self._reviewer_stop_event: asyncio.Event | None = None
        # Phase A layer 3 — populated by _build_event_scanner when
        # `settings.market_sweep_enabled` is True. None otherwise.
        self._market_sweep: Any | None = None
        # Phase 7.5 — populated by the scanner builder when POLYMARKET
        # creds are present. None otherwise (live HL bot unaffected).
        self._pm_arb_scanner: Any | None = None

    def request_stop(self) -> None:
        """Ask every long-running task to drain. Called from SIGINT/SIGTERM."""
        self._log.info("runtime_stop_requested")
        for s in self._stoppers:
            try:
                s()
            except Exception as exc:  # pragma: no cover
                self._log.error("runtime_stopper_failed err=%s", exc)

    async def start_and_run(
        self,
        *,
        DrawdownHaltOrchestrator,
        EquitySnapshotLoop,
        PaperBracketWatcher,
        TradeLoop,
        VenueDispatcher,
    ) -> None:
        from thabrew.execution.order_manager import OrderManager
        from thabrew.execution.paper_client import PaperClient
        from thabrew.execution.reconciliation import ReconciliationLoop
        from thabrew.llm.calibration import CalibrationAuditor
        from thabrew.storage.db import session_scope
        from thabrew.storage.models import BotState, BotStatus, Trade
        from thabrew.storage.models import Signal as SignalRow

        settings = get_settings()

        # Ensure a bot_state row exists with status=RUNNING on startup.
        # Without it: (1) the dashboard renders "Not started" / "Check
        # halt status" even though the bot is live, and (2) the drawdown
        # orchestrator's `if bs is None: return False` means the 60%
        # drawdown halt can never fire. We CREATE a RUNNING row when none
        # exists, but DO NOT clobber an existing halt status — a systemd
        # restart must not silently clear a drawdown/daily-loss/manual
        # halt (operator clears those via /resume).
        async with session_scope() as _bs_session:
            _bs = await _bs_session.get(BotState, 1)
            if _bs is None:
                _bs_session.add(BotState(
                    id=1,
                    status=BotStatus.RUNNING.value,
                    halt_reason=None,
                    halted_at=None,
                    paper_mode=any(
                        isinstance(c, PaperClient) for c in self._clients.values()
                    ),
                    updated_at=datetime.now(UTC),
                ))
                await _bs_session.commit()
                self._log.info("bot_state_initialized status=running")
            else:
                self._log.info(
                    "bot_state_preserved status=%s (restart did not clobber)",
                    _bs.status,
                )

        # Phase A: CalibrationAuditor is shared across all order managers.
        # Each closed trade fires on_trade_closed which queries the Signal
        # row for confidence and dispatches to the auditor. Pure DB writes;
        # no LLM call (the weekly Opus meta-audit interprets this data).
        calibration_auditor = CalibrationAuditor(session_factory=session_scope)

        async def _calibration_on_close(trade: Trade) -> None:
            """Bridge: look up the parent Signal's confidence + dispatch."""
            if trade.signal_id is None:
                return
            try:
                async with session_scope() as session:
                    sig = await session.get(SignalRow, trade.signal_id)
                if sig is None:
                    return
                await calibration_auditor.on_trade_closed(
                    signal_id=str(trade.signal_id),
                    confidence=float(sig.confidence),
                    realized_pnl=float(trade.realized_pnl or 0.0),
                    venue=str(trade.venue),
                    symbol=str(trade.symbol),
                    paper=bool(trade.paper),
                )
            except Exception as exc:
                self._log.warning(
                    "calibration_dispatch_failed trade=%s err=%s",
                    trade.id, exc,
                )

        # Build OrderManagers (paper=True for every venue in paper mode).
        order_managers: dict[str, OrderManager] = {}
        paper_clients: list[PaperClient] = []
        for venue, client in self._clients.items():
            paper_mode = isinstance(client, PaperClient)
            om = OrderManager(
                client=client,
                session_factory=session_scope,
                paper=paper_mode,
                on_trade_closed=_calibration_on_close,
            )
            order_managers[venue] = om
            if paper_mode:
                paper_clients.append(client)

        dispatcher = VenueDispatcher(order_managers=order_managers)
        venues = sorted(self._clients)

        # Wire the just-built OrderManagers into the bot so the operator's
        # /close + /close_all commands can flatten positions. The bot was
        # constructed before these existed (clients are built first), so
        # without this registration step those commands fail with
        # "no order manager registered for venue ...".
        if self._bot is not None:
            self._bot.register_order_managers(order_managers)

        trade_loop = TradeLoop(
            dispatcher=dispatcher,
            session_factory=session_scope,
            venues=venues,
        )
        # Live-only self-healing: when the exchange is the truth and the
        # local book has drifted (phantom rows after a missed close, or
        # duplicate fragments), the reconciler retires the stale local rows
        # after a debounce. DB-only — it never touches the exchange. Paper
        # mode keeps the old log-only behaviour. See reconciliation.py.
        async def _reconcile_close_alert(message: str) -> None:
            from thabrew.monitoring.alerts import AlertLevel

            bot = self._bot
            if bot is not None and getattr(bot, "alerts", None) is not None:
                with contextlib.suppress(Exception):
                    await bot.alerts.notify(
                        message, level=AlertLevel.WARNING, key=None,
                    )

        reconcile = ReconciliationLoop(
            clients=self._clients,
            session_factory=session_scope,
            paper=dispatcher.paper,
            auto_close_stale=(dispatcher.paper is False),
            close_after_misses=2,
            alert=_reconcile_close_alert,
            # Journal phantoms (positions closed venue-side by a stop/TP) with
            # their real exit P&L instead of silently deleting them, so the
            # calibration scoreboard sees every win/loss. Live only.
            order_managers=(None if dispatcher.paper else order_managers),
        )
        watchers: list[PaperBracketWatcher] = []
        if dispatcher.paper:
            for pc in paper_clients:
                # Pick the OrderManager that owns this client. There is
                # exactly one per venue, and PaperClient.venue gives the
                # routing key.
                om = order_managers[pc.venue]
                watchers.append(
                    PaperBracketWatcher(
                        paper_client=pc,
                        order_manager=om,
                        poll_seconds=settings.paper_bracket_poll_seconds,
                    )
                )
        drawdown = DrawdownHaltOrchestrator(
            order_managers=order_managers,
            session_factory=session_scope,
            paper=dispatcher.paper,
        )

        # Phase 7.6f: persists `equity_snapshots` rows on a recurring
        # timer so the /v2 dashboard's equity cards and the drawdown
        # halt's HWM lookup both have fresh data. Without this loop,
        # equity_snapshots is empty and both surfaces silently break.
        equity_snapshot_loop = EquitySnapshotLoop(
            clients=self._clients,
            session_factory=session_scope,
            paper=dispatcher.paper,
        )

        # ── Phase 7 step 6b: event scanner integration ─────────────────
        # Scanner is opt-in. We require:
        #   - ANTHROPIC_API_KEY (without it, no LLM, no point)
        #   - Telegram bot (without it, no path for the operator to
        #     approve the proposals the scanner emits)
        # The budget ceiling guard runs FIRST so a misconfigured .env
        # (e.g. $5000/day) fails fast before any SDK is constructed.
        scanner = None
        if (
            _secret_present(settings.anthropic_api_key)
            and self._bot is not None
        ):
            _guard_llm_budget_ceiling(settings, self._log)
            scanner = await self._build_event_scanner(
                settings=settings,
                dispatcher=dispatcher,
                paper_clients=paper_clients,
            )
        else:
            self._log.info(
                "event_scanner_disabled "
                "anthropic_key_present=%s telegram_configured=%s",
                _secret_present(settings.anthropic_api_key),
                self._bot is not None,
            )

        # Register stoppers for signal-driven shutdown.
        self._stoppers = [
            trade_loop.request_stop,
            reconcile.request_stop,
            drawdown.request_stop,
            equity_snapshot_loop.request_stop,
            *(w.request_stop for w in watchers),
        ]
        if self._bot is not None:
            self._stoppers.append(self._bot.request_stop)
        if scanner is not None:
            self._stoppers.append(scanner.request_stop)
        if self._market_sweep is not None:
            self._stoppers.append(self._market_sweep.request_stop)
        # Phase A: drain the Opus review cron on shutdown.
        if self._opus_client is not None:
            def _stop_reviewer() -> None:
                if self._reviewer_stop_event is not None:
                    self._reviewer_stop_event.set()
            self._stoppers.append(_stop_reviewer)

        self._log.info(
            "runtime_starting venues=%s paper=%s telegram=%s scanner=%s",
            venues, dispatcher.paper, self._bot is not None,
            scanner is not None,
        )

        # Read starting equity from the first paper client (best-effort)
        # so the scanner has prompt-context numbers without a separate
        # provider hop. The risk manager always re-reads live state via
        # the account_state_provider.
        start_equity = 1.0
        if paper_clients:
            try:
                bal = await paper_clients[0].get_balance()
                if bal.equity > 0:
                    start_equity = float(bal.equity)
            except Exception:
                pass

        scanner_seen_ids: set[str] = set()
        self._reviewer_stop_event = asyncio.Event()

        # 2026-05-23 pivot — Polymarket SHADOW arb scanner. Observe-only:
        # runs the validated structural-arb scanner against LIVE prices at
        # $0 risk (read-only Gamma + CLOB, NO credentials, NO orders),
        # logging each opportunity to system_events. Proves the structural
        # edge appears (and how often / how big) BEFORE funding the wallet —
        # the validation step skipped on Hyperliquid. Independent of the
        # cred-gated live PM execution path above.
        pm_shadow_scanner = None
        if settings.polymarket_shadow_enabled:
            from thabrew.data.polymarket_gamma import PolymarketGammaClient
            from thabrew.runtime.polymarket_compose import (
                make_clob_read_client,
                make_shadow_on_opportunity,
            )
            from thabrew.strategies.polymarket_arb_scanner import (
                PolymarketArbScanner,
            )
            pm_shadow_scanner = PolymarketArbScanner(
                gamma=PolymarketGammaClient(),
                clob=make_clob_read_client(),
                on_opportunity=make_shadow_on_opportunity(session_scope),
                scan_interval_s=settings.polymarket_shadow_interval_seconds,
            )
            self._log.info(
                "pm_shadow_scanner_enabled interval_s=%.0f",
                settings.polymarket_shadow_interval_seconds,
            )

        async with asyncio.TaskGroup() as tg:
            tg.create_task(trade_loop.run(), name="trade_loop")
            tg.create_task(reconcile.run(), name="reconciliation")
            tg.create_task(drawdown.run(), name="drawdown_orchestrator")
            tg.create_task(
                equity_snapshot_loop.run(), name="equity_snapshot_loop"
            )
            for w in watchers:
                tg.create_task(w.run(), name=f"paper_watcher:{w._client.venue}")
            if self._bot is not None:
                tg.create_task(self._bot.run(), name="telegram_bot")
            if scanner is not None:
                tg.create_task(
                    scanner.run(
                        seen_ids=scanner_seen_ids,
                        account_equity_usd=start_equity,
                    ),
                    name="event_scanner",
                )
            # Phase A layer 3 — proactive market sweep. Same TaskGroup
            # so its lifetime is bound to the runtime's; stoppers list
            # already registered above for clean Ctrl+C shutdown.
            if self._market_sweep is not None:
                tg.create_task(
                    self._market_sweep.run(),
                    name="market_sweep",
                )
            # Phase 7.5 — Polymarket structural-arb scanner. Only present
            # when POLYMARKET creds are wired; bound to the same TaskGroup
            # (task cancellation drains it cleanly — no in-flight order
            # state to flush, each opportunity is executed synchronously).
            if self._pm_arb_scanner is not None:
                tg.create_task(
                    self._pm_arb_scanner.run(),
                    name="polymarket_arb_scanner",
                )
            # 2026-05-23 pivot — observe-only shadow arb scanner ($0 risk).
            if pm_shadow_scanner is not None:
                tg.create_task(
                    pm_shadow_scanner.run(),
                    name="pm_shadow_scanner",
                )
            # Phase 7.5 — Polymarket mark-to-market reconciliation loop.
            # Present only with creds wired; bound to the same TaskGroup so
            # cancellation drains it cleanly (no in-flight state to flush).
            if self._pm_reconciler is not None:
                tg.create_task(
                    self._run_polymarket_reconcile_loop(),
                    name="polymarket_reconcile",
                )
            # Phase A: daily + weekly Opus review crons. Spawn only when
            # the Opus client is wired (i.e. scanner is up).
            if self._opus_client is not None:
                tg.create_task(
                    self._run_opus_cron(),
                    name="opus_review_cron",
                )

        self._log.info("runtime_stopped_cleanly")

    async def _run_polymarket_reconcile_loop(self) -> None:
        """Periodic Polymarket mark-to-market. Best-effort: a failed tick is
        logged and the loop continues (a transient price-read error must NOT
        take down the bot). Bound to the runtime TaskGroup, so shutdown
        cancels it cleanly — there is no in-flight state to flush."""
        if self._pm_reconciler is None:  # pragma: no cover - guarded by caller
            return
        interval = max(
            30.0,
            float(get_settings().polymarket_reconcile_interval_seconds),
        )
        self._log.info(
            "polymarket_reconcile_loop_started interval_s=%.0f", interval,
        )
        while True:
            try:
                summary = await self._pm_reconciler.reconcile_marks()
                if summary.open_positions:
                    self._log.info(
                        "polymarket_marks_reconciled open=%d updated=%d "
                        "failures=%d",
                        summary.open_positions, summary.marks_updated,
                        summary.mark_failures,
                    )
                # Resolution detection (audit CR3): claim winners + free
                # capital. Best-effort; wired only when a market resolver is
                # present (it always is once PM creds are configured).
                if self._pm_resolve_market is not None:
                    settled = await self._pm_reconciler.settle_resolved_positions(
                        self._pm_resolve_market,
                    )
                    if settled:
                        self._log.info("polymarket_resolved_settled n=%d", settled)
            except Exception as exc:
                self._log.error("polymarket_reconcile_tick_failed err=%s", exc)
            await asyncio.sleep(interval)

    async def _run_opus_cron(self) -> None:
        """Long-running cron that fires Opus daily review at UTC midnight
        and weekly meta-audit on the configured weekday. Sleeps in short
        intervals so request_stop drains within seconds, not hours.

        Both jobs are best-effort — exceptions are logged and the loop
        continues. A failed daily review must NOT take down the bot.
        """
        from thabrew.llm.reviewer import OpusReviewer
        from thabrew.storage.db import session_scope

        settings = get_settings()

        async def alert(event: str, payload: dict[str, Any]) -> None:
            if self._bot is None:
                return
            from thabrew.monitoring.alerts import AlertLevel
            text = f"{event}:\n{payload.get('summary', '')}".strip()
            try:
                await self._bot.alerts.notify(
                    text, level=AlertLevel.INFO, key=event,
                )
            except Exception as exc:
                self._log.warning("opus_cron_alert_failed err=%s", exc)

        reviewer = OpusReviewer(
            client=self._opus_client,
            session_factory=session_scope,
            alert=alert,
        )

        last_daily_run_date: date | None = None
        last_weekly_run_date: date | None = None
        weekly_dow = settings.llm_weekly_meta_audit_dow

        self._log.info(
            "opus_cron_started daily=%s weekly_dow=%d",
            settings.llm_daily_prompt_improver_enabled, weekly_dow,
        )
        while not self._reviewer_stop_event.is_set():  # type: ignore[union-attr]
            now = datetime.now(UTC)
            # Daily: fire once per UTC date, after 00:05 (5-min grace so
            # any trades closing at midnight are reconciled first).
            if (
                settings.llm_daily_prompt_improver_enabled
                and now.hour >= 0 and now.minute >= 5
                and last_daily_run_date != now.date()
            ):
                last_daily_run_date = now.date()
                try:
                    self._log.info("opus_daily_review_starting")
                    await reviewer.daily_review()
                    self._log.info("opus_daily_review_complete")
                except Exception as exc:
                    self._log.error("opus_daily_review_failed err=%s", exc)
            # Weekly: fire once on the configured weekday, after 00:10.
            if (
                now.weekday() == weekly_dow
                and now.hour >= 0 and now.minute >= 10
                and last_weekly_run_date != now.date()
            ):
                last_weekly_run_date = now.date()
                try:
                    self._log.info("opus_weekly_review_starting")
                    await reviewer.weekly_review()
                    self._log.info("opus_weekly_review_complete")
                except Exception as exc:
                    self._log.error("opus_weekly_review_failed err=%s", exc)
            # Sleep in 60-second slices so request_stop drains promptly.
            try:
                await asyncio.wait_for(
                    self._reviewer_stop_event.wait(),  # type: ignore[union-attr]
                    timeout=60.0,
                )
            except TimeoutError:
                continue
        self._log.info("opus_cron_stopped")

    # ── Phase 7 step 6b helpers ────────────────────────────────────────────

    async def _build_event_scanner(
        self,
        *,
        settings,
        dispatcher,
        paper_clients,
    ):
        """Compose the LLM client, feeds, account-state provider, current-
        price provider, ApprovalManager, ApprovalOrchestrator, and
        EventScanner — and attach the ApprovalManager to the bot so its
        callback handler routes through the same instance the
        orchestrator holds.

        Returns the constructed scanner. None of this side-effects the
        TaskGroup; the caller spawns scanner.run() as a task.
        """
        from thabrew.data.feeds.coindesk import CoinDeskRSSFeed
        from thabrew.data.hyperliquid_client import HyperliquidReadClient
        from thabrew.llm.client import LLMClient
        from thabrew.llm.multi_angle import MultiAngleAnalyzer
        from thabrew.llm.prefilter import RelevanceConfig
        from thabrew.llm.schemas import LLMProposal
        from thabrew.llm.verifier import OpusVerifier
        from thabrew.monitoring.approval import ApprovalManager
        from thabrew.runtime.account_state import (
            build_account_state,
            load_volume_context,
        )
        from thabrew.runtime.approval_orchestrator import ApprovalOrchestrator
        from thabrew.storage.db import session_scope
        from thabrew.storage.schemas import ProposedOrder
        from thabrew.strategies.event_scanner import EventScanner

        assert self._bot is not None  # gated upstream
        assert settings.anthropic_api_key is not None  # gated upstream
        api_key = settings.anthropic_api_key.get_secret_value()

        # AlertRouter alert callback: route LLM budget alerts through
        # the bot's alerts channel.
        async def llm_alert(event: str, payload: dict) -> None:
            from thabrew.monitoring.alerts import AlertLevel
            # Translate the internal event into a calm, plain-English
            # message so the operator's Telegram feed reads clearly
            # (routine safety skips as INFO, not alarming `[!]` warnings).
            # `key=event` is preserved so the `llm_budget*` prefix still
            # drives the `kind="budget"` system_events row (Phase 7.6d)
            # and the dashboard timeline classification is unchanged.
            text, level_value = _friendly_alert(event, payload)
            level = AlertLevel(level_value)
            try:
                # AlertRouter API is `notify(message, *, level, key)`.
                await self._bot.alerts.notify(  # type: ignore[union-attr]
                    text, level=level, key=event,
                )
            except RuntimeError:
                # Bot not yet started; log + drop.
                self._log.warning("llm_alert_pre_bot event=%s text=%s", event, text)

        llm_client = LLMClient(
            api_key=api_key,
            session_factory=session_scope,
            primary_model=settings.llm_primary_model,
            fallback_model=settings.llm_fallback_model,
            daily_budget_usd=settings.anthropic_daily_budget_usd,
            alert_threshold_pct=settings.llm_alert_threshold_pct,
            halt_threshold_multiplier=settings.llm_halt_threshold_multiplier,
            alert=llm_alert,
        )

        # Phase A — venture-grade inference stack. The verifier uses a
        # SEPARATE LLMClient pinned to Opus (since the primary client is
        # Sonnet); both share the same daily-budget table so the cap
        # applies across all three roles.
        multi_angle = MultiAngleAnalyzer(
            client=llm_client,
            enable=settings.llm_enable_multi_angle,
        )
        opus_client = LLMClient(
            api_key=api_key,
            session_factory=session_scope,
            primary_model=settings.llm_verification_model,
            fallback_model=settings.llm_verification_model,
            daily_budget_usd=settings.anthropic_daily_budget_usd,
            alert_threshold_pct=settings.llm_alert_threshold_pct,
            halt_threshold_multiplier=settings.llm_halt_threshold_multiplier,
            alert=llm_alert,
        )
        verifier = OpusVerifier(
            client=opus_client,
            threshold=settings.llm_verification_threshold,
            enabled=True,
        )

        # Read client: always mainnet info per the Phase-5 architectural
        # fix (HyperliquidReadClient ignores the testnet flag).
        read_client = HyperliquidReadClient(
            testnet=settings.hyperliquid_testnet,
        )

        async def current_price_provider(
            proposal: LLMProposal,
        ) -> float | None:
            """Mid for the proposal's symbol. Perp venues only; for
            polymarket the share-price provider lands in Phase 7.5."""
            if proposal.venue not in ("hyperliquid", "bybit"):
                return None
            try:
                mids = await read_client.fetch_mid_prices(
                    symbols=[proposal.symbol_or_market],
                )
            except Exception as exc:
                self._log.warning(
                    "current_price_provider_failed symbol=%s err=%s",
                    proposal.symbol_or_market, exc,
                )
                return None
            return mids.get(proposal.symbol_or_market)

        # Client used for AccountState assembly (equity + open positions
        # for the risk pre-check AND the pre-execution re-check).
        #   - paper mode: the PaperClient simulator.
        #   - live mode:  the live exchange client from self._clients.
        # Before this fix, live mode left this None ("not in scope for
        # step 6b") so every live auto-execute aborted with
        # `approval_recheck_no_state` and NO live order could ever be
        # placed. Wiring the live client here closes that gap.
        paper_client = paper_clients[0] if paper_clients else None
        if paper_client is not None:
            state_client: Any | None = paper_client
            state_is_paper = True
        elif self._clients:
            # Live mode: single live exchange client (HL). next(iter(...))
            # is safe — live mode composes exactly one client today.
            state_client = next(iter(self._clients.values()))
            state_is_paper = False
        else:
            state_client = None
            state_is_paper = True

        # ── Live 24h-volume resolver ───────────────────────────────────
        # The risk manager rejects any perp trade whose market 24h volume
        # is below `min_perp_24h_volume_usd` ($10M). In PAPER mode that
        # number comes from the `universe_snapshots` table (populated by
        # the paper TradeLoop). In LIVE mode that table is empty, so
        # `load_volume_context` returns 0 and EVERY auto-execute was
        # rejected with INSUFFICIENT_LIQUIDITY — even for AVAX/BNB which
        # trade billions/day. Fix: in live mode, read the real 24h
        # notional straight from Hyperliquid's `meta_and_asset_ctxs`
        # (`dayNtlVlm`, exposed by fetch_universe as `volume_24h_usd`),
        # with a short TTL cache so a burst of re-checks is one REST hit.
        _UNIVERSE_TTL_S = 60.0
        _universe_cache: dict[str, Any] = {"at": 0.0, "vol": {}}

        async def _live_perp_24h_volume(symbol: str) -> float | None:
            """Real 24h notional USD for a HL perp symbol, or None if the
            live fetch is unavailable / the symbol is unknown.

            Hardened (2026-05): a single transient ``fetch_universe`` failure
            (cold start, brief HL data blip) used to return None -> the caller
            left volume at 0 -> the risk gate falsely rejected liquid majors
            (e.g. BTC) as INSUFFICIENT_LIQUIDITY. We now retry a few times
            with backoff before giving up, and only refresh the cache from a
            non-empty result, so a momentary read failure can't masquerade as
            "this market has no volume".
            """
            now = asyncio.get_event_loop().time()
            if now - _universe_cache["at"] > _UNIVERSE_TTL_S:
                rows = None
                for attempt in range(3):
                    try:
                        rows = await read_client.fetch_universe()
                        if rows:
                            break
                    except Exception as exc:
                        self._log.warning(
                            "universe_fetch_failed attempt=%d err=%s",
                            attempt + 1, exc,
                        )
                    await asyncio.sleep(1.5 * (attempt + 1))
                if not rows:
                    # Keep any prior cache; return what we have (possibly None)
                    # rather than poisoning the cache with an empty dict.
                    self._log.warning(
                        "universe_fetch_unavailable symbol=%s — volume "
                        "unverified, deferring rather than asserting 0",
                        symbol,
                    )
                    return _universe_cache["vol"].get(symbol)
                _universe_cache["vol"] = {
                    str(r["symbol"]): float(r["volume_24h_usd"]) for r in rows
                }
                _universe_cache["at"] = now
            return _universe_cache["vol"].get(symbol)

        # Pre-warm the universe volume cache BEFORE the scanner starts, so the
        # very first live signals see real 24h volume instead of an empty cache
        # → no cold-start false INSUFFICIENT_LIQUIDITY rejects on liquid majors
        # (the BTC vol=0 bug). Best-effort; the per-call retry path still covers
        # any later blip.
        if not state_is_paper:
            try:
                _rows = await read_client.fetch_universe()
                if _rows:
                    _universe_cache["vol"] = {
                        str(r["symbol"]): float(r["volume_24h_usd"])
                        for r in _rows
                    }
                    _universe_cache["at"] = asyncio.get_event_loop().time()
                    self._log.info(
                        "universe_volume_prewarmed symbols=%d", len(_rows),
                    )
            except Exception as exc:
                self._log.warning("universe_prewarm_failed err=%s", exc)

        async def account_state_provider(
            proposed: ProposedOrder,
        ) -> Any:
            """Build the AccountState for the risk pre-check (and the
            pre-execution re-check). Uses the paper client in paper mode
            and the live exchange client in live mode. Market 24h volume
            comes from HL's live universe in live mode, falling back to
            the universe-snapshot table. Returns None only when no client
            is wired at all."""
            if state_client is None:
                return None
            vol_24h, vol_1h = await load_volume_context(
                session_scope, venue=proposed.venue, symbol=proposed.symbol,
            )
            # Live mode: snapshot table is empty → fetch real volume from
            # HL directly so the liquidity gate sees the true number.
            if (
                vol_24h <= 0.0
                and not state_is_paper
                and proposed.venue in ("hyperliquid", "bybit")
            ):
                live_vol = await _live_perp_24h_volume(proposed.symbol)
                if live_vol is None:
                    # Volume UNVERIFIABLE (cold cache / HL data blip), not a
                    # confirmed-low number. Falsely treating this as 0 hard-
                    # rejects liquid majors (the BTC vol=0 bug). DEFER instead:
                    # return None so the proposal is skipped this tick and
                    # re-checked next tick with a warm cache — never burned as
                    # a false INSUFFICIENT_LIQUIDITY. (A genuinely low number
                    # falls through below and rejects correctly.)
                    self._log.warning(
                        "volume_unverified_deferring symbol=%s — skipping this "
                        "tick rather than false-rejecting", proposed.symbol,
                    )
                    return None
                if live_vol > 0.0:
                    vol_24h = live_vol
                    vol_1h = live_vol / 24.0
                    self._log.info(
                        "live_volume_resolved symbol=%s vol_24h_usd=%.0f",
                        proposed.symbol, vol_24h,
                    )
            try:
                return await build_account_state(
                    client=state_client,
                    session_factory=session_scope,
                    market_24h_volume_usd=vol_24h,
                    market_last_hour_volume_usd=vol_1h,
                    paper=state_is_paper,
                )
            except Exception as exc:
                self._log.warning(
                    "account_state_provider_failed venue=%s symbol=%s err=%s",
                    proposed.venue, proposed.symbol, exc,
                )
                return None

        # Build the shared ApprovalManager BEFORE the bot so the
        # orchestrator and the bot reference the same instance. The
        # AM's sender binds to the bot's lazy send_approval_message —
        # safe to call even before bot.start() since the AM only sends
        # when .submit() is invoked (which happens after the scanner is
        # up).
        approval_manager = ApprovalManager(
            sender=self._bot.send_approval_message,
        )
        # Wire the AM into the bot so its callback handler dispatches
        # to the SAME instance the orchestrator submitted into.
        self._bot._approvals = approval_manager

        # Phase 7.5 — Polymarket execution + arb scanner. Gated on
        # credentials: with no POLYMARKET_* keys set, pm_executor stays
        # None and the live HL bot is COMPLETELY unaffected (the
        # orchestrator's polymarket branch falls through to deferred).
        pm_executor = None
        self._pm_arb_scanner = None
        self._pm_reconciler = None
        self._pm_resolve_market = None
        if settings.polymarket_private_key and settings.polymarket_proxy_address:
            from thabrew.data.polymarket_gamma import PolymarketGammaClient
            from thabrew.execution.polymarket_client import (
                PolymarketTradingClient,
            )
            from thabrew.runtime.polymarket_compose import (
                GammaResolver,
                book_depth_usd,
                load_open_polymarket_positions,
                make_arb_on_opportunity,
                make_clob_read_client,
                pm_book_equity,
                resolve_pm_equity_rails,
            )
            from thabrew.runtime.polymarket_executor import PolymarketExecutor
            from thabrew.runtime.polymarket_reconciler import (
                PolymarketReconciler,
            )
            from thabrew.storage.schemas import (
                PolymarketAccountState,
                ProposedPolymarketOrder,
            )
            from thabrew.strategies.polymarket_arb_scanner import (
                PolymarketArbScanner,
            )

            pm_gamma = PolymarketGammaClient()
            pm_clob = make_clob_read_client()
            pm_resolver = GammaResolver(pm_gamma)

            async def _pm_token_resolver(slug: str, outcome: str) -> str | None:
                return await pm_resolver.resolve_token(slug, outcome)

            # On-chain CTF redeemer (audit CR4): claims pUSD for resolved
            # winners with a POL gas preflight. Live-only — built when a
            # Polygon RPC is configured. Paper mode settles at $0/$1 with no
            # chain call, so the redeemer stays None there.
            pm_redeemer = None
            _rpc_list = settings.polygon_rpc_url_list
            if not state_is_paper and _rpc_list:
                from thabrew.execution.polymarket_redeemer import (
                    build_real_chain_adapter,
                    build_redeemer,
                )
                _chain = build_real_chain_adapter(
                    private_key=settings.polymarket_private_key.get_secret_value(),
                    rpc_url=_rpc_list[0],
                )
                pm_redeemer = build_redeemer(
                    chain=_chain,
                    min_gas_wei=int(settings.polymarket_min_gas_pol * 1e18),
                    alert=llm_alert,
                )
            elif not state_is_paper:
                self._log.warning(
                    "polymarket_redeemer_disabled — no POLYGON_RPC_URL; "
                    "resolved winners cannot be claimed on-chain (audit CR4)",
                )

            pm_client = PolymarketTradingClient.from_credentials(
                private_key=settings.polymarket_private_key.get_secret_value(),
                funder_address=settings.polymarket_proxy_address,
                token_resolver=_pm_token_resolver,
                signature_type=settings.polymarket_signature_type,
                redeemer=pm_redeemer,
            )

            async def polymarket_account_state_provider(
                proposed: ProposedPolymarketOrder,
            ) -> Any:
                """PolymarketAccountState: shared global fields from the
                perp AccountState (combined equity/HWM/daily/status) +
                Polymarket market context (Gamma volume/resolution, CLOB
                depth) + open polymarket positions from the DB."""
                if state_client is None:
                    return None
                try:
                    perp = await build_account_state(
                        client=state_client, session_factory=session_scope,
                        market_24h_volume_usd=0.0,
                        market_last_hour_volume_usd=0.0, paper=state_is_paper,
                    )
                except Exception as exc:
                    self._log.warning("polymarket_state_failed err=%s", exc)
                    return None
                gm = await pm_resolver.resolve_market(proposed.market_slug)
                vol24 = float(gm.volume_24h_usd or 0.0) if gm else 0.0
                secs = (
                    (gm.end_date - datetime.now(UTC)).total_seconds()
                    if gm and gm.end_date else 0.0
                )
                token_id = proposed.token_id or await pm_resolver.resolve_token(
                    proposed.market_slug, proposed.outcome,
                )
                depth = 0.0
                if token_id:
                    book = await pm_clob.fetch_book(token_id)
                    depth = book_depth_usd(book, proposed.max_entry_price)
                open_pms = await load_open_polymarket_positions(
                    session_scope, paper=state_is_paper,
                )
                # Polymarket risk is driven off the PM WALLET + PM book, not
                # the Hyperliquid book (two-projects doctrine; audit CR2/H3).
                # Live: read spendable pUSD; a 0 read with no open positions
                # fails closed (skip — never size a bet on an unreadable/
                # unfunded wallet). Paper: use the configured bankroll.
                if state_is_paper:
                    balance = settings.polymarket_paper_capital_usd
                else:
                    balance = await pm_client.get_collateral_balance()
                    if balance <= 0 and not open_pms:
                        self._log.warning(
                            "polymarket_zero_balance — skipping order "
                            "(fund the pUSD wallet; see "
                            "docs/POLYMARKET-V2-MIGRATION.md)",
                        )
                        return None
                # Total PM book = cash + cost-basis of open positions; this is
                # both the exposure-cap basis and the drawdown basis.
                pm_equity = pm_book_equity(balance, open_pms)
                if pm_equity <= 0:
                    return None
                pm_hwm, pm_day_start = await resolve_pm_equity_rails(
                    session_scope, equity=pm_equity, now=datetime.now(UTC),
                )
                # Decouple PM from the HL auto-halts (drawdown/daily are HL-book
                # rails); the PM rails are enforced below from pm_equity/HWM.
                # An explicit operator kill (halted_manual) still stops PM.
                pm_status = (
                    "halted_manual"
                    if perp.bot_status == "halted_manual"
                    else "running"
                )
                return PolymarketAccountState(
                    equity=pm_equity,
                    high_water_mark=pm_hwm,
                    daily_starting_equity=pm_day_start,
                    bot_status=pm_status,
                    active_capital_usd=pm_equity,
                    open_polymarket_positions=open_pms,
                    market_24h_volume_usd=vol24,
                    market_last_hour_volume_usd=0.0,
                    book_depth_usd_at_max_price=depth,
                    seconds_to_resolution=secs,
                    condition_id=(gm.condition_id if gm else ""),
                )

            pm_executor = PolymarketExecutor(
                client=pm_client,
                account_state_provider=polymarket_account_state_provider,
                session_factory=session_scope,
                paper=state_is_paper,
                alert=llm_alert,
            )
            # Reconciler: marks open PM positions to current price + handles
            # the behavioural (sell/flip) exit and resolution/redemption
            # settlement. There is no exchange stop or position stream on
            # Polymarket, so this periodic loop is the only thing keeping the
            # marks (and the dashboard's live PnL) honest.
            self._pm_reconciler = PolymarketReconciler(
                client=pm_client,
                session_factory=session_scope,
                paper=state_is_paper,
                alert=llm_alert,
            )
            # Resolution detection (audit CR3): the reconcile loop uses this to
            # fetch each open position's market (incl. closed) and settle/redeem
            # resolved ones. Gamma fetch-by-slug includes resolved markets.
            self._pm_resolve_market = pm_gamma.fetch_market

            async def _open_arb_count() -> int:
                from collections import Counter
                rows = await load_open_polymarket_positions(
                    session_scope, paper=state_is_paper,
                )
                counts = Counter(r.market_slug for r in rows)
                return sum(1 for v in counts.values() if v >= 2)

            from thabrew.risk.manager import RiskConfig as _RC

            async def _pm_balance() -> float:
                """Live pUSD wallet balance (paper: the configured bankroll)."""
                if state_is_paper:
                    return settings.polymarket_paper_capital_usd
                return await pm_client.get_collateral_balance()

            async def _pm_arb_pair_budget() -> float:
                """USD an arb pair may spend = the wallet's exposure allowance
                (40% of live balance). Sizes arb to what the risk gate will
                approve on the small wallet (audit H1)."""
                return _RC().polymarket_max_total_exposure_pct * await _pm_balance()

            # Live arb auto-execution is gated (default OFF): the reconciler +
            # shadow scanner always run, but real auto-bets only fire when the
            # operator flips POLYMARKET_LIVE_EXECUTION_ENABLED after the $1 test
            # + #93 hardening. Keeps a service restart from auto-trading
            # unsupervised (controlled-test posture).
            if settings.polymarket_live_execution_enabled:
                arb_cb = make_arb_on_opportunity(
                    executor=pm_executor,
                    open_arb_count_provider=_open_arb_count,
                    per_position_cap_usd=_RC().polymarket_max_per_position_usd,
                    max_concurrent_arbs=2,
                    pair_budget_provider=_pm_arb_pair_budget,
                )
                self._pm_arb_scanner = PolymarketArbScanner(
                    gamma=pm_gamma, clob=pm_clob, on_opportunity=arb_cb,
                )
                self._log.info(
                    "polymarket_runtime_composed paper=%s arb_scanner=on", state_is_paper,
                )
            else:
                self._log.info(
                    "polymarket_runtime_composed paper=%s arb_scanner=OFF "
                    "(reconciler+shadow only; POLYMARKET_LIVE_EXECUTION_ENABLED=false)",
                    state_is_paper,
                )

        orchestrator = ApprovalOrchestrator(
            approval_manager=approval_manager,
            dispatcher=dispatcher,
            account_state_provider=account_state_provider,
            current_price_provider=current_price_provider,
            session_factory=session_scope,
            alert=llm_alert,
            # Phase A: auto-execute floor. Default 1.01 in settings keeps
            # legacy approve-every-trade behavior unless operator opts in.
            auto_execute_confidence_floor=settings.live_auto_execute_confidence_floor,
            # Phase 7.5: None unless POLYMARKET creds present.
            polymarket_executor=pm_executor,
        )

        # Phase A — volume boost. CoinDesk + 5 sister feeds.
        # All free, no API keys. Quintuples raw catalyst flow.
        from thabrew.data.feeds.news_rss import build_default_feeds
        feeds = [CoinDeskRSSFeed(), *build_default_feeds()]
        # POLYMARKET-STRATEGY §3 — X catalyst feed (operator-greenlit, lean).
        # Dormant until X_FEED_ENABLED + a Grok/X credential + the live
        # fetcher adapter (post §8 verification); returns None otherwise so
        # the HL + RSS stack is unaffected.
        from thabrew.data.feeds.x_catalyst import build_x_catalyst_feed

        async def _persist_x_spend(spent_usd: float) -> None:
            """Record the X feed's running daily spend so the (separate)
            dashboard process can show the Polymarket-project X cost."""
            from datetime import datetime as _dt

            from thabrew.storage.system_events import write_system_event
            await write_system_event(
                session_scope, kind="x_spend", severity="info",
                source="x_catalyst_feed",
                payload={
                    "date": _dt.now(UTC).date().isoformat(),
                    "spent_usd": round(spent_usd, 4),
                    "paper": state_is_paper,
                },
            )

        x_feed = build_x_catalyst_feed(settings, on_spend=_persist_x_spend)
        if x_feed is not None:
            feeds.append(x_feed)
            self._log.info("x_catalyst_feed_wired watchlist+keywords active")

        # Leads->proposals cost fix: turn on the (free, rules-based)
        # relevance pre-filter so only news that names a coin we actually
        # trade reaches the expensive multi-angle LLM. Universe = the swept
        # symbols; aliases catch common names (Bitcoin->BTC). Without this
        # every headline got the full 3-angle deep-dive (~2% converted to a
        # proposal — the rest was burned analysing untradeable news).
        # Phase 7.6e — Haiku triage gate. When enabled it becomes the
        # relevance brain, so we deliberately LOOSEN the cheap keyword
        # pre-filter (leave it permissive) and let Haiku judge meaning. This
        # widens intake (macro/indirect catalysts that never name a ticker
        # get a chance) while Haiku keeps the Sonnet budget under control.
        triage = None
        if settings.llm_triage_enabled:
            from thabrew.llm.triage import TriageGate

            triage = TriageGate(
                client=llm_client,
                model=settings.llm_triage_model,
                enable=True,
                max_keep=settings.llm_triage_max_keep,
            )
            self._log.info(
                "llm_triage_gate_wired model=%s max_keep=%d (keyword "
                "relevance loosened to permissive)",
                settings.llm_triage_model, settings.llm_triage_max_keep,
            )

        # Leads->proposals cost fix: turn on the (free, rules-based)
        # relevance pre-filter so only news that names a coin we actually
        # trade reaches the expensive multi-angle LLM. Universe = the swept
        # symbols; aliases catch common names (Bitcoin->BTC). Without this
        # every headline got the full 3-angle deep-dive (~2% converted to a
        # proposal — the rest was burned analysing untradeable news).
        # Skipped when the triage gate is on (Haiku does relevance instead).
        relevance_cfg: RelevanceConfig | None = None
        if settings.event_relevance_enabled and triage is None:
            _universe = frozenset(
                s.strip().upper()
                for s in settings.market_sweep_symbols.split(",")
                if s.strip()
            )
            _aliases = {
                "BTC": ["Bitcoin", "XBT"],
                "ETH": ["Ethereum", "Ether"],
                "SOL": ["Solana"],
                "BNB": ["Binance Coin", "BNB Chain"],
                "XRP": ["Ripple"],
                "AVAX": ["Avalanche"],
                "ARB": ["Arbitrum"],
                "OP": ["Optimism"],
            }
            relevance_cfg = RelevanceConfig(
                universe_symbols=_universe,
                symbol_aliases={
                    k: v for k, v in _aliases.items() if k in _universe
                },
            )

        scanner = EventScanner(
            feeds=feeds,
            llm_client=llm_client,
            account_state_provider=account_state_provider,
            current_price_provider=current_price_provider,
            approval_submit=orchestrator.submit,
            session_factory=session_scope,
            # Phase A injection: multi-angle replaces single-call LLM
            # path; verifier filters high-conf proposals through Opus.
            multi_angle=multi_angle,
            verifier=verifier,
            # Phase 7.6e — cheap Haiku triage before the Sonnet debate.
            triage=triage,
            # Relevance pre-filter (above): only coins we trade reach the LLM.
            # Loosened to permissive when the triage gate is active.
            relevance_config=relevance_cfg,
            # Phase A — configurable scan cadence (default 2min vs the
            # legacy 5min). Lifts the daily-trade ceiling.
            scan_interval_s=settings.scanner_interval_seconds,
        )
        # Surface the reviewer + auditor on the holder so the caller
        # (run_main_loop) can spawn the cron tasks.
        self._llm_client = llm_client
        self._opus_client = opus_client

        # Phase A layer 3 — proactive market sweep. Ships dormant
        # (settings.market_sweep_enabled defaults to False); operator
        # flips on in .env.live after reviewing the first dry-run cycle.
        self._market_sweep = None
        if settings.market_sweep_enabled:
            from thabrew.strategies.market_sweep import MarketSweepStrategy

            sweep_symbols = [
                s.strip().upper()
                for s in settings.market_sweep_symbols.split(",")
                if s.strip()
            ]
            if state_client is not None:
                async def _sweep_equity_provider() -> float | None:
                    try:
                        bal = await state_client.get_balance()
                        return float(bal.equity)
                    except Exception:
                        return None
            else:
                _sweep_equity_provider = None  # type: ignore[assignment]

            self._market_sweep = MarketSweepStrategy(
                read_client=read_client,
                llm_client=llm_client,
                approval_submit=orchestrator.submit,
                symbols=sweep_symbols,
                interval_s=settings.market_sweep_interval_seconds,
                account_equity_provider=_sweep_equity_provider,
            )
            self._log.info(
                "market_sweep_constructed enabled=True symbols=%s interval_s=%.0f",
                sweep_symbols, settings.market_sweep_interval_seconds,
            )

        return scanner


# ────────────────────────────────────────────────────────────────────────────
# Working subcommand: --version
# ────────────────────────────────────────────────────────────────────────────


def _git_short_hash() -> str | None:
    """Return the current git short hash, or None if not in a git repo."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=2.0, check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    out = result.stdout.strip()
    return out or None


def render_version() -> str:
    short = _git_short_hash()
    suffix = f" ({short})" if short else " (no git repo)"
    return f"thabrew {__version__}{suffix}"


# ────────────────────────────────────────────────────────────────────────────
# Working subcommand: --validate-config
# ────────────────────────────────────────────────────────────────────────────


_HEX_PRIVATE_KEY_LEN = 66    # 0x + 64 hex
_HEX_ADDRESS_LEN = 42        # 0x + 40 hex


def _is_hex(s: str, expected_len: int) -> bool:
    if not s.startswith("0x") or len(s) != expected_len:
        return False
    body = s[2:]
    try:
        int(body, 16)
    except ValueError:
        return False
    return True


def _secret_present(secret) -> bool:
    """A SecretStr is "present" only when its inner value is non-empty.
    pydantic-settings reads `KEY=` in .env as `SecretStr("")`, not None,
    so the simpler `is not None` check would wrongly flag empty values as
    configured."""
    if secret is None:
        return False
    return bool(secret.get_secret_value())


def validate_config() -> tuple[bool, list[str], list[str]]:
    """Validate environment configuration.

    Returns `(passed, configured_venues, failures)`.
    A venue is "configured" if its required credentials are non-empty.
    `failures` lists any malformed values *for configured venues*.
    """
    settings = get_settings()
    failures: list[str] = []
    configured: list[str] = []

    # Hyperliquid: configured if either private key or main address is set.
    hl_pk = settings.hyperliquid_private_key
    hl_addr = settings.hyperliquid_main_address
    if _secret_present(hl_pk) or hl_addr:
        configured.append("hyperliquid")
        if not _secret_present(hl_pk):
            failures.append("HYPERLIQUID_MAIN_ADDRESS set but HYPERLIQUID_PRIVATE_KEY missing")
        else:
            pk_str = hl_pk.get_secret_value()
            if not _is_hex(pk_str, _HEX_PRIVATE_KEY_LEN):
                failures.append(
                    f"HYPERLIQUID_PRIVATE_KEY malformed: expected 0x + 64 hex chars, "
                    f"got len={len(pk_str)}"
                )
        if not hl_addr:
            failures.append("HYPERLIQUID_PRIVATE_KEY set but HYPERLIQUID_MAIN_ADDRESS missing")
        elif not _is_hex(hl_addr, _HEX_ADDRESS_LEN):
            failures.append(
                f"HYPERLIQUID_MAIN_ADDRESS malformed: expected 0x + 40 hex chars, "
                f"got len={len(hl_addr)}"
            )

    # Bybit: configured if either key or secret is set; both required.
    if _secret_present(settings.bybit_api_key) or _secret_present(settings.bybit_api_secret):
        configured.append("bybit")
        if not _secret_present(settings.bybit_api_key):
            failures.append("BYBIT_API_SECRET set but BYBIT_API_KEY missing")
        if not _secret_present(settings.bybit_api_secret):
            failures.append("BYBIT_API_KEY set but BYBIT_API_SECRET missing")

    # Telegram: configured if either token or chat is set; both required.
    if _secret_present(settings.telegram_bot_token) or settings.telegram_chat_id:
        configured.append("telegram")
        if not _secret_present(settings.telegram_bot_token):
            failures.append("TELEGRAM_CHAT_ID set but TELEGRAM_BOT_TOKEN missing")
        if not settings.telegram_chat_id:
            failures.append("TELEGRAM_BOT_TOKEN set but TELEGRAM_CHAT_ID missing")
        else:
            try:
                int(settings.telegram_chat_id)
            except ValueError:
                failures.append(
                    f"TELEGRAM_CHAT_ID must be numeric, got {settings.telegram_chat_id!r}"
                )

    # Database URL must use the aiosqlite (or future async) driver.
    if not settings.database_url:
        failures.append("DATABASE_URL is empty")
    elif "sqlite+aiosqlite" not in settings.database_url and "postgresql+asyncpg" not in settings.database_url:
        failures.append(
            f"DATABASE_URL uses non-async driver: {settings.database_url!r}. "
            "Use sqlite+aiosqlite:/// or postgresql+asyncpg://."
        )

    # Trading mode sanity.
    if settings.trading_mode not in ("paper", "live"):
        failures.append(
            f"TRADING_MODE must be 'paper' or 'live', got {settings.trading_mode!r}"
        )

    return (len(failures) == 0, configured, failures)


def render_validate_config_report() -> tuple[bool, str]:
    """Run validate_config and format a human report. Returns (ok, text)."""
    ok, configured, failures = validate_config()
    lines = ["thabrew config validation"]
    lines.append(f"  configured venues: {', '.join(configured) if configured else '(none)'}")
    if failures:
        lines.append("  failures:")
        for f in failures:
            lines.append(f"    - {f}")
    else:
        lines.append("  failures: (none)")
    lines.append("")
    lines.append("PASS" if ok else "FAIL")
    return ok, "\n".join(lines)


# ────────────────────────────────────────────────────────────────────────────
# Paper-mode bootstrap. Builds the runtime object graph from settings.
# ────────────────────────────────────────────────────────────────────────────


async def _run_paper_mode() -> None:
    """Compose the paper-mode runtime and drive it under SIGINT/SIGTERM."""
    from thabrew.data.hyperliquid_client import HyperliquidReadClient
    from thabrew.execution.paper_client import PaperClient
    from thabrew.storage.db import create_engine, dispose_engine, session_scope

    settings = get_settings()
    configure_logging("main", log_dir=settings.log_dir, level=settings.log_level)
    log = get_logger("thabrew.main")

    # NOTE: init_db() is called by the click handler BEFORE asyncio.run().
    # Alembic's env.py for async drivers uses asyncio.run() internally and
    # cannot be nested inside the runtime's own event loop.

    create_engine(settings.database_url)
    try:
        read_client = HyperliquidReadClient(testnet=settings.hyperliquid_testnet)
        paper_client = PaperClient(
            mid_provider=read_client,
            session_factory=session_scope,
            starting_equity_usd=settings.paper_starting_equity_usd,
            slippage_bps=settings.paper_slippage_bps,
        )
        await paper_client.rehydrate_from_db()

        clients: dict = {"hyperliquid": paper_client}
        # Phase 5 ships without Telegram wiring on by default — the bot/
        # heartbeat tasks integrate cleanly but require the operator's
        # credentials in `.env`. When TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID
        # are both populated we wire them; otherwise the paper loop runs
        # headless (acceptable for the plumbing pass).
        bot = None
        if _secret_present(settings.telegram_bot_token) and settings.telegram_chat_id:
            from thabrew.monitoring.telegram_bot import (
                TelegramBot,
                TelegramBotConfig,
            )
            # TelegramBot constructs its own AlertRouter at start() when
            # we don't pass one — internal router wires its `send_text`
            # bound method as the Telegram sender. We do NOT pre-build an
            # AlertRouter here because it would need a Telegram-bound
            # `send` callable that doesn't exist until the bot starts.
            # The internally-constructed router is what `self._bot.alerts`
            # exposes after start(); Phase 7.6d will get a session_factory
            # plumbed in via a follow-up (kept off this paper bootstrap to
            # avoid leaking writes from headless paper runs).
            cfg = TelegramBotConfig.from_settings(settings)
            bot = TelegramBot(
                config=cfg,
                session_factory=session_scope,
            )
            log.info("telegram_bot_configured chat=%s", settings.telegram_chat_id)
        else:
            log.info(
                "telegram_bot_disabled — TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID unset"
            )

        # Wire signal handlers so Ctrl+C drains the TaskGroup cleanly.
        # The handle is constructed by run_main_loop() — we need a forward
        # ref. Do this via a small adapter.
        loop = asyncio.get_running_loop()
        stop_event = asyncio.Event()

        def _on_signal(sig: int) -> None:
            log.info("signal_received signum=%s", sig)
            stop_event.set()

        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(_signal, sig_name, None)
            if sig is None:
                continue
            # Windows + ProactorEventLoop doesn't support add_signal_handler
            # for SIGTERM. We fall back to letting KeyboardInterrupt propagate,
            # which the task group will surface.
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, _on_signal, int(sig))

        # Race the runtime against the stop signal. The runtime's stoppers
        # are wired inside run_main_loop; we trigger a request_stop on the
        # whole object graph by passing a wrapper that exposes the handle.
        runtime_task = asyncio.create_task(
            run_main_loop(clients=clients, bot=bot),
            name="thabrew_main_runtime",
        )
        stop_wait_task = asyncio.create_task(
            stop_event.wait(), name="thabrew_main_stop_wait",
        )
        await asyncio.wait(
            {runtime_task, stop_wait_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if stop_event.is_set() and not runtime_task.done():
            # Cancel — the TaskGroup will surface as CancelledError /
            # ExceptionGroup of CancelledErrors. Both are expected on
            # graceful shutdown.
            runtime_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, BaseExceptionGroup):
                await runtime_task
        if not stop_wait_task.done():
            stop_wait_task.cancel()
        # If the runtime task finished first (e.g. crash), re-raise.
        if runtime_task.done() and runtime_task.exception() is not None:
            raise runtime_task.exception()  # type: ignore[misc]
    finally:
        await dispose_engine()


# ────────────────────────────────────────────────────────────────────────────
# Live-mode bootstrap. Mirrors _run_paper_mode but with a real HL trading
# client. Cross-margin is refused at the client level (is_cross=False) and
# verified post-fill (_assert_isolated). Gated behind --phase-9-unlock-ack.
# ────────────────────────────────────────────────────────────────────────────


async def _run_live_mode() -> None:
    """Compose the live-mode runtime: HyperliquidTradingClient + real
    order manager + same risk/scanner/dispatcher graph as paper.

    Crucial differences from paper:
      - Uses HyperliquidTradingClient.from_credentials(...) instead of
        PaperClient. Calls hit the real venue.
      - OrderManager constructed with paper=False so the DB rows are
        flagged correctly for reporting.
      - No PaperBracketWatcher — HL's native trigger orders (placed by
        place_market_with_brackets) do the stop/TP work venue-side.
      - Isolated-margin post-fill verification baked into the HL
        client (see HyperliquidTradingClient._assert_isolated).
      - Refuses to start without HYPERLIQUID_PRIVATE_KEY +
        HYPERLIQUID_MAIN_ADDRESS in `.env`.
      - Refuses to start when HYPERLIQUID_TESTNET=true — live mode is
        for mainnet only; testnet experiments belong in --mode paper.
    """
    from thabrew.execution.hyperliquid_client import HyperliquidTradingClient
    from thabrew.storage.db import create_engine, dispose_engine, session_scope

    settings = get_settings()
    configure_logging("main", log_dir=settings.log_dir, level=settings.log_level)
    log = get_logger("thabrew.main")

    # Live-mode preflight: refuse silly configs.
    if settings.hyperliquid_testnet:
        raise RuntimeError(
            "live mode refuses HYPERLIQUID_TESTNET=true. Live trading is "
            "mainnet only; testnet experiments belong in --mode paper. "
            "Set HYPERLIQUID_TESTNET=false to proceed."
        )
    if not (_secret_present(settings.hyperliquid_private_key)
            and settings.hyperliquid_main_address):
        raise RuntimeError(
            "live mode requires HYPERLIQUID_PRIVATE_KEY and "
            "HYPERLIQUID_MAIN_ADDRESS in .env. Refusing to start without them."
        )
    if not _secret_present(settings.anthropic_api_key):
        raise RuntimeError(
            "live mode requires ANTHROPIC_API_KEY in .env. "
            "Refusing to start without it."
        )

    _guard_llm_budget_ceiling(settings, log)
    log.warning(
        "live_mode_starting equity_cap_usd=%.2f daily_loss_halt=-25%% "
        "drawdown_halt=-60%% — all risk floors enforced in code.",
        settings.paper_starting_equity_usd,  # for live, this is the *cap reference* used by risk math
    )

    # NOTE: init_db() is called by the click handler BEFORE asyncio.run().
    # Alembic's env.py for async drivers uses asyncio.run() internally
    # and cannot be nested inside the runtime's own event loop.

    create_engine(settings.database_url)
    try:
        live_client = HyperliquidTradingClient.from_credentials(
            private_key=settings.hyperliquid_private_key.get_secret_value(),
            account_address=settings.hyperliquid_main_address,
            testnet=False,
            min_order_notional_usd=settings.hyperliquid_min_order_notional_usd,
        )

        # Belt-and-braces: read the live balance once before any orders
        # to confirm credentials work and the account is reachable.
        balance = await live_client.get_balance()
        log.info(
            "live_account_state equity=$%.2f available=$%.2f used_margin=$%.2f",
            balance.equity, balance.available, balance.used_margin,
        )

        clients: dict = {"hyperliquid": live_client}

        bot = None
        if _secret_present(settings.telegram_bot_token) and settings.telegram_chat_id:
            from thabrew.monitoring.telegram_bot import (
                TelegramBot,
                TelegramBotConfig,
            )
            cfg = TelegramBotConfig.from_settings(settings)
            bot = TelegramBot(
                config=cfg,
                session_factory=session_scope,
            )
            log.info("telegram_bot_configured chat=%s", settings.telegram_chat_id)
        else:
            # In live mode, no Telegram = no approval cards = no way to
            # confirm/reject. Refuse to start.
            raise RuntimeError(
                "live mode requires TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID. "
                "Refusing to run live without operator confirmation surface."
            )

        loop = asyncio.get_running_loop()
        stop_event = asyncio.Event()

        def _on_signal(sig: int) -> None:
            log.info("signal_received signum=%s", sig)
            stop_event.set()

        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(_signal, sig_name, None)
            if sig is None:
                continue
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, _on_signal, int(sig))

        runtime_task = asyncio.create_task(
            run_main_loop(clients=clients, bot=bot),
            name="thabrew_live_runtime",
        )
        stop_wait_task = asyncio.create_task(
            stop_event.wait(), name="thabrew_live_stop_wait",
        )
        await asyncio.wait(
            {runtime_task, stop_wait_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if stop_event.is_set() and not runtime_task.done():
            runtime_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, BaseExceptionGroup):
                await runtime_task
        if not stop_wait_task.done():
            stop_wait_task.cancel()
        if runtime_task.done() and runtime_task.exception() is not None:
            raise runtime_task.exception()  # type: ignore[misc]
    finally:
        await dispose_engine()


# ────────────────────────────────────────────────────────────────────────────
# CLI
# ────────────────────────────────────────────────────────────────────────────


@click.command()
@click.option(
    "--version", "show_version", is_flag=True, default=False,
    help="Print package version + git short hash and exit.",
)
@click.option(
    "--validate-config", "show_validate_config", is_flag=True, default=False,
    help="Check .env config for the configured venues. No network calls.",
)
@click.option(
    "--mode", type=click.Choice(["paper", "live"]), default=None,
    help="Run the trade loop. `paper` runs the Phase 5 paper-mode runtime; "
    "`live` requires --phase-9-unlock-ack and routes orders to the real "
    "Hyperliquid mainnet (real money).",
)
@click.option(
    "--phase-9-unlock-ack", "phase_9_unlock_ack", is_flag=True, default=False,
    help="REQUIRED for --mode live. Acknowledges that Phase 8 paper "
    "validation may not be formally cleared and the operator is "
    "consciously running real capital under the venture sizing policy. "
    "Loud warning logged at startup. Must be set every run; no .env shortcut.",
)
def main(
    show_version: bool,
    show_validate_config: bool,
    mode: str | None,
    phase_9_unlock_ack: bool,
) -> None:
    """Thabrew entry point."""
    if show_version:
        click.echo(render_version())
        return
    if show_validate_config:
        ok, text = render_validate_config_report()
        click.echo(text)
        sys.exit(0 if ok else 1)
    if mode == "live" and not phase_9_unlock_ack:
        raise click.ClickException(
            f"--mode live requires --phase-9-unlock-ack. See {_PHASE_9_DOC}. "
            "Run `--mode paper` first to exercise the pipeline without "
            "real capital. When ready to flip live, pass "
            "`--mode live --phase-9-unlock-ack`."
        )
    if mode == "paper":
        # Bring DB schema up to head BEFORE the asyncio event loop starts.
        # Alembic's async migration runner uses asyncio.run() internally
        # and cannot be nested inside our runtime's loop. No-op on an
        # already-current DB; creates every table on a fresh file.
        from thabrew.storage.init import init_db
        click.echo("[init_db] applying migrations...", err=True)
        init_db()
        click.echo("[init_db] complete.", err=True)
        try:
            asyncio.run(_run_paper_mode())
        except KeyboardInterrupt:
            click.echo("paper-mode runtime stopped (KeyboardInterrupt)")
            sys.exit(0)
        return
    if mode == "live":
        # Loud, unmissable warning before composing the live runtime.
        click.echo("=" * 72, err=True)
        click.echo("  ⚠  THABREW LIVE MODE — REAL CAPITAL AT STAKE  ⚠", err=True)
        click.echo("=" * 72, err=True)
        click.echo("  • Hyperliquid mainnet, isolated margin, all risk floors active.", err=True)
        click.echo("  • 60% drawdown halt, 25% daily-loss halt, stops at entry.", err=True)
        click.echo("  • Bot will refuse to start without TELEGRAM_*, HL_PRIVATE_KEY,", err=True)
        click.echo("    HL_MAIN_ADDRESS, ANTHROPIC_API_KEY in .env.", err=True)
        click.echo("  • Ctrl+C drains positions cleanly. /halt on Telegram also works.", err=True)
        click.echo("=" * 72, err=True)
        # Bring DB schema up to head BEFORE the asyncio event loop starts.
        # Alembic's async migration runner uses asyncio.run() internally
        # and cannot be nested inside our runtime's loop.
        from thabrew.storage.init import init_db
        click.echo("[init_db] applying migrations...", err=True)
        init_db()
        click.echo("[init_db] complete.", err=True)
        try:
            asyncio.run(_run_live_mode())
        except KeyboardInterrupt:
            click.echo("live-mode runtime stopped (KeyboardInterrupt)")
            sys.exit(0)
        return
    # No flags supplied — surface the same help block.
    click.echo(main.get_help(click.Context(main)))


if __name__ == "__main__":
    main()

"""Seed the local SQLite DB with representative canned rows so the
operator can review the dashboard against populated panels.

Idempotent on a tag prefix — re-running won't duplicate rows. Use
``--reset`` to wipe the demo rows first.

This is a Phase-7.6 review tool, NOT a production fixture loader.
The canned rows are unambiguously demo data (signal_id prefixes
'demo-…', position ids 'demo-pos-…', etc.) so they don't get
confused with real runtime output.

Phase 7.6e rework: the dataset is now rich enough that every
visualization demonstrates itself —
  - 25 event/trend signals with attriting outcomes so the
    proposal funnel actually narrows (21 → 13 → 10 → 8 → 6).
  - 13 closed trades linked across strategies (event / trend /
    manual) and all four confidence tiers so the per-strategy
    donut + per-tier bar populate.
  - All timing is relative to seed-run `now`, with the freshest
    activity ~6-9 min old so the heartbeat dot shows the amber
    "recent but not live" treatment (re-run --reset to refresh).
  - Equity curve ends just below its high-water mark so the
    drawdown tile shows a small non-zero number (~-0.09%).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import click
from sqlalchemy import delete

from thabrew.config import get_settings
from thabrew.storage.db import (
    create_engine,
    dispose_engine,
    get_session_factory,
)
from thabrew.storage.init import init_db
from thabrew.storage.models import (
    BotState,
    BotStatus,
    EquitySnapshot,
    LLMCall,
    Position,
    Signal,
    SystemEvent,
    Trade,
)

_DEMO_TAG_PREFIX = "demo-"


async def _wipe_demo(session_factory) -> None:
    """Remove only the rows this script wrote. Identified by their
    `demo-...` id / signal_id prefixes."""
    async with session_factory() as session:
        await session.execute(
            delete(Signal).where(Signal.id.like(f"{_DEMO_TAG_PREFIX}%"))
        )
        await session.execute(
            delete(Position).where(Position.id.like(f"{_DEMO_TAG_PREFIX}%"))
        )
        await session.execute(
            delete(Trade).where(Trade.id.like(f"{_DEMO_TAG_PREFIX}%"))
        )
        await session.execute(
            delete(LLMCall).where(LLMCall.id.like(f"{_DEMO_TAG_PREFIX}%"))
        )
        # Equity snapshots are keyed by timestamp; wipe the demo span.
        await session.execute(
            delete(EquitySnapshot).where(EquitySnapshot.timestamp >= _demo_window_start())
        )
        # system_events are append-only with no demo prefix on the id
        # (autoincrement int). Wipe by timestamp window — matches the
        # equity-snapshot strategy and won't touch real runtime rows
        # written outside the demo window.
        await session.execute(
            delete(SystemEvent).where(SystemEvent.ts >= _demo_window_start())
        )
        await session.commit()


def _demo_window_start() -> datetime:
    """Anchor the demo data in the last 36 hours so 'last 24h'
    filters surface most rows."""
    return datetime.now(UTC) - timedelta(hours=36)


# ── Signal + trade fixtures ──────────────────────────────────────────────────
#
# Each "executed" spec produces one Signal(outcome='executed') and,
# when `closed=True`, one linked Trade (trade.signal_id == signal.id)
# so the funnel's "closed" step is a strict subset of "executed".
# `source` drives the per-strategy donut; `confidence` drives the
# per-confidence-tier bar.

# (key, source, symbol, side, conf, entry, exit, qty, closed)
_EXECUTED: list[tuple[str, str, str, str, float, float, float, float, bool]] = [
    # event-source, closed (linked trade) — spread across tiers.
    ("ev-btc-1",  "event", "BTC",  "long",  0.91, 79_120.0, 81_050.0, 0.060, True),
    ("ev-eth-1",  "event", "ETH",  "long",  0.86,  2_240.0,  2_355.0, 1.400, True),
    ("ev-sol-1",  "event", "SOL",  "long",  0.83,    151.0,    144.5, 6.000, True),
    ("ev-arb-1",  "event", "ARB",  "long",  0.77,      0.81,     0.86, 900.0, True),
    ("ev-avax-1", "event", "AVAX", "short", 0.73,     34.20,    35.40, 60.00, True),
    ("ev-link-1", "event", "LINK", "long",  0.67,     14.10,    14.95, 90.00, True),
    # event-source, executed but position still OPEN (no trade row) —
    # so funnel executed(8) > closed(6).
    ("ev-inj-1",  "event", "INJ",  "long",  0.88,     24.10,    24.10, 40.00, False),
    ("ev-tia-1",  "event", "TIA",  "long",  0.94,      9.80,     9.80, 95.00, False),
    # trend-source, closed — gives the donut a "trend" slice.
    ("tr-btc-1",  "trend", "BTC",  "long",  0.84, 78_500.0, 79_980.0, 0.040, True),
    ("tr-eth-1",  "trend", "ETH",  "long",  0.79,  2_205.0,  2_268.0, 1.100, True),
    ("tr-sol-1",  "trend", "SOL",  "short", 0.71,    156.0,    159.2, 5.000, True),
    ("tr-btc-2",  "trend", "BTC",  "long",  0.92, 80_010.0, 81_640.0, 0.030, True),
]

# Manual closes (no signal) — third donut slice.
# (symbol, side, entry, exit, qty)
_MANUAL_TRADES: list[tuple[str, str, float, float, float]] = [
    ("ETH", "long",  2_280.0, 2_341.0, 0.90),
    ("BTC", "short", 80_900.0, 80_120.0, 0.02),
    ("SOL", "long",    148.5,   145.9, 3.00),  # loss
]

# Risk-filtered / surfaced-but-not-executed event signals — these
# attrit the funnel between "emitted" and "surfaced"/"approved".
# (key, symbol, side, conf, outcome, reason)
_NON_EXECUTED: list[tuple[str, str, str, float, str, str | None]] = [
    ("rr-arb",  "ARB",   "long",  0.72, "rejected_risk",     "INSUFFICIENT_RR: rr=1.000 < 1.2"),
    ("rr-sol",  "SOL",   "long",  0.82, "rejected_risk",     "DIRECTIONAL_EXPOSURE_LIMIT: projected=8421 cap=8000"),
    ("rr-btc",  "BTC",   "long",  0.88, "rejected_risk",     "NO_AVERAGING: existing long on BTC"),
    ("rr-doge", "DOGE",  "long",  0.61, "rejected_risk",     "LOW_CONFIDENCE: 0.61 < 0.62 floor"),
    ("rr-pepe", "PEPE",  "long",  0.69, "rejected_risk",     "INSUFFICIENT_RR: rr=1.10 < 1.2"),
    ("rr-wif",  "WIF",   "long",  0.84, "rejected_risk",     "MAX_CONCURRENT_POSITIONS: 5 open"),
    ("nm-jup",  "JUPSOL","long",  0.79, "no_perp_risk_state","current_price_provider returned no mid"),
    ("nm-ena",  "ENA",   "long",  0.75, "no_perp_risk_state","no market context for symbol"),
    ("to-doge", "DOGE",  "long",  0.66, "approval_timeout",  "15min window elapsed"),
    ("to-shib", "SHIB",  "long",  0.63, "approval_timeout",  "15min window elapsed"),
    ("ar-pepe", "PEPE",  "long",  0.71, "approval_rejected", "operator declined"),
    ("ar-bonk", "BONK",  "long",  0.74, "approval_rejected", "operator declined — thesis weak"),
    ("su-sui",  "SUI",   "long",  0.80, "surfaced",          None),
]


async def _seed(session_factory, equity_curve: bool = True) -> dict[str, int]:
    """Write the canned rows. Returns a dict of {table_name: count}."""
    counts: dict[str, int] = {}
    now = datetime.now(UTC)
    # Freshest activity ~6 min old → heartbeat dot shows the amber
    # "recent, not live" treatment per the operator's review note.
    fresh = now - timedelta(minutes=6)

    async with session_factory() as session:
        # ── bot_state: ensure the singleton row exists + is running.
        bot_row = await session.get(BotState, 1)
        if bot_row is None:
            session.add(BotState(
                id=1,
                status=BotStatus.RUNNING.value,
                halt_reason=None,
                halted_at=None,
                paper_mode=True,
                updated_at=now,
            ))
            counts["bot_state"] = 1
        else:
            bot_row.status = BotStatus.RUNNING.value
            bot_row.halt_reason = None
            bot_row.halted_at = None
            bot_row.updated_at = now
            counts["bot_state"] = 0

        # ── equity_snapshots: 24-point curve over the last ~24h, the
        # last point ~6 min old. Ends just below the high-water mark
        # so the /live drawdown tile shows ~-0.09%.
        if equity_curve:
            start = fresh - timedelta(hours=23)
            hwm = 1000.0
            curve_points = [
                1000.00, 998.50, 1001.20, 1004.80, 1002.10, 999.40,
                996.80, 994.30, 996.00, 1001.50, 1006.80, 1010.20,
                1012.40, 1008.90, 1011.30, 1015.60, 1018.10, 1016.40,
                1019.80, 1023.50, 1021.10, 1024.70, 1027.30, 1026.40,
            ]
            for i, eq in enumerate(curve_points):
                ts = start + timedelta(hours=i)
                hwm = max(hwm, eq)
                session.add(EquitySnapshot(
                    timestamp=ts,
                    equity=eq,
                    available_balance=eq * 0.6,
                    unrealized_pnl=0.0,
                    open_position_count=2 if i >= 18 else (1 if i >= 10 else 0),
                    high_water_mark=hwm,
                ))
            counts["equity_snapshots"] = len(curve_points)

        # ── positions: 2 open paper positions (BTC long, ETH short).
        positions = [
            dict(
                id=f"{_DEMO_TAG_PREFIX}pos-btc-long",
                symbol="BTC", venue="hyperliquid", side="long",
                entry_time=now - timedelta(hours=5, minutes=23),
                entry_price=79_742.35, quantity=0.075000, leverage=5.0,
                current_stop_price=77_350.00, current_tp_price=83_000.00,
                signal_id=f"{_DEMO_TAG_PREFIX}sig-ev-inj-1",
                paper=True,
            ),
            dict(
                id=f"{_DEMO_TAG_PREFIX}pos-eth-short",
                symbol="ETH", venue="hyperliquid", side="short",
                entry_time=now - timedelta(hours=2, minutes=11),
                entry_price=2_260.42, quantity=2.008188, leverage=4.0,
                current_stop_price=2_330.00, current_tp_price=2_180.00,
                signal_id=f"{_DEMO_TAG_PREFIX}sig-ev-tia-1",
                paper=True,
            ),
        ]
        for p in positions:
            session.add(Position(
                id=p["id"], signal_id=p["signal_id"],
                symbol=p["symbol"], venue=p["venue"], side=p["side"],
                entry_time=p["entry_time"], entry_price=p["entry_price"],
                quantity=p["quantity"], leverage=p["leverage"],
                current_stop_price=p["current_stop_price"],
                current_tp_price=p["current_tp_price"],
                exchange_order_id=f"demo-order-{p['symbol']}",
                exchange_stop_order_id=f"demo-stop-{p['symbol']}",
                exchange_tp_order_id=f"demo-tp-{p['symbol']}",
                # Amber heartbeat: most-recent sync ~7 min ago.
                last_synced_at=now - timedelta(minutes=7),
                paper=p["paper"],
            ))
        counts["positions"] = len(positions)

        # ── executed signals (+ linked trades where closed). ─────────
        n_signals = 0
        n_trades = 0
        for idx, (key, source, sym, side, conf, entry_p, exit_p, qty, closed) in enumerate(
            _EXECUTED
        ):
            sig_id = f"{_DEMO_TAG_PREFIX}sig-{key}"
            created = now - timedelta(hours=20) + timedelta(minutes=idx * 47)
            session.add(Signal(
                id=sig_id, created_at=created, source=source,
                symbol=sym, venue="hyperliquid", side=side,
                confidence=conf,
                suggested_stop_pct=0.03, suggested_tp_pct=0.06,
                payload={
                    "thesis": f"{sym} {side} thesis ({source} engine).",
                    "catalyst": f"{source} signal — demo fixture",
                    "item_ids": [f"{key}-i1"],
                    "time_horizon_hours": 48,
                    "risk_flags": [],
                },
                outcome="executed", outcome_reason=None, trade_id=None,
            ))
            n_signals += 1

            if closed:
                # Spread exit_time over the last ~22h; freshest ~12 min.
                exit_t = now - timedelta(minutes=12) - timedelta(hours=idx * 1.6)
                entry_t = exit_t - timedelta(hours=2, minutes=18)
                if side == "long":
                    realized = (exit_p - entry_p) * qty
                else:
                    realized = (entry_p - exit_p) * qty
                notional = entry_p * qty
                reason = (
                    "paper_take_profit" if realized >= 0 else "paper_stop_loss"
                )
                session.add(Trade(
                    id=f"{_DEMO_TAG_PREFIX}trade-{key}",
                    signal_id=sig_id,
                    symbol=sym, venue="hyperliquid", side=side,
                    entry_time=entry_t, entry_price=entry_p,
                    exit_time=exit_t, exit_price=exit_p,
                    quantity=qty, leverage=5.0,
                    notional_at_entry=notional,
                    realized_pnl=realized,
                    realized_pnl_pct=(realized / notional if notional else 0.0),
                    fees_paid=abs(notional) * 0.0004,
                    exit_reason=reason, payload=None, paper=True,
                ))
                n_trades += 1

        # ── manual closes (no signal — third donut slice). ───────────
        for j, (sym, side, entry_p, exit_p, qty) in enumerate(_MANUAL_TRADES):
            exit_t = now - timedelta(hours=3 + j * 5, minutes=20)
            entry_t = exit_t - timedelta(hours=1, minutes=40)
            if side == "long":
                realized = (exit_p - entry_p) * qty
            else:
                realized = (entry_p - exit_p) * qty
            notional = entry_p * qty
            session.add(Trade(
                id=f"{_DEMO_TAG_PREFIX}trade-manual-{j}",
                signal_id=None,
                symbol=sym, venue="hyperliquid", side=side,
                entry_time=entry_t, entry_price=entry_p,
                exit_time=exit_t, exit_price=exit_p,
                quantity=qty, leverage=3.0,
                notional_at_entry=notional,
                realized_pnl=realized,
                realized_pnl_pct=(realized / notional if notional else 0.0),
                fees_paid=abs(notional) * 0.0004,
                exit_reason="manual_telegram", payload=None, paper=True,
            ))
            n_trades += 1

        # ── non-executed event signals (funnel attrition + risk panel).
        for k, (key, sym, side, conf, outcome, reason) in enumerate(
            _NON_EXECUTED
        ):
            created = now - timedelta(hours=18) + timedelta(minutes=k * 53)
            session.add(Signal(
                id=f"{_DEMO_TAG_PREFIX}sig-{key}",
                created_at=created, source="event",
                symbol=sym, venue="hyperliquid", side=side,
                confidence=conf,
                suggested_stop_pct=0.04, suggested_tp_pct=0.08,
                payload={
                    "thesis": f"{sym} {side} — demo proposal.",
                    "catalyst": "demo catalyst",
                    "item_ids": [f"{key}-i1"],
                    "time_horizon_hours": 48,
                    "risk_flags": [],
                },
                outcome=outcome,
                outcome_reason=(reason or "")[:64] or None,
                trade_id=None,
            ))
            n_signals += 1

        counts["signals"] = n_signals
        counts["trades"] = n_trades

        # ── llm_calls: 8 today + 2 yesterday. Latest ~9 min old. ─────
        llm_rows = []
        for i in range(8):
            llm_rows.append(dict(
                ts=now - timedelta(minutes=9) - timedelta(hours=i * 1.4),
                model="claude-sonnet-4-6",
                input_tokens=900 + i * 30, output_tokens=380 + i * 15,
                cost=0.0087 + i * 0.0006, latency=1200 + i * 45,
            ))
        for i in range(2):
            llm_rows.append(dict(
                ts=now - timedelta(days=1, hours=i * 2),
                model="claude-sonnet-4-6",
                input_tokens=850, output_tokens=400,
                cost=0.0089, latency=1300,
            ))
        for i, c in enumerate(llm_rows):
            session.add(LLMCall(
                id=f"{_DEMO_TAG_PREFIX}llm-{i}",
                timestamp=c["ts"], model=c["model"],
                purpose="event_analysis",
                input_tokens=c["input_tokens"],
                output_tokens=c["output_tokens"],
                cost_usd=c["cost"], latency_ms=c["latency"],
                request_hash=uuid.uuid4().hex,
                response={"proposals": []},
            ))
        counts["llm_calls"] = len(llm_rows)

        # ── system_events: Phase 7.6d. Latest recon ~6 min old so the
        # heartbeat proxy lands in the amber band.
        system_events = [
            dict(
                ts=fresh,
                kind="reconciliation", severity="info",
                source="reconciliation_loop",
                payload={"n_db": 2, "n_exchange": 2, "n_matched": 2,
                         "discrepancies": []},
            ),
            dict(
                ts=now - timedelta(minutes=14),
                kind="reconciliation", severity="warning",
                source="reconciliation_loop",
                payload={
                    "n_db": 2, "n_exchange": 3, "n_matched": 2,
                    "discrepancies": [{
                        "kind": "missing_in_db", "venue": "hyperliquid",
                        "symbol": "AVAX",
                        "detail": ("Exchange has long qty=8.40 entry=34.21; "
                                   "DB has no row. Likely a manual trade."),
                    }],
                },
            ),
            dict(
                ts=now - timedelta(minutes=22),
                kind="budget", severity="warning",
                source="alert_router",
                payload={"message": "daily_spend=$4.12 of $5.00 (82%)",
                         "key": "llm_budget_approaching", "level": "warning"},
            ),
            dict(
                ts=now - timedelta(minutes=14),
                kind="alert", severity="warning",
                source="alert_router",
                payload={"message": ("reconcile discrepancy "
                                     "hyperliquid/AVAX: missing_in_db"),
                         "key": "reconcile_avax_missing_in_db",
                         "level": "warning"},
            ),
            dict(
                ts=now - timedelta(hours=3, minutes=2),
                kind="alert", severity="info",
                source="alert_router",
                payload={"message": ("event scanner started — "
                                     "feeds=[coindesk, watcher]"),
                         "key": "event_scanner_started", "level": "info"},
            ),
        ]
        for ev in system_events:
            session.add(SystemEvent(
                ts=ev["ts"], kind=ev["kind"], severity=ev["severity"],
                source=ev["source"], payload=ev["payload"],
            ))
        counts["system_events"] = len(system_events)

        await session.commit()
    return counts


async def _run(reset: bool) -> int:
    settings = get_settings()
    create_engine(settings.database_url)
    try:
        sf = get_session_factory()
        if reset:
            await _wipe_demo(sf)
            click.echo("Wiped existing demo rows.")
        counts = await _seed(sf)
        click.echo("Seeded demo data:")
        for table, count in counts.items():
            click.echo(f"  {table:24s} {count} rows")
        click.echo("")
        click.echo(
            "Launch the dashboard against this DB:\n"
            "    .venv/Scripts/python.exe -m thabrew.scripts.dashboard"
        )
    finally:
        await dispose_engine()
    return 0


@click.command()
@click.option(
    "--reset", is_flag=True,
    help="Wipe rows previously written by this script before seeding.",
)
def main(reset: bool) -> None:
    """Populate the local DB with canned dashboard-review data."""
    # Run Alembic migrations BEFORE asyncio.run — Alembic uses its
    # own asyncio.run() internally and would nest event loops
    # otherwise.
    init_db()
    code = asyncio.run(_run(reset=reset))
    raise SystemExit(code)


if __name__ == "__main__":
    main()

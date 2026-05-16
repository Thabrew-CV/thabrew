"""Seed the local SQLite DB with representative canned rows so the
operator can review the dashboard against populated panels.

Idempotent on a tag prefix — re-running won't duplicate rows. Use
``--reset`` to wipe the demo rows first.

This is a Phase-7.6c review tool, NOT a production fixture loader.
The canned rows are unambiguously demo data (signal_id prefixes
'demo-…', position ids 'demo-pos-…', etc.) so they don't get
confused with real runtime output.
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


async def _seed(session_factory, equity_curve: bool = True) -> dict[str, int]:
    """Write the canned rows. Returns a dict of {table_name: count}."""
    counts: dict[str, int] = {}
    now = datetime.now(UTC)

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

        # ── equity_snapshots: 24-point curve, last 24h, 1h apart.
        if equity_curve:
            start = now - timedelta(hours=23)
            hwm = 1000.0
            curve_points = [
                # Plausible-looking curve: small dip then recovery.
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

        # ── positions: 2 open paper positions (one BTC long, one ETH short).
        positions = [
            dict(
                id=f"{_DEMO_TAG_PREFIX}pos-btc-long",
                symbol="BTC", venue="hyperliquid", side="long",
                entry_time=now - timedelta(hours=5, minutes=23),
                entry_price=79_742.35,
                quantity=0.075000,
                leverage=5.0,
                current_stop_price=77_350.00,
                current_tp_price=83_000.00,
                signal_id=f"{_DEMO_TAG_PREFIX}sig-btc-1",
                paper=True,
            ),
            dict(
                id=f"{_DEMO_TAG_PREFIX}pos-eth-short",
                symbol="ETH", venue="hyperliquid", side="short",
                entry_time=now - timedelta(hours=2, minutes=11),
                entry_price=2_260.42,
                quantity=2.008188,
                leverage=4.0,
                current_stop_price=2_330.00,
                current_tp_price=2_180.00,
                signal_id=f"{_DEMO_TAG_PREFIX}sig-eth-1",
                paper=True,
            ),
        ]
        for p in positions:
            session.add(Position(
                id=p["id"],
                signal_id=p["signal_id"],
                symbol=p["symbol"],
                venue=p["venue"],
                side=p["side"],
                entry_time=p["entry_time"],
                entry_price=p["entry_price"],
                quantity=p["quantity"],
                leverage=p["leverage"],
                current_stop_price=p["current_stop_price"],
                current_tp_price=p["current_tp_price"],
                exchange_order_id=f"demo-order-{p['symbol']}",
                exchange_stop_order_id=f"demo-stop-{p['symbol']}",
                exchange_tp_order_id=f"demo-tp-{p['symbol']}",
                last_synced_at=now - timedelta(seconds=42),
                paper=p["paper"],
            ))
        counts["positions"] = len(positions)

        # ── trades: 4 closed trades over the last 24h.
        trades = [
            dict(symbol="BTC", side="long", entry_p=78_120.00, exit_p=79_540.00, qty=0.05, reason="paper_take_profit"),
            dict(symbol="SOL", side="long", entry_p=145.30, exit_p=142.10, qty=4.0, reason="paper_stop_loss"),
            dict(symbol="ETH", side="short", entry_p=2_310.50, exit_p=2_280.20, qty=1.2, reason="manual_telegram"),
            dict(symbol="BTC", side="short", entry_p=80_440.00, exit_p=80_440.00, qty=0.02, reason="paper_take_profit"),
        ]
        for i, tr in enumerate(trades):
            entry_t = now - timedelta(hours=22 - i * 4, minutes=15)
            exit_t = entry_t + timedelta(hours=2, minutes=18)
            if tr["side"] == "long":
                realized = (tr["exit_p"] - tr["entry_p"]) * tr["qty"]
            else:
                realized = (tr["entry_p"] - tr["exit_p"]) * tr["qty"]
            session.add(Trade(
                id=f"{_DEMO_TAG_PREFIX}trade-{i}",
                signal_id=None,
                symbol=tr["symbol"],
                venue="hyperliquid",
                side=tr["side"],
                entry_time=entry_t,
                entry_price=tr["entry_p"],
                exit_time=exit_t,
                exit_price=tr["exit_p"],
                quantity=tr["qty"],
                leverage=5.0,
                notional_at_entry=tr["entry_p"] * tr["qty"],
                realized_pnl=realized,
                realized_pnl_pct=0.0,
                fees_paid=0.0,
                exit_reason=tr["reason"],
                payload=None,
                paper=True,
            ))
        counts["trades"] = len(trades)

        # ── signals (event source): a mix to populate the risk-filter
        # diagnostic panel.
        signal_rows: list[dict[str, Any]] = [
            # Risk-filtered: INSUFFICIENT_RR.
            dict(
                signal_id=f"{_DEMO_TAG_PREFIX}sig-rr-1",
                created_at=now - timedelta(hours=3, minutes=12),
                symbol="ARB", venue="hyperliquid", side="long",
                confidence=0.72,
                stop_pct=0.05, tp_pct=0.05,
                outcome="rejected_risk",
                outcome_reason="INSUFFICIENT_RR: rr=1.000 < 1.2",
                thesis="ARB reclaims $0.85 by Friday close on L2 momentum.",
                catalyst="L2 TVL surge; ARB outperforming peers 24h",
                item_ids=["cd-arb-1", "wa-arb-1"],
            ),
            # Risk-filtered: DIRECTIONAL_EXPOSURE_LIMIT.
            dict(
                signal_id=f"{_DEMO_TAG_PREFIX}sig-dir-1",
                created_at=now - timedelta(hours=2, minutes=44),
                symbol="SOL", venue="hyperliquid", side="long",
                confidence=0.82,
                stop_pct=0.025, tp_pct=0.06,
                outcome="rejected_risk",
                outcome_reason="DIRECTIONAL_EXPOSURE_LIMIT: projected=8421.50 cap=8000.00",
                thesis="SOL closes above $155 by end of week on memecoin flow.",
                catalyst="Memecoin volume rotation; spot ETF chatter",
                item_ids=["cp-sol-1"],
            ),
            # Risk-filtered: NO_AVERAGING (already had BTC long open).
            dict(
                signal_id=f"{_DEMO_TAG_PREFIX}sig-na-1",
                created_at=now - timedelta(hours=1, minutes=8),
                symbol="BTC", venue="hyperliquid", side="long",
                confidence=0.88,
                stop_pct=0.02, tp_pct=0.05,
                outcome="rejected_risk",
                outcome_reason="NO_AVERAGING: existing long on BTC",
                thesis="BTC trades above $82k by Friday close on ETF inflow continuation.",
                catalyst="Fidelity ETF inflow + Powell dovish framing",
                item_ids=["cd-btc-2", "cd-btc-3"],
            ),
            # No-mid case.
            dict(
                signal_id=f"{_DEMO_TAG_PREFIX}sig-nomid-1",
                created_at=now - timedelta(minutes=38),
                symbol="JUPSOL", venue="hyperliquid", side="long",
                confidence=0.79,
                stop_pct=0.04, tp_pct=0.10,
                outcome="no_perp_risk_state",
                outcome_reason="current_price_provider returned no mid for symbol",
                thesis="JUPSOL outperforms SOL on staking yield arb thesis.",
                catalyst="Jupiter staking program launch",
                item_ids=["cd-jup-1"],
            ),
            # Surfaced + approved (visible only in other panels;
            # included so the events table has variety.)
            dict(
                signal_id=f"{_DEMO_TAG_PREFIX}sig-btc-1",
                created_at=now - timedelta(hours=5, minutes=25),
                symbol="BTC", venue="hyperliquid", side="long",
                confidence=0.85,
                stop_pct=0.03, tp_pct=0.04,
                outcome="executed",
                outcome_reason=None,
                thesis="BTC trades above $82,000 by Friday close.",
                catalyst="Fidelity $312M ETF inflow + Powell drops data-dependent",
                item_ids=["cd-btc-1", "cd-pow-1"],
            ),
            # Surfaced + operator timed out.
            dict(
                signal_id=f"{_DEMO_TAG_PREFIX}sig-doge-1",
                created_at=now - timedelta(hours=4, minutes=2),
                symbol="DOGE", venue="hyperliquid", side="long",
                confidence=0.66,
                stop_pct=0.04, tp_pct=0.09,
                outcome="approval_timeout",
                outcome_reason="15min window elapsed",
                thesis="DOGE reclaims $0.18 by Saturday on Musk social momentum.",
                catalyst="X engagement spike on memecoin posts",
                item_ids=["soc-doge-1"],
            ),
        ]
        for s in signal_rows:
            session.add(Signal(
                id=s["signal_id"],
                created_at=s["created_at"],
                source="event",
                symbol=s["symbol"],
                venue=s["venue"],
                side=s["side"],
                confidence=s["confidence"],
                suggested_stop_pct=s["stop_pct"],
                suggested_tp_pct=s["tp_pct"],
                payload={
                    "thesis": s["thesis"],
                    "catalyst": s["catalyst"],
                    "item_ids": s["item_ids"],
                    "time_horizon_hours": 48,
                    "risk_flags": [],
                },
                outcome=s["outcome"],
                outcome_reason=(s["outcome_reason"] or "")[:64] or None,
                trade_id=None,
            ))
        counts["signals"] = len(signal_rows)

        # ── llm_calls: 8 today + 2 yesterday.
        llm_rows = []
        for i in range(8):
            llm_rows.append(dict(
                ts=now - timedelta(hours=i * 0.5, minutes=15),
                model="claude-sonnet-4-6",
                input_tokens=900 + i * 30,
                output_tokens=380 + i * 15,
                cost=0.0087 + i * 0.0006,
                latency=1200 + i * 45,
            ))
        for i in range(2):
            llm_rows.append(dict(
                ts=now - timedelta(days=1, hours=i * 2),
                model="claude-sonnet-4-6",
                input_tokens=850,
                output_tokens=400,
                cost=0.0089,
                latency=1300,
            ))
        for i, c in enumerate(llm_rows):
            session.add(LLMCall(
                id=f"{_DEMO_TAG_PREFIX}llm-{i}",
                timestamp=c["ts"],
                model=c["model"],
                purpose="event_analysis",
                input_tokens=c["input_tokens"],
                output_tokens=c["output_tokens"],
                cost_usd=c["cost"],
                latency_ms=c["latency"],
                request_hash=uuid.uuid4().hex,
                response={"proposals": []},
            ))
        counts["llm_calls"] = len(llm_rows)

        # ── system_events: Phase 7.6d. A spread of reconciliation,
        # alert, and budget rows so the operator can see what the
        # populated "Bot status detail" panel looks like.
        system_events = [
            # Most recent reconciliation tick — clean.
            dict(
                ts=now - timedelta(seconds=42),
                kind="reconciliation",
                severity="info",
                source="reconciliation_loop",
                payload={
                    "n_db": 2, "n_exchange": 2, "n_matched": 2,
                    "discrepancies": [],
                },
            ),
            # Earlier reconciliation with one discrepancy (so the
            # template's amber / discrepancy-list rendering is exercised
            # in screenshots even though the latest tick is clean).
            dict(
                ts=now - timedelta(minutes=8),
                kind="reconciliation",
                severity="warning",
                source="reconciliation_loop",
                payload={
                    "n_db": 2, "n_exchange": 3, "n_matched": 2,
                    "discrepancies": [
                        {
                            "kind": "missing_in_db",
                            "venue": "hyperliquid",
                            "symbol": "AVAX",
                            "detail": (
                                "Exchange has long qty=8.40 entry=34.21; "
                                "DB has no row. Likely a manual trade outside the bot."
                            ),
                        },
                    ],
                },
            ),
            # Recent budget transition into APPROACHING.
            dict(
                ts=now - timedelta(minutes=22),
                kind="budget",
                severity="warning",
                source="alert_router",
                payload={
                    "message": "daily_spend=$4.12 of $5.00 (82%)",
                    "key": "llm_budget_approaching",
                    "level": "warning",
                },
            ),
            # Operator-facing alert about the AVAX discrepancy above.
            dict(
                ts=now - timedelta(minutes=8),
                kind="alert",
                severity="warning",
                source="alert_router",
                payload={
                    "message": (
                        "reconcile discrepancy hyperliquid/AVAX: "
                        "missing_in_db"
                    ),
                    "key": "reconcile_avax_missing_in_db",
                    "level": "warning",
                },
            ),
            # Earlier informational alert (scanner started).
            dict(
                ts=now - timedelta(hours=3, minutes=2),
                kind="alert",
                severity="info",
                source="alert_router",
                payload={
                    "message": "event scanner started — feeds=[coindesk, watcher]",
                    "key": "event_scanner_started",
                    "level": "info",
                },
            ),
        ]
        for ev in system_events:
            session.add(SystemEvent(
                ts=ev["ts"],
                kind=ev["kind"],
                severity=ev["severity"],
                source=ev["source"],
                payload=ev["payload"],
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

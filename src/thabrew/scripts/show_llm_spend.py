"""Ad-hoc LLM spend monitor.

Prints today's UTC spend, the current budget band, and the last N
``llm_calls`` rows. Useful during the Phase-7 dry-run and during
Phase-8's longer paper-trade window — gives the operator a one-shot
sanity check without spinning up the dashboard.

Usage::

    .venv/Scripts/python.exe -m thabrew.scripts.show_llm_spend
    .venv/Scripts/python.exe -m thabrew.scripts.show_llm_spend --tail 25

The script is read-only — no LLM calls are made, no DB writes happen.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import click
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.config import get_settings
from thabrew.llm.client import BudgetState
from thabrew.storage.db import create_engine, dispose_engine, session_scope
from thabrew.storage.init import init_db
from thabrew.storage.models import LLMCall


def _classify(
    spent: float,
    *,
    daily_budget: float,
    alert_pct: float,
    halt_multiplier: float,
) -> BudgetState:
    """Mirrors `LLMClient._classify`. Kept inline rather than imported
    so this script is decoupled from the live client construction
    (no api-key required to inspect spend)."""
    halt_cap = daily_budget * halt_multiplier
    alert_cap = daily_budget * alert_pct
    if spent >= halt_cap:
        return BudgetState.HALTED
    if spent >= daily_budget:
        return BudgetState.OVER
    if spent >= alert_cap:
        return BudgetState.APPROACHING
    return BudgetState.HEALTHY


async def _daily_spend(
    session_factory: async_sessionmaker[AsyncSession], at: datetime,
) -> float:
    """Sum cost_usd for the UTC day of `at`."""
    day_start = at.replace(hour=0, minute=0, second=0, microsecond=0)
    next_day = day_start + timedelta(days=1)
    async with session_factory() as session:
        q = select(func.coalesce(func.sum(LLMCall.cost_usd), 0.0)).where(
            LLMCall.timestamp >= day_start,
            LLMCall.timestamp < next_day,
        )
        result = await session.execute(q)
        return float(result.scalar_one() or 0.0)


async def _recent_calls(
    session_factory: async_sessionmaker[AsyncSession], n: int,
) -> list[LLMCall]:
    async with session_factory() as session:
        q = (
            select(LLMCall)
            .order_by(desc(LLMCall.timestamp))
            .limit(n)
        )
        result = await session.execute(q)
        return list(result.scalars().all())


def _format_band(state: BudgetState) -> str:
    """Human-readable band label with a leading marker. ASCII only so
    the output renders on Windows cp1252 consoles without forcing
    PYTHONIOENCODING=utf-8."""
    return {
        BudgetState.HEALTHY: "[OK] HEALTHY",
        BudgetState.APPROACHING: "[WARN] APPROACHING",
        BudgetState.OVER: "[WARN] OVER (using fallback model)",
        BudgetState.HALTED: "[HALT] HALTED (scanner paused until UTC midnight)",
    }[state]


def _format_calls_table(calls: list[LLMCall]) -> str:
    if not calls:
        return "(no calls)"
    headers = ("timestamp", "model", "cost", "purpose", "in", "out", "ms")
    rows: list[tuple[str, ...]] = []
    for c in calls:
        rows.append((
            c.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
            c.model,
            f"${c.cost_usd:.6f}",
            c.purpose,
            str(c.input_tokens),
            str(c.output_tokens),
            str(c.latency_ms),
        ))
    # Width-compute columns.
    cols = list(zip(headers, *rows, strict=False))
    widths = [max(len(str(cell)) for cell in col) for col in cols]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    lines = [fmt.format(*headers)]
    lines.append("  ".join("-" * w for w in widths))
    for r in rows:
        lines.append(fmt.format(*r))
    return "\n".join(lines)


async def _run(*, tail: int) -> int:
    settings = get_settings()
    now = datetime.now(UTC)
    create_engine(settings.database_url)
    try:
        # session_scope is a context manager wrapper; the SQLAlchemy
        # async_sessionmaker is reachable via the module's _session_factory.
        from thabrew.storage.db import get_session_factory
        sf = get_session_factory()
        spent = await _daily_spend(sf, now)
        calls = await _recent_calls(sf, tail)
    finally:
        await dispose_engine()

    band = _classify(
        spent,
        daily_budget=settings.anthropic_daily_budget_usd,
        alert_pct=settings.llm_alert_threshold_pct,
        halt_multiplier=settings.llm_halt_threshold_multiplier,
    )
    cap = settings.anthropic_daily_budget_usd
    alert_at = cap * settings.llm_alert_threshold_pct
    halt_at = cap * settings.llm_halt_threshold_multiplier
    pct_of_cap = (spent / cap * 100.0) if cap > 0 else 0.0

    click.echo(f"LLM spend ({now.date().isoformat()} UTC)")
    click.echo("=" * 60)
    click.echo(f"  spent today : ${spent:.6f} ({pct_of_cap:.1f}% of cap)")
    click.echo(f"  daily cap   : ${cap:.2f}")
    click.echo(f"  alert at    : ${alert_at:.2f}")
    click.echo(f"  over at     : ${cap:.2f}  (falls back to {settings.llm_fallback_model})")
    click.echo(f"  halt at     : ${halt_at:.2f}")
    click.echo(f"  current band: {_format_band(band)}")
    click.echo("")
    click.echo(f"Last {tail} call(s):")
    click.echo("-" * 60)
    click.echo(_format_calls_table(calls))

    # Useful return codes for cron / piped consumers:
    #   0 = HEALTHY / APPROACHING / no calls
    #   1 = OVER
    #   2 = HALTED
    if band == BudgetState.HALTED:
        return 2
    if band == BudgetState.OVER:
        return 1
    return 0


@click.command()
@click.option(
    "--tail",
    type=click.IntRange(1, 500),
    default=10,
    show_default=True,
    help="Number of recent LLMCall rows to print.",
)
def main(tail: int) -> None:
    """Print today's LLM spend, the current budget band, and recent calls."""
    init_db()
    code = asyncio.run(_run(tail=tail))
    raise SystemExit(code)


if __name__ == "__main__":
    main()


# Silence unused-import for session_scope; it's exported by the module
# but only used transitively via get_session_factory().
_ = session_scope

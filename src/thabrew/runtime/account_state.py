"""AccountState builder — Phase 5.

The risk manager (docs/03-risk-rules.md) consumes a frozen
`AccountState` snapshot via `evaluate_perp_order(proposed, account)`.
That snapshot has to be assembled from three places:

  1. The exchange client(s) — equity, current positions.
  2. The DB — bot_state.status, equity_snapshots (HWM + day-open),
     cooldown_until_by_symbol derived from recent paper trades.
  3. Market context — 24h + last-hour volume for the proposed symbol,
     pulled fresh from the data layer at signal time.

In paper mode, (1) comes from the PaperClient's synthesised balance;
(2) and (3) are identical to live.

This module is intentionally narrow: one function, fully testable, no
runtime dependencies.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.execution.protocol import ExchangeClient
from thabrew.storage.models import (
    BotState,
    BotStatus,
    EquitySnapshot,
    Trade,
    UniverseSnapshot,
)
from thabrew.storage.schemas import (
    AccountState,
    OpenPositionView,
)

_log = logging.getLogger(__name__)


# Default cooldown — overridden per-strategy by RiskConfig at evaluate time.
_DEFAULT_COOLDOWN_HOURS = 6.0


async def build_account_state(
    *,
    client: ExchangeClient,
    session_factory: async_sessionmaker[AsyncSession],
    market_24h_volume_usd: float,
    market_last_hour_volume_usd: float,
    exchange_min_notional_usd: float = 10.0,
    cooldown_hours: float = _DEFAULT_COOLDOWN_HOURS,
    paper: bool = False,
    now: datetime | None = None,
) -> AccountState:
    """Assemble the AccountState snapshot the risk manager evaluates against.

    Args:
        client: ExchangeClient providing equity + positions. In paper mode
            this is the PaperClient; in live, the real venue client.
        session_factory: async session factory for DB reads.
        market_24h_volume_usd: 24h USD volume for the *proposed* symbol.
            The caller supplies this because the risk manager evaluates one
            proposal at a time and the market context is proposal-specific.
        market_last_hour_volume_usd: last-hour USD volume for same.
        exchange_min_notional_usd: venue minimum notional for the symbol.
        cooldown_hours: window after a close before re-entry is permitted
            on the same symbol. The RiskConfig overrides this per-strategy
            but we pre-populate the dict here so the manager can look up
            without re-querying.
        paper: when True, reads paper Trade rows for cooldown computation;
            when False, reads live trades. Keeps the two universes separate.
        now: deterministic clock injection for tests.
    """
    t = now or datetime.now(UTC)

    # ── 1. Account-level state from the client and DB ──────────────────────
    balance = await client.get_balance()
    equity = balance.equity
    if equity <= 0:
        # Risk manager refuses equity<=0 via Pydantic; nudge to a strictly
        # positive floor so the snapshot is valid. The drawdown orchestrator
        # will halt before this realistically.
        equity = 1e-6

    exchange_positions = await client.get_positions()
    open_positions: list[OpenPositionView] = []
    for ep in exchange_positions:
        open_positions.append(
            OpenPositionView(
                symbol=ep.symbol,
                venue=ep.venue,
                side=ep.side,
                quantity=max(ep.quantity, 1e-9),
                entry_price=max(ep.entry_price, 1e-9),
            )
        )

    # ── 2. HWM + day-starting equity from equity_snapshots ─────────────────
    async with session_factory() as session:
        # HWM = max(equity) across all snapshots; fall back to current equity
        # if the table is empty.
        latest_q = (
            select(EquitySnapshot)
            .order_by(desc(EquitySnapshot.timestamp))
            .limit(1)
        )
        latest = (await session.execute(latest_q)).scalar_one_or_none()
        hwm = max(latest.high_water_mark, equity) if latest else equity

        # Day-starting equity: equity snapshot closest to start-of-UTC-today.
        day_start = t.replace(hour=0, minute=0, second=0, microsecond=0)
        day_q = (
            select(EquitySnapshot)
            .where(EquitySnapshot.timestamp <= day_start)
            .order_by(desc(EquitySnapshot.timestamp))
            .limit(1)
        )
        day_row = (await session.execute(day_q)).scalar_one_or_none()
        daily_starting_equity = day_row.equity if day_row is not None else equity

        # ── 3. Bot status ──────────────────────────────────────────────────
        bs = await session.get(BotState, 1)
        bot_status = bs.status if bs is not None else BotStatus.RUNNING.value
        # Risk manager only accepts the documented values; coerce unknowns
        # to "halted_manual" so an unexpected DB value fails closed.
        if bot_status not in {
            BotStatus.RUNNING.value,
            BotStatus.HALTED_DRAWDOWN.value,
            BotStatus.HALTED_DAILY_LOSS.value,
            BotStatus.HALTED_MANUAL.value,
        }:
            _log.warning(
                "bot_state_unknown_status status=%r treating_as=halted_manual",
                bot_status,
            )
            bot_status = BotStatus.HALTED_MANUAL.value

        # ── 4. Cooldown map ────────────────────────────────────────────────
        cooldown_window = timedelta(hours=cooldown_hours)
        cooldown_q = (
            select(Trade)
            .where(Trade.paper.is_(paper))
            .where(Trade.exit_time >= t - cooldown_window)
        )
        recent_trades = list(
            (await session.execute(cooldown_q)).scalars().all()
        )

    cooldown_until_by_symbol: dict[str, datetime] = {}
    for tr in recent_trades:
        cooldown_end = tr.exit_time + cooldown_window
        existing = cooldown_until_by_symbol.get(tr.symbol)
        if existing is None or cooldown_end > existing:
            cooldown_until_by_symbol[tr.symbol] = cooldown_end

    # ── Final assembly ─────────────────────────────────────────────────────
    snap = AccountState(
        equity=equity,
        high_water_mark=hwm if hwm > 0 else equity,
        daily_starting_equity=(
            daily_starting_equity if daily_starting_equity > 0 else equity
        ),
        bot_status=bot_status,  # type: ignore[arg-type]
        open_positions=open_positions,
        cooldown_until_by_symbol=cooldown_until_by_symbol,
        market_24h_volume_usd=market_24h_volume_usd,
        market_last_hour_volume_usd=market_last_hour_volume_usd,
        exchange_min_notional_usd=exchange_min_notional_usd,
    )
    _log.debug(
        "account_state_built equity=%.4f hwm=%.4f day_start=%.4f open=%d status=%s",
        snap.equity, snap.high_water_mark, snap.daily_starting_equity,
        len(snap.open_positions), snap.bot_status,
    )
    return snap


# ────────────────────────────────────────────────────────────────────────────
# Universe-snapshot helper (shared between TradeLoop + EventScanner)
# ────────────────────────────────────────────────────────────────────────────


async def load_volume_context(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    venue: str,
    symbol: str,
) -> tuple[float, float]:
    """Resolve 24h + last-hour USD volume for ``(venue, symbol)`` from
    the most recent ``universe_snapshots`` row.

    Returns ``(0.0, 0.0)`` when no snapshot exists; the risk manager
    then rejects with ``INSUFFICIENT_LIQUIDITY`` — the safe default.

    Phase 7 step 7+ may wire a finer-grained source (per-minute
    ticker). For now last-hour is approximated as 24h / 24, which is
    the same approximation ``TradeLoop._load_volume_context`` uses.
    """
    async with session_factory() as session:
        q = (
            select(UniverseSnapshot)
            .where(UniverseSnapshot.venue == venue)
            .where(UniverseSnapshot.symbol == symbol)
            .order_by(desc(UniverseSnapshot.snapshot_at))
            .limit(1)
        )
        snap = (await session.execute(q)).scalar_one_or_none()
    if snap is None:
        return 0.0, 0.0
    vol_24h = float(snap.volume_24h_usd or 0.0)
    return vol_24h, vol_24h / 24.0


__all__ = ["build_account_state", "load_volume_context"]

"""Paper exchange client — Phase 5.

A drop-in ExchangeClient implementation that simulates fills against the
live Hyperliquid mid-price feed plus a configurable slippage parameter.
No orders ever leave the process; all state is in-memory plus DB-backed
Position rows tagged `paper=True`.

Design notes:

  * **Venue label.** Reports `venue="hyperliquid"` for protocol compliance
    (the OrderResult/Position schemas restrict to {hyperliquid, bybit}).
    Distinction from live is via the `paper` column on Position/Trade.

  * **Fill model.** Market entries fill at `mid * (1 + slippage_bps/10_000)`
    for longs and `mid * (1 - slippage_bps/10_000)` for shorts. The
    slippage parameter is the same one used in the backtest engine so
    paper P&L is directly comparable to expected live P&L.

  * **Bracket triggers.** The client itself does not poll. A separate
    `PaperBracketWatcher` (in `runtime/paper_bracket_watcher.py`) polls
    mids and, when a position's stop or TP is breached, calls
    `OrderManager.force_close(symbol, reason)` — which in turn calls
    `client.close_position(symbol)` on this client. That keeps DB writes
    centralised in the OrderManager.

  * **Restart resilience.** Construct with `rehydrate_from_db=True` to
    repopulate in-memory positions from the `positions` table where
    `paper=True`. The watcher will then pick up bracket-monitoring on
    the next tick.

  * **Equity tracking.** Maintains starting equity + realized P&L from
    closed paper trades + unrealized P&L on currently-open positions.
    `get_balance()` returns this synthesised view so the risk manager
    and dashboards have a consistent reading.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.storage.models import Position, Trade
from thabrew.storage.schemas import (
    Balance,
    ExchangePosition,
    OrderPlacementError,
    OrderResult,
)

_log = logging.getLogger(__name__)


# ────────────────────────────────────────────────────────────────────────────
# Mid-price provider — duck-typed so tests can pass a stub.
# ────────────────────────────────────────────────────────────────────────────


class MidPriceProvider:
    """Anything with `async fetch_mid_prices(symbols) -> dict[str, float]`.

    The HyperliquidReadClient satisfies this naturally in production. Tests
    can pass an in-memory stub.
    """

    async def fetch_mid_prices(
        self, symbols: list[str] | None = None
    ) -> dict[str, float]:  # pragma: no cover - protocol-shape only
        raise NotImplementedError


# ────────────────────────────────────────────────────────────────────────────
# Internal state.
# ────────────────────────────────────────────────────────────────────────────


@dataclass
class _PaperPosition:
    """In-memory mirror of a paper Position row. Used for bracket checks."""

    symbol: str
    side: Literal["long", "short"]
    quantity: float
    entry_price: float
    leverage: float
    stop_price: float
    tp_price: float
    entry_order_id: str
    stop_order_id: str
    tp_order_id: str
    signal_id: str | None
    position_id: str  # FK back to positions.id


@dataclass
class _ClosedPnL:
    """Running totals of realized P&L from paper trades in this run."""

    realized: float = 0.0
    trades: int = 0


# ────────────────────────────────────────────────────────────────────────────
# PaperClient.
# ────────────────────────────────────────────────────────────────────────────


class PaperClient:
    """In-process paper trading venue."""

    venue: str = "hyperliquid"

    def __init__(
        self,
        *,
        mid_provider: MidPriceProvider,
        session_factory: async_sessionmaker[AsyncSession] | Callable[[], Any],
        starting_equity_usd: float,
        slippage_bps: float,
    ) -> None:
        if starting_equity_usd <= 0:
            raise ValueError("starting_equity_usd must be > 0")
        if slippage_bps < 0:
            raise ValueError("slippage_bps must be >= 0")
        self._mid_provider = mid_provider
        self._session_factory = session_factory
        self._starting_equity = starting_equity_usd
        self._slippage = slippage_bps / 10_000.0  # to fractional
        self._positions: dict[str, _PaperPosition] = {}
        self._pnl = _ClosedPnL()
        self._lock = asyncio.Lock()

    # ── Lifecycle ──────────────────────────────────────────────────────────

    async def rehydrate_from_db(self) -> None:
        """Repopulate in-memory positions from `positions` where paper=True.

        Idempotent; clears existing in-memory state first. Also seeds
        realized P&L from existing paper Trade rows so equity persists
        across restarts.
        """
        async with self._lock:
            self._positions.clear()
            self._pnl = _ClosedPnL()
            async with self._session_factory() as session:
                # Open positions.
                q_pos = select(Position).where(Position.paper.is_(True))
                rows: list[Position] = list(
                    (await session.execute(q_pos)).scalars().all()
                )
                for r in rows:
                    side: Literal["long", "short"] = (
                        "long" if r.side == "long" else "short"
                    )
                    self._positions[r.symbol] = _PaperPosition(
                        symbol=r.symbol,
                        side=side,
                        quantity=r.quantity,
                        entry_price=r.entry_price,
                        leverage=r.leverage,
                        stop_price=r.current_stop_price,
                        tp_price=r.current_tp_price,
                        entry_order_id=r.exchange_order_id or "paper-rehydrated",
                        stop_order_id=r.exchange_stop_order_id or "paper-rehydrated-sl",
                        tp_order_id=r.exchange_tp_order_id or "paper-rehydrated-tp",
                        signal_id=r.signal_id,
                        position_id=r.id,
                    )
                # Realized P&L from prior paper trades.
                q_trade = select(Trade).where(Trade.paper.is_(True))
                trades = list((await session.execute(q_trade)).scalars().all())
                self._pnl.realized = sum(t.realized_pnl for t in trades)
                self._pnl.trades = len(trades)
        _log.info(
            "paper_client_rehydrated open=%d realized=%.4f trades=%d",
            len(self._positions), self._pnl.realized, self._pnl.trades,
        )

    # ── Account / state ────────────────────────────────────────────────────

    async def get_balance(self) -> Balance:
        """Synthesise a Balance reading from starting capital, realized P&L,
        and current unrealized P&L on open paper positions.
        """
        unrealized = await self._compute_unrealized_pnl()
        equity = self._starting_equity + self._pnl.realized + unrealized
        # We don't track used margin precisely in paper mode; approximate it
        # as the sum of (notional / leverage) for open positions, which is
        # what real margin would look like.
        used = 0.0
        for p in self._positions.values():
            if p.leverage > 0:
                used += (p.quantity * p.entry_price) / p.leverage
        available = max(equity - used, 0.0)
        return Balance(
            venue="hyperliquid",
            equity=max(equity, 0.0),
            available=available,
            used_margin=used,
        )

    async def get_positions(self) -> list[ExchangePosition]:
        mids = await self._safe_fetch_mids(list(self._positions.keys()))
        out: list[ExchangePosition] = []
        for p in self._positions.values():
            mid = mids.get(p.symbol, p.entry_price)
            unreal = (
                (mid - p.entry_price) * p.quantity
                if p.side == "long"
                else (p.entry_price - mid) * p.quantity
            )
            out.append(
                ExchangePosition(
                    venue="hyperliquid",
                    symbol=p.symbol,
                    side=p.side,
                    quantity=p.quantity,
                    entry_price=p.entry_price,
                    unrealized_pnl=unreal,
                    leverage=p.leverage,
                )
            )
        return out

    # ── Trading ────────────────────────────────────────────────────────────

    async def place_market_with_brackets(
        self,
        *,
        symbol: str,
        side: str,
        quantity: float,
        leverage: float,
        stop_price: float,
        tp_price: float,
        client_order_id: str,
    ) -> OrderResult:
        if side not in ("long", "short"):
            raise OrderPlacementError(
                f"invalid side {side!r}",
                kind="entry_rejected", venue=self.venue, symbol=symbol,
            )
        if quantity <= 0:
            raise OrderPlacementError(
                "quantity must be > 0",
                kind="entry_rejected", venue=self.venue, symbol=symbol,
            )

        async with self._lock:
            if symbol in self._positions:
                # Same-symbol same-direction would be a no-averaging breach
                # from the risk manager already. If it slipped past, refuse.
                raise OrderPlacementError(
                    f"paper position already open on {symbol}",
                    kind="entry_rejected", venue=self.venue, symbol=symbol,
                )

            mids = await self._safe_fetch_mids([symbol])
            mid = mids.get(symbol)
            if mid is None or mid <= 0:
                raise OrderPlacementError(
                    f"no mid price available for {symbol}",
                    kind="transient", venue=self.venue, symbol=symbol,
                )

            # Apply slippage in the unfavourable direction.
            if side == "long":
                fill_price = mid * (1.0 + self._slippage)
            else:
                fill_price = mid * (1.0 - self._slippage)
            if fill_price <= 0:
                raise OrderPlacementError(
                    f"computed non-positive fill_price={fill_price} mid={mid}",
                    kind="entry_rejected", venue=self.venue, symbol=symbol,
                )

            side_lit: Literal["long", "short"] = (
                "long" if side == "long" else "short"
            )
            entry_id = f"paper-entry-{client_order_id}"
            stop_id = f"paper-sl-{client_order_id}"
            tp_id = f"paper-tp-{client_order_id}"

            # The Position id is generated by the OrderManager when it writes
            # the row; we don't have it yet here. The watcher resolves the
            # position_id back from the DB by (symbol, paper=True) on first
            # need, so seed with the client_order_id for diagnostics.
            self._positions[symbol] = _PaperPosition(
                symbol=symbol,
                side=side_lit,
                quantity=quantity,
                entry_price=fill_price,
                leverage=leverage,
                stop_price=stop_price,
                tp_price=tp_price,
                entry_order_id=entry_id,
                stop_order_id=stop_id,
                tp_order_id=tp_id,
                signal_id=None,
                position_id="(pending-orm-write)",
            )

            _log.info(
                "paper_placed symbol=%s side=%s qty=%.6f fill=%.6f stop=%.6f tp=%.6f",
                symbol, side, quantity, fill_price, stop_price, tp_price,
            )
            return OrderResult(
                venue="hyperliquid",
                symbol=symbol,
                side=side_lit,
                entry_order_id=entry_id,
                stop_order_id=stop_id,
                tp_order_id=tp_id,
                filled_quantity=quantity,
                avg_fill_price=fill_price,
                leverage=leverage if leverage > 0 else 1.0,
                raw={"paper": True, "mid": mid, "slippage": self._slippage},
            )

    async def cancel_order(
        self, order_id: str, *, symbol: str | None = None
    ) -> None:
        # Paper bracket orders are virtual — cancellation is a no-op from
        # the protocol's perspective. Real clients never raise on
        # cancel-already-filled; we do the same.
        _log.debug("paper_cancel_order id=%s symbol=%s noop", order_id, symbol)
        return None

    async def close_position(self, symbol: str) -> OrderResult:
        """Flatten the paper position at current mid +/- slippage.

        Called by the OrderManager's `force_close` path and by the
        PaperBracketWatcher when a stop/TP triggers. The OrderManager
        owns the DB writes (Trade row + Position delete); this method
        only computes the fill, updates internal P&L accumulators, and
        drops the in-memory entry.
        """
        async with self._lock:
            pos = self._positions.get(symbol)
            if pos is None:
                raise OrderPlacementError(
                    f"no paper position on {symbol} to close",
                    kind="entry_rejected", venue=self.venue, symbol=symbol,
                )
            mids = await self._safe_fetch_mids([symbol])
            mid = mids.get(symbol)
            if mid is None or mid <= 0:
                raise OrderPlacementError(
                    f"no mid price available to close {symbol}",
                    kind="transient", venue=self.venue, symbol=symbol,
                )
            # Closing a long sells: cross the spread the unfavourable way.
            if pos.side == "long":
                fill_price = mid * (1.0 - self._slippage)
                realized = (fill_price - pos.entry_price) * pos.quantity
            else:
                fill_price = mid * (1.0 + self._slippage)
                realized = (pos.entry_price - fill_price) * pos.quantity

            self._pnl.realized += realized
            self._pnl.trades += 1
            del self._positions[symbol]

            _log.info(
                "paper_closed symbol=%s side=%s exit=%.6f realized=%.4f total_realized=%.4f",
                symbol, pos.side, fill_price, realized, self._pnl.realized,
            )
            return OrderResult(
                venue="hyperliquid",
                symbol=symbol,
                side=pos.side,
                entry_order_id=f"paper-close-{uuid.uuid4()}",
                stop_order_id=None,
                tp_order_id=None,
                filled_quantity=pos.quantity,
                avg_fill_price=fill_price,
                leverage=pos.leverage if pos.leverage > 0 else 1.0,
                raw={"paper": True, "mid": mid, "realized": realized},
            )

    async def get_last_close(self, symbol: str):
        """Paper has no venue fill-history to reconstruct from — and paper
        closes are already journaled by the PaperBracketWatcher, so the
        reconciler never needs to back-fill one here. Returns None."""
        return None

    # ── Streams (no-op for paper) ──────────────────────────────────────────

    async def stream_user_events(self) -> AsyncIterator[dict[str, Any]]:
        """Paper has no user-event stream — there is no exchange. The
        PaperBracketWatcher fulfills the same role: it polls mids and
        decides when brackets fire, then dispatches force_close through
        the OrderManager. Yield nothing; never returns."""
        if False:  # pragma: no cover - this is a generator stub
            yield {}
        # Idle forever — TaskGroup will cancel us on shutdown.
        await asyncio.Event().wait()

    # ── Phase-5-specific helpers (not part of ExchangeClient protocol) ─────

    def snapshot_positions(self) -> list[_PaperPosition]:
        """In-memory copy of currently-open paper positions. Used by the
        bracket watcher."""
        return list(self._positions.values())

    def realized_pnl(self) -> float:
        return self._pnl.realized

    # ── Internal ───────────────────────────────────────────────────────────

    async def _safe_fetch_mids(self, symbols: list[str]) -> dict[str, float]:
        if not symbols:
            return {}
        try:
            return await self._mid_provider.fetch_mid_prices(symbols)
        except Exception as exc:
            _log.warning("paper_mid_fetch_failed symbols=%s err=%s", symbols, exc)
            return {}

    async def _compute_unrealized_pnl(self) -> float:
        if not self._positions:
            return 0.0
        mids = await self._safe_fetch_mids(list(self._positions.keys()))
        total = 0.0
        for p in self._positions.values():
            mid = mids.get(p.symbol, p.entry_price)
            if p.side == "long":
                total += (mid - p.entry_price) * p.quantity
            else:
                total += (p.entry_price - mid) * p.quantity
        return total


__all__ = ["MidPriceProvider", "PaperClient"]


# Silence unused-import warnings on `field` and `Position`/`Trade` re-exports.
_ = field

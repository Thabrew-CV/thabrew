"""Order manager — bridges risk-approved orders to the execution layer.

Responsibilities:
  1. Idempotency. Re-placing the same signal does not result in a second
     position. We check `positions.signal_id` before placing.
  2. Deterministic client_order_id derived from the signal id, so a retry
     after a transient network failure can be deduped by the venue too.
  3. Call `client.place_market_with_brackets()` and translate the result
     into a `positions` row.
  4. On `OrderPlacementError(kind="stop_attachment_failed")`, the client
     has already flattened the entry — we just record a failed-trade
     audit row in `signals.outcome_reason` and re-raise.
  5. On other placement errors, propagate so the caller can decide
     (paper mode skips; live mode logs + alerts).

This module never bypasses the risk manager. The caller is expected to
have already called `risk.evaluate_perp_order` and only invoke `place()`
on the result of a successful `ApprovedOrder`.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.execution.protocol import ExchangeClient
from thabrew.storage.models import Position, Signal, Trade
from thabrew.storage.schemas import ApprovedOrder, OrderPlacementError, OrderResult

_log = logging.getLogger(__name__)


# Caller can override the time function for deterministic tests.
TimeProvider = Callable[[], datetime]


def _utcnow() -> datetime:
    return datetime.now(UTC)


def make_client_order_id(signal_id: str) -> str:
    """Deterministic id used for venue-side deduplication.

    Truncated to 36 chars (a UUID's length) — Bybit accepts up to 36,
    Hyperliquid is more flexible. The signal id is already a UUID; we
    prefix with `thab-` to make our orders identifiable in venue UIs.
    """
    prefix = "thab-"
    body = signal_id.replace("-", "")[: 36 - len(prefix)]
    return prefix + body


class OrderManager:
    """Place risk-approved orders, write Position rows, enforce idempotency.

    Wires one `ExchangeClient` instance to one venue. Multi-venue use
    requires an `OrderManager` per venue.
    """

    def __init__(
        self,
        *,
        client: ExchangeClient,
        session_factory: async_sessionmaker[AsyncSession] | Callable[[], Any],
        time_provider: TimeProvider = _utcnow,
        paper: bool = False,
        on_trade_closed: Callable[[Trade], Any] | None = None,
    ) -> None:
        """
        Args:
            paper: when True, rows written via this manager are stamped
                paper=True in the DB. The client itself may still be a real
                venue client wired against the testnet — the OrderManager
                only cares about provenance for reporting. Phase 5
                deployment pairs paper=True with a PaperClient; live mode
                pairs paper=False with HyperliquidClient.
            on_trade_closed: optional async callback fired after every
                Trade row is committed (force-close + bracket-watcher +
                future reconciliation closes). Phase A wires this to
                CalibrationAuditor so per-tier win-rate data flows from
                trade #1. Fire-and-forget: errors logged, never raised
                back into the order-close path.
        """
        self._client = client
        self._session_factory = session_factory
        self._now = time_provider
        self._paper = paper
        self._on_trade_closed = on_trade_closed

    @property
    def paper(self) -> bool:
        return self._paper

    @property
    def venue(self) -> str:
        return self._client.venue

    async def place(self, approved: ApprovedOrder) -> Position:
        """Place an approved order. Returns the persisted `Position` row.

        Raises `OrderPlacementError` (with `.kind` set) on venue rejection.
        For `kind="stop_attachment_failed"`, the client has already
        flattened the entry; this method records the failure and re-raises.
        """
        # 1. Idempotency check — has a position with this signal_id already
        # been opened?
        existing = await self._get_position_for_signal(approved.proposed.signal_id)
        if existing is not None:
            _log.info(
                "order_manager_idempotent venue=%s signal=%s position=%s",
                self.venue, approved.proposed.signal_id, existing.id,
            )
            return existing

        # 2. Place via the venue client.
        cloid = make_client_order_id(approved.proposed.signal_id)
        try:
            result = await self._client.place_market_with_brackets(
                symbol=approved.proposed.symbol,
                side=approved.proposed.side,
                quantity=approved.quantity,
                leverage=approved.leverage,
                stop_price=approved.stop_price,
                tp_price=approved.tp_price,
                client_order_id=cloid,
            )
        except OrderPlacementError as exc:
            await self._record_signal_failure(approved, exc)
            raise

        # 3. Persist the Position row.
        position = await self._record_position(approved, result)
        _log.info(
            "order_manager_placed venue=%s symbol=%s side=%s qty=%.6f "
            "entry_order_id=%s stop_order_id=%s position_id=%s",
            self.venue, position.symbol, position.side, position.quantity,
            result.entry_order_id, result.stop_order_id, position.id,
        )
        return position

    async def force_close(
        self,
        symbol: str,
        *,
        reason: str = "manual_telegram",
    ) -> Trade:
        """Flatten an open position at market, write a Trade row, delete
        the Position row.

        Used by Telegram `/close <symbol>` and `/close_all`. Bypasses the
        risk manager because closing risk is what we want here.

        Raises `LookupError` if the DB has no open Position on this symbol
        in this venue. Raises `OrderPlacementError` if the venue rejects
        the close (passes through from the underlying client).
        """
        # 1. Find the DB position.
        pos = await self._get_position_for_symbol(symbol)
        if pos is None:
            raise LookupError(
                f"no open position on {self.venue}:{symbol} to close"
            )

        # 2. Ask the venue to flatten. If this raises, we DON'T touch the
        # DB — the position is still real and reconciliation will catch
        # any divergence on the next tick.
        result: OrderResult = await self._client.close_position(symbol)

        # 3. Write the round-trip into `trades` and remove from `positions`.
        trade = await self._record_trade_and_delete_position(
            position=pos, exit_result=result, reason=reason,
        )
        _log.info(
            "order_manager_force_closed venue=%s symbol=%s position_id=%s "
            "trade_id=%s pnl=%.4f reason=%s",
            self.venue, symbol, pos.id, trade.id, trade.realized_pnl, reason,
        )
        return trade

    async def record_external_close(
        self,
        position_id: str,
        *,
        reason: str = "reconciler_external_close",
    ) -> Trade | None:
        """Journal a position that closed *venue-side* (a stop/TP trigger the
        bot didn't place) — the calibration-integrity fix.

        Unlike `force_close`, this sends NO order to the venue (the position
        is already gone). It reconstructs the real exit from the venue's fill
        history (`client.get_last_close`), writes a `Trade` row with the real
        realized P&L, deletes the stale `Position`, and fires the
        `on_trade_closed` callback (so the calibration scoreboard sees the
        win/loss). Returns the `Trade`, or **None** if the position is gone
        or the venue can't supply the close (caller then falls back to a
        plain stale-row delete).
        """
        async with self._session_factory() as session:
            pos = await session.get(Position, position_id)
        if pos is None:
            return None

        get_last_close = getattr(self._client, "get_last_close", None)
        if get_last_close is None:
            return None
        try:
            close = await get_last_close(pos.symbol)
        except Exception as exc:
            _log.warning(
                "record_external_close_fill_lookup_failed venue=%s symbol=%s "
                "err=%s", self.venue, pos.symbol, exc,
            )
            return None
        if close is None or close.exit_price <= 0:
            return None

        # Reuse the standard close-journaling path so the Trade row, the
        # Position delete, and the calibration callback all happen exactly as
        # they do for a manual /close — only the exit price comes from the
        # venue's fill history instead of a close order we placed.
        exit_result = OrderResult(
            venue=pos.venue,  # type: ignore[arg-type]
            symbol=pos.symbol,
            side=pos.side,  # type: ignore[arg-type]
            entry_order_id=f"external_close:{pos.symbol}",
            filled_quantity=pos.quantity,
            avg_fill_price=close.exit_price,
            leverage=max(pos.leverage, 1.0),
        )
        trade = await self._record_trade_and_delete_position(
            position=pos, exit_result=exit_result, reason=reason,
        )
        _log.info(
            "order_manager_external_close venue=%s symbol=%s position_id=%s "
            "trade_id=%s exit_px=%.6f pnl=%.4f reason=%s",
            self.venue, pos.symbol, pos.id, trade.id, close.exit_price,
            trade.realized_pnl, reason,
        )
        return trade

    # ── Internal helpers ───────────────────────────────────────────────────

    async def _get_position_for_signal(self, signal_id: str) -> Position | None:
        async with self._session_factory() as session:
            q = select(Position).where(Position.signal_id == signal_id)
            result = await session.execute(q)
            return result.scalar_one_or_none()

    async def _get_position_for_symbol(self, symbol: str) -> Position | None:
        async with self._session_factory() as session:
            q = select(Position).where(
                Position.venue == self.venue,
                Position.symbol == symbol,
            )
            result = await session.execute(q)
            return result.scalar_one_or_none()

    async def _record_trade_and_delete_position(
        self,
        *,
        position: Position,
        exit_result: OrderResult,
        reason: str,
    ) -> Trade:
        now = self._now()
        if position.side == "long":
            realized = (exit_result.avg_fill_price - position.entry_price) * position.quantity
        else:
            realized = (position.entry_price - exit_result.avg_fill_price) * position.quantity
        notional_at_entry = position.quantity * position.entry_price
        # P&L pct of equity is not knowable at close time without an equity
        # snapshot; store 0 here, populate later from equity_snapshots.
        trade = Trade(
            id=str(uuid.uuid4()),
            signal_id=position.signal_id,
            symbol=position.symbol,
            venue=position.venue,
            side=position.side,
            entry_time=position.entry_time,
            entry_price=position.entry_price,
            exit_time=now,
            exit_price=exit_result.avg_fill_price,
            quantity=position.quantity,
            leverage=position.leverage,
            notional_at_entry=notional_at_entry,
            realized_pnl=realized,
            realized_pnl_pct=0.0,
            fees_paid=0.0,
            exit_reason=reason,
            payload={"close_order_id": exit_result.entry_order_id},
            # Mirror the position's paper flag onto the trade — every trade
            # row carries provenance independent of the position lifecycle.
            paper=position.paper,
        )
        async with self._session_factory() as session:
            session.add(trade)
            # Re-attach and delete the position in the same session.
            db_pos = await session.get(Position, position.id)
            if db_pos is not None:
                await session.delete(db_pos)
            await session.commit()
            await session.refresh(trade)

        # Phase A: fire the on-trade-closed callback. Best-effort —
        # errors here MUST NOT raise back into the close path, since
        # the DB row is already committed and re-raising would leave
        # the caller (operator /close, paper bracket-watcher) thinking
        # the close failed.
        if self._on_trade_closed is not None:
            try:
                maybe_coro = self._on_trade_closed(trade)
                if maybe_coro is not None and hasattr(maybe_coro, "__await__"):
                    await maybe_coro
            except Exception as exc:
                _log.warning(
                    "on_trade_closed_callback_failed signal=%s trade=%s err=%s",
                    trade.signal_id, trade.id, exc,
                )
        return trade

    async def _record_position(
        self, approved: ApprovedOrder, result: OrderResult
    ) -> Position:
        now = self._now()
        pos = Position(
            id=str(uuid.uuid4()),
            signal_id=approved.proposed.signal_id,
            symbol=approved.proposed.symbol,
            venue=self.venue,
            side=approved.proposed.side,
            entry_time=now,
            entry_price=result.avg_fill_price,
            quantity=result.filled_quantity,
            leverage=result.leverage,
            current_stop_price=approved.stop_price,
            current_tp_price=approved.tp_price,
            exchange_order_id=result.entry_order_id,
            exchange_stop_order_id=result.stop_order_id,
            exchange_tp_order_id=result.tp_order_id,
            last_synced_at=now,
            paper=self._paper,
        )
        async with self._session_factory() as session:
            session.add(pos)
            # Update the signal's outcome too.
            sig = await session.get(Signal, approved.proposed.signal_id)
            if sig is not None:
                sig.outcome = "executed"
            await session.commit()
        return pos

    async def _record_signal_failure(
        self, approved: ApprovedOrder, exc: OrderPlacementError
    ) -> None:
        """Annotate the parent Signal with the placement failure reason.

        Idempotent: if the row doesn't exist we just log. The caller still
        sees the raised exception either way.
        """
        async with self._session_factory() as session:
            sig = await session.get(Signal, approved.proposed.signal_id)
            if sig is not None:
                sig.outcome = "rejected_risk" if exc.kind == "stop_attachment_failed" else "expired"
                sig.outcome_reason = f"{exc.kind}: {exc}"
                await session.commit()
        _log.error(
            "order_manager_failed venue=%s symbol=%s signal=%s kind=%s detail=%s",
            self.venue, approved.proposed.symbol, approved.proposed.signal_id,
            exc.kind, exc,
        )


__all__ = ["OrderManager", "make_client_order_id"]


# Hint to type-checkers that `_log` is intentional even though unused at
# module load time.
_ = Awaitable

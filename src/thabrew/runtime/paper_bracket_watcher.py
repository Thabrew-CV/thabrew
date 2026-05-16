"""Paper bracket watcher — Phase 5.

Polls live mid prices on a fixed cadence; when an open paper position's
stop or take-profit is breached at the current mid, dispatches a
force-close through the OrderManager so the close path is identical to
the manual `/close` path.

This is the only paper-mode component that observes the *market* — the
PaperClient itself never polls. Keeping the watcher separate makes it
easy to test the trigger logic without spinning up a full PaperClient.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from datetime import UTC, datetime

from thabrew.execution.order_manager import OrderManager
from thabrew.execution.paper_client import PaperClient
from thabrew.storage.schemas import OrderPlacementError

_log = logging.getLogger(__name__)


class PaperBracketWatcher:
    """Watches one PaperClient + OrderManager pair."""

    def __init__(
        self,
        *,
        paper_client: PaperClient,
        order_manager: OrderManager,
        poll_seconds: float = 5.0,
        time_provider: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if poll_seconds <= 0:
            raise ValueError("poll_seconds must be > 0")
        if not order_manager.paper:
            # Refuse to mix paper and live wires — protects the live account
            # from a misconfigured runtime.
            raise ValueError(
                "PaperBracketWatcher requires an OrderManager configured "
                "with paper=True"
            )
        self._client = paper_client
        self._order_manager = order_manager
        self._poll_s = poll_seconds
        self._now = time_provider
        self._stop_event = asyncio.Event()

    @property
    def is_running(self) -> bool:
        return not self._stop_event.is_set()

    def request_stop(self) -> None:
        self._stop_event.set()

    async def run(self) -> None:
        _log.info("paper_bracket_watcher_starting poll_s=%.2f", self._poll_s)
        self._stop_event.clear()
        while not self._stop_event.is_set():
            try:
                await self.tick_once()
            except Exception as exc:
                # Per CLAUDE.md "fail loud, keep going." A watcher crash
                # would silently let stops go un-triggered — never silently.
                _log.error(
                    "paper_bracket_watcher_tick_failed: %s", exc, exc_info=True
                )
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self._poll_s
                )
        _log.info("paper_bracket_watcher_stopped")

    async def tick_once(self) -> int:
        """Single poll iteration. Returns the number of closes dispatched.

        Public for tests — drive deterministically rather than via run().
        """
        snapshot = self._client.snapshot_positions()
        if not snapshot:
            return 0
        symbols = [p.symbol for p in snapshot]
        # Reach through the paper client's mid provider — it already has
        # the live HL info connection and we want one source of mids per
        # tick to avoid cross-symbol race conditions.
        mids = await self._client._safe_fetch_mids(symbols)
        if not mids:
            return 0

        closes = 0
        for p in snapshot:
            mid = mids.get(p.symbol)
            if mid is None:
                continue
            triggered, reason = _bracket_triggered(
                side=p.side, mid=mid, stop=p.stop_price, tp=p.tp_price
            )
            if not triggered:
                continue
            try:
                await self._order_manager.force_close(
                    p.symbol, reason=reason,
                )
                closes += 1
                _log.info(
                    "paper_bracket_hit symbol=%s side=%s mid=%.6f "
                    "stop=%.6f tp=%.6f reason=%s",
                    p.symbol, p.side, mid, p.stop_price, p.tp_price, reason,
                )
            except (LookupError, OrderPlacementError) as exc:
                # If force_close races against another close (e.g. operator
                # /close from Telegram), one will lose and that's fine.
                _log.warning(
                    "paper_bracket_force_close_failed symbol=%s reason=%s err=%s",
                    p.symbol, reason, exc,
                )
        return closes


def _bracket_triggered(
    *,
    side: str,
    mid: float,
    stop: float,
    tp: float,
) -> tuple[bool, str]:
    """Decide whether a long/short position with the given stop/TP would
    fire at this mid. Returns (triggered, reason). Stop is checked before
    TP — if a tick straddles both, treat the loss as the realistic worst
    case (matches conservative backtest assumption)."""
    if side == "long":
        if mid <= stop:
            return True, "paper_stop_loss"
        if mid >= tp:
            return True, "paper_take_profit"
    elif side == "short":
        if mid >= stop:
            return True, "paper_stop_loss"
        if mid <= tp:
            return True, "paper_take_profit"
    return False, ""


__all__ = ["PaperBracketWatcher"]

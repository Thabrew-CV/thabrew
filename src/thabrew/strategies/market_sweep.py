"""Market-sweep strategy — Phase A layer 3.

A proactive, news-independent signal generator. Every `interval_s`
seconds, sweeps a configured list of Hyperliquid perp symbols, asks
the LLM whether each symbol is in an asymmetric setup right now
based on raw OHLCV + funding, and submits any qualifying proposals
through the same ApprovalOrchestrator the event scanner uses. That
means risk gate, auto-execute floor, dispatcher routing, and
calibration tracking all work unchanged.

Defaults to DISABLED via `settings.market_sweep_enabled = False`.
Operator flips on after reviewing the prompt + first day of dry-run
observations.

Cost shape at default settings (8 symbols x hourly x single Sonnet
4-6 call ≈ $0.015 each): ~$0.12 per sweep x 24 sweeps/day = ~$2.88
per day. Lands inside the $10 daily LLM budget alongside the news-
driven event_scanner.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from thabrew.data.hyperliquid_client import HyperliquidReadClient
from thabrew.llm.client import LLMClient, LLMScannerHalted
from thabrew.llm.parser import parse_llm_response
from thabrew.llm.prompts.market_sweep import (
    MARKET_SWEEP_TOOL,
    render_market_sweep_prompt,
)
from thabrew.llm.schemas import LLMProposal

_log = logging.getLogger(__name__)


# How many hourly bars to feed the LLM per symbol. 24 bars = 1 day,
# enough for the patterns in the prompt without bloating tokens.
_CANDLE_HOURS = 24

# Per-symbol LLM call timeout, in seconds. The LLMClient has its own
# retry but we cap end-to-end at this so a hung symbol doesn't stall
# the whole sweep.
_PER_SYMBOL_TIMEOUT_S = 60.0


ApprovalSubmitFn = Callable[[LLMProposal, str, str], Awaitable[None]]
"""Caller-supplied: forward a proposal to the ApprovalOrchestrator.

Signature: `(proposal, rendered_card, signal_id) -> None`.

The card here is a minimal market-sweep summary (we don't have the
news headline context the event scanner uses). The orchestrator
either auto-executes or sends a Telegram approval card depending on
LIVE_AUTO_EXECUTE_CONFIDENCE_FLOOR.
"""


AccountEquityProvider = Callable[[], Awaitable[float | None]]
"""Caller-supplied: best-effort current equity for the prompt. Returns
None when no equity is readable; the prompt still works, just without
the sizing reference line."""


class MarketSweepStrategy:
    """Hourly proactive market sweep."""

    def __init__(
        self,
        *,
        read_client: HyperliquidReadClient,
        llm_client: LLMClient,
        approval_submit: ApprovalSubmitFn,
        symbols: list[str],
        interval_s: float,
        account_equity_provider: AccountEquityProvider | None = None,
        max_proposals_per_tick: int = 2,
        time_provider: Callable[[], datetime] | None = None,
    ) -> None:
        if not symbols:
            raise ValueError("MarketSweepStrategy requires at least one symbol")
        if interval_s <= 0:
            raise ValueError("interval_s must be > 0")
        if max_proposals_per_tick <= 0:
            raise ValueError("max_proposals_per_tick must be > 0")
        self._read = read_client
        self._llm = llm_client
        self._submit = approval_submit
        self._symbols = list(symbols)
        self._interval_s = interval_s
        self._equity_provider = account_equity_provider
        # Hard cap on how many proposals one sweep can submit. Each
        # symbol is analyzed independently, so the LLM can't see that
        # it's proposing N correlated me-too longs in a trending market.
        # Capping here, and keeping only the HIGHEST-confidence picks,
        # bounds correlated-burst risk and keeps the book concentrated
        # (venture-style) rather than spraying beta.
        self._max_proposals_per_tick = max_proposals_per_tick
        self._now = time_provider or (lambda: datetime.now(UTC))
        self._stop_event = asyncio.Event()

    @property
    def is_running(self) -> bool:
        return not self._stop_event.is_set()

    def request_stop(self) -> None:
        self._stop_event.set()

    # ── Public: one-shot + loop ────────────────────────────────────────────

    async def run(self) -> None:
        _log.info(
            "market_sweep_starting interval_s=%.0f symbols=%s",
            self._interval_s, self._symbols,
        )
        self._stop_event.clear()
        # Fire once immediately so operator gets first-tick output
        # in their log within a minute of bot start.
        await self._safe_tick()
        while not self._stop_event.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self._interval_s
                )
            if self._stop_event.is_set():
                break
            await self._safe_tick()
        _log.info("market_sweep_stopped")

    async def _safe_tick(self) -> None:
        try:
            await self.tick_once()
        except LLMScannerHalted as exc:
            # Budget cap or hard halt — propagate cleanly so the
            # runtime can log it. Don't crash the whole bot.
            _log.warning("market_sweep_halted: %s", exc)
        except Exception as exc:  # pragma: no cover - defensive
            _log.error("market_sweep_tick_failed: %s", exc, exc_info=True)

    async def tick_once(self) -> list[LLMProposal]:
        """One sweep pass across all configured symbols.

        Returns the list of proposals emitted (after submit-callback
        has been awaited for each). Public for tests.
        """
        equity = None
        if self._equity_provider is not None:
            with contextlib.suppress(Exception):
                equity = await self._equity_provider()

        # Phase 1: collect candidate proposals from every symbol WITHOUT
        # submitting yet. Each symbol is analyzed independently so it
        # can't self-limit correlation.
        candidates: list[LLMProposal] = []
        for symbol in self._symbols:
            try:
                proposals = await asyncio.wait_for(
                    self._analyze_symbol(symbol, account_equity_usd=equity),
                    timeout=_PER_SYMBOL_TIMEOUT_S,
                )
            except TimeoutError:
                _log.warning("market_sweep_timeout symbol=%s", symbol)
                continue
            except Exception as exc:
                _log.warning(
                    "market_sweep_symbol_failed symbol=%s err=%s",
                    symbol, exc,
                )
                continue
            candidates.extend(proposals)

        # Phase 2: keep only the highest-confidence picks, capped at
        # `max_proposals_per_tick`. This bounds correlated-burst risk —
        # in a trending market many symbols look like the same
        # momentum-long setup; we take the strongest, not all of them.
        candidates.sort(key=lambda p: p.confidence, reverse=True)
        kept = candidates[: self._max_proposals_per_tick]
        dropped = len(candidates) - len(kept)
        if dropped > 0:
            _log.info(
                "market_sweep_correlation_cap candidates=%d kept=%d dropped=%d",
                len(candidates), len(kept), dropped,
            )

        # Phase 3: submit the survivors.
        all_proposals: list[LLMProposal] = []
        for proposal in kept:
            signal_id = uuid.uuid4().hex
            card = self._render_card(proposal)
            try:
                await self._submit(proposal, card, signal_id)
                all_proposals.append(proposal)
            except Exception as exc:
                _log.warning(
                    "market_sweep_submit_failed symbol=%s signal=%s err=%s",
                    proposal.symbol_or_market, signal_id, exc,
                )

        _log.info(
            "market_sweep_tick_done symbols=%d candidates=%d proposals_emitted=%d",
            len(self._symbols), len(candidates), len(all_proposals),
        )
        return all_proposals

    # ── Internal ───────────────────────────────────────────────────────────

    async def _analyze_symbol(
        self,
        symbol: str,
        *,
        account_equity_usd: float | None,
    ) -> list[LLMProposal]:
        candles = await self._fetch_candles_dict(symbol)
        if not candles:
            _log.info("market_sweep_no_candles symbol=%s", symbol)
            return []

        funding_now, funding_24h_avg = await self._fetch_funding_summary(symbol)

        system, user = render_market_sweep_prompt(
            symbol=symbol,
            candles=candles,
            funding_rate_now=funding_now,
            funding_rate_24h_avg=funding_24h_avg,
            account_equity_usd=account_equity_usd,
        )

        result = await self._llm.call(
            system_prompt=system,
            user_content=user,
            tool=MARKET_SWEEP_TOOL,
            purpose=f"market_sweep_{symbol}",
        )
        proposals = parse_llm_response(
            result.args, request_hash=result.llm_call_id,
        )
        # Enforce: at most 1 proposal per symbol (prompt asks for this
        # but be defensive — defensive caps are cheap).
        if len(proposals) > 1:
            _log.info(
                "market_sweep_extra_proposals_dropped symbol=%s raw=%d",
                symbol, len(proposals),
            )
            proposals = proposals[:1]
        # Hard-tag the catalyst so downstream auditing/calibration
        # can separate sweep-driven trades from news-driven trades.
        out: list[LLMProposal] = []
        for p in proposals:
            tagged_catalyst = (
                p.catalyst if p.catalyst.startswith("market_sweep")
                else f"market_sweep · {p.catalyst}"
            )
            out.append(p.model_copy(update={"catalyst": tagged_catalyst}))
        return out

    async def _fetch_candles_dict(self, symbol: str) -> list[dict[str, Any]]:
        """Fetch the last `_CANDLE_HOURS` 1h bars as plain dicts for the prompt."""
        now = self._now()
        end_ms = int(now.timestamp() * 1000)
        start_ms = int((now - timedelta(hours=_CANDLE_HOURS + 1)).timestamp() * 1000)
        candles = await self._read.fetch_candles(
            symbol=symbol, timeframe="1h",
            start_ms=start_ms, end_ms=end_ms,
        )
        if not candles:
            return []
        # Take only the most recent _CANDLE_HOURS bars (the fetch may
        # return slightly more depending on cursor alignment).
        recent = candles[-_CANDLE_HOURS:]
        return [
            {
                "ts": c.timestamp.strftime("%Y-%m-%d %H:%M"),
                "open": c.open,
                "high": c.high,
                "low": c.low,
                "close": c.close,
                "volume": c.volume,
            }
            for c in recent
        ]

    async def _fetch_funding_summary(
        self, symbol: str,
    ) -> tuple[float | None, float | None]:
        """Return `(current_funding_rate, 24h_avg_funding_rate)`. Best-effort —
        any error returns `(None, None)` and the prompt omits the lines."""
        try:
            now = self._now()
            start_ms = int((now - timedelta(hours=24)).timestamp() * 1000)
            rows = await self._read.fetch_funding_history(
                symbol=symbol, start_ms=start_ms,
            )
        except Exception as exc:
            _log.info(
                "market_sweep_funding_fetch_failed symbol=%s err=%s",
                symbol, exc,
            )
            return None, None
        if not rows:
            return None, None
        latest = float(rows[-1].rate)
        avg = sum(float(r.rate) for r in rows) / len(rows)
        return latest, avg

    def _render_card(self, proposal: LLMProposal) -> str:
        """Compact one-screen card for market-sweep proposals.

        The event scanner uses `render_approval_card` which pulls
        richer FeedItem context; here we don't have a FeedItem, so
        keep it short. Used both for auto-execute notifications and
        (when floor is 1.01) the Telegram approval prompt body.
        """
        return (
            f"📊 *Market-sweep proposal*\n"
            f"Symbol: `{proposal.symbol_or_market}` ({proposal.venue})\n"
            f"Side: `{proposal.side.upper()}`  Confidence: `{proposal.confidence:.2f}`\n"
            f"Stop: `{proposal.suggested_stop_pct or 0:.1%}`  "
            f"TP: `{proposal.suggested_tp_pct or 0:.1%}`\n"
            f"Horizon: `{proposal.time_horizon_hours}h`\n"
            f"\nThesis: {proposal.thesis}\n"
            f"Catalyst: {proposal.catalyst}"
        )

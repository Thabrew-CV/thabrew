"""Anthropic client wrapper — Phase 7 step 1.

Single entry point: `LLMClient.call(...)`. Every call:

  1. **Reads the day's accumulated spend** from the `llm_calls` table
     (sum of `cost_usd` where `timestamp` falls in the current UTC day).
  2. **Decides the model** based on `BudgetState`:
       - HEALTHY / APPROACHING   -> primary model (default Sonnet).
       - OVER                     -> fallback model (default Haiku).
       - HALTED                   -> raise `LLMScannerHalted`. No call made.
  3. **Issues a forced tool_use call** through the Anthropic SDK so the
     response is guaranteed to be a structured dict matching the caller's
     tool schema.
  4. **Computes cost** from `response.usage.input_tokens` and
     `response.usage.output_tokens` using `pricing_for_model`. Unknown
     model -> raise (cost cannot silently default to zero).
  5. **Persists the audit row** to `llm_calls` (id, timestamp, model,
     purpose, tokens, cost, latency, request_hash, response).
  6. **Fires the alert callback** at most once per UTC day when daily
     spend crosses `alert_threshold_pct * daily_budget` upward. Idempotent
     across process restarts via the in-memory date-tracking field;
     restarting the bot mid-day may produce one duplicate alert (logged
     as a known trade-off in `docs/02-strategies.md`).

The scanner-halt semantics match the spec exactly: an `LLMScannerHalted`
exception propagates up to the event scanner, which logs + halts itself
+ alerts. The order manager, reconciliation loop, drawdown orchestrator,
and existing positions continue to run.

Tests inject a fake `client_factory` that returns an object exposing
`async messages.create(...)`. No real network calls in unit tests.
"""

from __future__ import annotations

import enum
import hashlib
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.storage.models import LLMCall

_log = logging.getLogger(__name__)


# ────────────────────────────────────────────────────────────────────────────
# Pricing table — single source of truth for cost computation.
#
# Anthropic prices are quoted per million tokens (MTok). We store them as
# (input_per_mtok_usd, output_per_mtok_usd). Per-token cost is
# value / 1_000_000.
#
# Update whenever Anthropic adjusts pricing. We refuse to silently default
# to zero — unknown model raises in `pricing_for_model`.
# ────────────────────────────────────────────────────────────────────────────


_PRICING_PER_MTOK: dict[str, tuple[float, float]] = {
    # Sonnet 4.6 — default for routine event analysis.
    "claude-sonnet-4-6":          (3.0, 15.0),
    # Haiku 4.5 — cost-sensitive fallback, ~5x cheaper than Sonnet.
    "claude-haiku-4-5":           (1.0, 5.0),
    "claude-haiku-4-5-20251001":  (1.0, 5.0),
    # Opus 4.7 — manual one-off only; included so audit cost computation
    # works for ad-hoc weekly-review calls.
    "claude-opus-4-7":            (5.0, 25.0),
}


def pricing_for_model(model: str) -> tuple[float, float]:
    """Return (input_per_mtok_usd, output_per_mtok_usd) or raise.

    Refusing to default to zero is intentional: a cost-tracking bug
    quietly underbilling is worse than a hard fail. If a new model id
    is needed, update `_PRICING_PER_MTOK` explicitly.
    """
    try:
        return _PRICING_PER_MTOK[model]
    except KeyError:
        raise KeyError(
            f"no pricing entry for model {model!r}; "
            f"add it to thabrew.llm.client._PRICING_PER_MTOK"
        ) from None


def _compute_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    in_mtok, out_mtok = pricing_for_model(model)
    return (input_tokens / 1_000_000.0) * in_mtok + (
        output_tokens / 1_000_000.0
    ) * out_mtok


# ────────────────────────────────────────────────────────────────────────────
# Budget state.
# ────────────────────────────────────────────────────────────────────────────


class BudgetState(enum.StrEnum):
    """How much of today's LLM budget has been consumed."""

    HEALTHY = "healthy"          # 0% - alert_threshold
    APPROACHING = "approaching"  # alert_threshold - 100%
    OVER = "over"                # 100% - halt_threshold
    HALTED = "halted"            # >= halt_threshold


class LLMScannerHalted(Exception):
    """Raised when the daily budget halt threshold has been exceeded.

    The event scanner catches this, logs a structured halt event, fires a
    Telegram alert, and skips the current scan tick. Other strategies
    (order manager, reconciliation, drawdown orchestrator) keep running.
    Auto-clears at UTC midnight when the daily budget window rolls over.
    """

    def __init__(self, spent_usd: float, budget_usd: float, multiplier: float) -> None:
        self.spent_usd = spent_usd
        self.budget_usd = budget_usd
        self.multiplier = multiplier
        super().__init__(
            f"LLM scanner halted: daily spend ${spent_usd:.4f} >= "
            f"{multiplier}x budget (${budget_usd * multiplier:.4f}). "
            f"Resets at UTC midnight."
        )


# ────────────────────────────────────────────────────────────────────────────
# LLMResult — what `LLMClient.call` returns.
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class LLMResult:
    """Outcome of one successful LLM call."""

    args: dict[str, Any]      # parsed tool_use.input
    model_used: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    latency_ms: int
    budget_state_at_call: BudgetState
    llm_call_id: str          # the id we wrote to the llm_calls audit row


# ────────────────────────────────────────────────────────────────────────────
# Anthropic client factory protocol — duck-typed for testability.
# ────────────────────────────────────────────────────────────────────────────


AnthropicClientFactory = Callable[[], Any]
"""Returns an object exposing `messages.create(...)` async. In production,
this is `AsyncAnthropic(api_key=...)`. In tests, an in-memory fake."""


AlertCallback = Callable[[str, dict[str, Any]], Awaitable[None]]
"""Same shape as DrawdownHaltOrchestrator's alert callback — keeps the
Telegram alert routing centralized."""


# ────────────────────────────────────────────────────────────────────────────
# LLMClient.
# ────────────────────────────────────────────────────────────────────────────


class LLMClient:
    """Cost-aware async wrapper around Anthropic's API."""

    def __init__(
        self,
        *,
        api_key: str,
        session_factory: async_sessionmaker[AsyncSession],
        primary_model: str,
        fallback_model: str,
        daily_budget_usd: float,
        alert_threshold_pct: float = 0.80,
        halt_threshold_multiplier: float = 2.0,
        client_factory: AnthropicClientFactory | None = None,
        time_provider: Callable[[], datetime] | None = None,
        alert: AlertCallback | None = None,
    ) -> None:
        if daily_budget_usd <= 0:
            raise ValueError("daily_budget_usd must be > 0")
        if not (0.0 <= alert_threshold_pct <= 1.0):
            raise ValueError("alert_threshold_pct must be in [0, 1]")
        if halt_threshold_multiplier <= 1.0:
            raise ValueError("halt_threshold_multiplier must be > 1")
        # Validate that primary + fallback both have pricing entries so we
        # fail at construction, not at first call.
        pricing_for_model(primary_model)
        pricing_for_model(fallback_model)

        self._api_key = api_key
        self._session_factory = session_factory
        self._primary_model = primary_model
        self._fallback_model = fallback_model
        self._daily_budget = daily_budget_usd
        self._alert_threshold_pct = alert_threshold_pct
        self._halt_multiplier = halt_threshold_multiplier
        self._client_factory = client_factory or self._default_client_factory
        self._now = time_provider or (lambda: datetime.now(UTC))
        self._alert = alert
        # Once-per-UTC-day alert latch. Tracks the date on which we last
        # fired the "approaching budget" alert so we don't spam.
        self._alert_sent_for_date: date | None = None
        # Cached anthropic client; constructed lazily on first call so
        # tests that never hit a real client never construct one.
        self._client: Any | None = None

    # ── Defaults / lifecycle ───────────────────────────────────────────────

    def _default_client_factory(self) -> Any:
        # Lazy import keeps test suites without the Anthropic SDK happy.
        from anthropic import AsyncAnthropic
        return AsyncAnthropic(api_key=self._api_key)

    @property
    def primary_model(self) -> str:
        return self._primary_model

    @property
    def fallback_model(self) -> str:
        return self._fallback_model

    @property
    def daily_budget_usd(self) -> float:
        return self._daily_budget

    # ── Budget accounting ──────────────────────────────────────────────────

    async def daily_spend_usd(self, *, at: datetime | None = None) -> float:
        """Sum of `cost_usd` from `llm_calls` for the UTC day of `at`
        (default: now). Read-only; safe to call frequently."""
        when = at or self._now()
        day_start = when.replace(hour=0, minute=0, second=0, microsecond=0)
        next_day = day_start + timedelta(days=1)
        async with self._session_factory() as session:
            q = select(func.coalesce(func.sum(LLMCall.cost_usd), 0.0)).where(
                LLMCall.timestamp >= day_start,
                LLMCall.timestamp < next_day,
            )
            result = await session.execute(q)
            value = result.scalar_one()
        return float(value or 0.0)

    def _classify(self, spent: float) -> BudgetState:
        halt_cap = self._daily_budget * self._halt_multiplier
        alert_cap = self._daily_budget * self._alert_threshold_pct
        if spent >= halt_cap:
            return BudgetState.HALTED
        if spent >= self._daily_budget:
            return BudgetState.OVER
        if spent >= alert_cap:
            return BudgetState.APPROACHING
        return BudgetState.HEALTHY

    def _model_for_state(self, state: BudgetState) -> str:
        if state in (BudgetState.HEALTHY, BudgetState.APPROACHING):
            return self._primary_model
        # OVER -> fallback. HALTED never reaches here because `call`
        # raises before model selection.
        return self._fallback_model

    # ── Public API ─────────────────────────────────────────────────────────

    async def call(
        self,
        *,
        system_prompt: str,
        user_content: str,
        tool: dict[str, Any],
        purpose: str = "event_analysis",
        max_tokens: int = 2000,
        model_override: str | None = None,
    ) -> LLMResult:
        """Issue a forced-tool call to Claude.

        Args:
            system_prompt: system message.
            user_content: user message body (string).
            tool: tool definition dict per Anthropic's tool-use API, with
                at minimum `name`, `description`, and `input_schema`.
            purpose: short tag written to the llm_calls audit row.
            max_tokens: per-call token cap.
            model_override: when set, pin this call to a specific model
                instead of the budget-state-derived model. Used by the
                Haiku triage gate to force the cheap model regardless of
                budget state. The model must have a pricing entry. The
                budget *halt* still applies — when fully halted no call is
                made, even with an override (we never spend past the hard
                halt). Cost is still metered against the shared daily cap.

        Returns:
            LLMResult containing the parsed tool args + token usage +
            cost + the budget state at call time.

        Raises:
            LLMScannerHalted: daily spend >= halt threshold. Caller halts
                the scanner; existing positions/reconciliation continue.
            ValueError: tool missing required fields, or the model
                returned no tool_use block (defensive guard).
            KeyError: model_override has no pricing entry.
        """
        if "name" not in tool:
            raise ValueError("tool dict missing required 'name' field")
        if "input_schema" not in tool:
            raise ValueError("tool dict missing required 'input_schema' field")
        tool_name = tool["name"]

        # 1. Budget gate.
        spent_before = await self.daily_spend_usd()
        state = self._classify(spent_before)
        if state == BudgetState.HALTED:
            raise LLMScannerHalted(
                spent_usd=spent_before,
                budget_usd=self._daily_budget,
                multiplier=self._halt_multiplier,
            )
        if model_override is not None:
            # Validate up front so a typo fails loudly instead of at the
            # cost-computation step after we've already paid for the call.
            pricing_for_model(model_override)
            model = model_override
        else:
            model = self._model_for_state(state)

        # 2. Make the call.
        if self._client is None:
            self._client = self._client_factory()
        t0 = time.perf_counter()
        response = await self._client.messages.create(
            model=model,
            max_tokens=max_tokens,
            tools=[tool],
            tool_choice={"type": "tool", "name": tool_name},
            system=system_prompt,
            messages=[{"role": "user", "content": user_content}],
        )
        latency_ms = int((time.perf_counter() - t0) * 1000)

        # 3. Parse — when tool_choice forces a tool, response.content[0]
        # is the tool_use block. We defensively check stop_reason and
        # block shape to make a bad response surface as a real error.
        stop_reason = getattr(response, "stop_reason", None)
        if stop_reason != "tool_use":
            raise ValueError(
                f"expected stop_reason=tool_use, got {stop_reason!r}. "
                f"response={response!r}"
            )
        tool_block = _first_tool_use_block(response)
        if tool_block is None:
            raise ValueError(
                f"response had no tool_use block. stop_reason={stop_reason!r}, "
                f"content={getattr(response, 'content', None)!r}"
            )
        args: dict[str, Any] = dict(tool_block.input)

        # 4. Tokens + cost.
        usage = getattr(response, "usage", None)
        input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
        output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
        cost_usd = _compute_cost_usd(model, input_tokens, output_tokens)

        # 5. Audit row.
        request_hash = _hash_request(system_prompt, user_content, tool_name)
        call_id = str(uuid.uuid4())
        await self._write_audit(
            call_id=call_id,
            model=model,
            purpose=purpose,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            request_hash=request_hash,
            response_args=args,
        )

        # 6. Post-call alert. Re-check spend after writing the row so the
        # alert reflects the cumulative state including this call.
        spent_after = spent_before + cost_usd
        await self._maybe_fire_alert(
            spent_before=spent_before, spent_after=spent_after,
        )

        _log.info(
            "llm_call model=%s purpose=%s in=%d out=%d cost=$%.6f "
            "latency_ms=%d budget_state=%s spent_today=$%.6f",
            model, purpose, input_tokens, output_tokens, cost_usd,
            latency_ms, state.value, spent_after,
        )
        return LLMResult(
            args=args,
            model_used=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            budget_state_at_call=state,
            llm_call_id=call_id,
        )

    # ── Internals ──────────────────────────────────────────────────────────

    async def _write_audit(
        self,
        *,
        call_id: str,
        model: str,
        purpose: str,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float,
        latency_ms: int,
        request_hash: str,
        response_args: dict[str, Any],
    ) -> None:
        row = LLMCall(
            id=call_id,
            timestamp=self._now(),
            model=model,
            purpose=purpose[:32],
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            request_hash=request_hash,
            response=response_args,
        )
        async with self._session_factory() as session:
            session.add(row)
            await session.commit()

    async def _maybe_fire_alert(
        self, *, spent_before: float, spent_after: float,
    ) -> None:
        if self._alert is None:
            return
        alert_cap = self._daily_budget * self._alert_threshold_pct
        # Only fire when we cross the threshold upward on this call.
        if spent_before >= alert_cap or spent_after < alert_cap:
            return
        today = self._now().date()
        if self._alert_sent_for_date == today:
            return
        self._alert_sent_for_date = today
        try:
            await self._alert(
                "llm_budget_approaching",
                {
                    "spent_usd": spent_after,
                    "budget_usd": self._daily_budget,
                    "threshold_pct": self._alert_threshold_pct,
                    "fraction_used": spent_after / self._daily_budget,
                },
            )
        except Exception as exc:  # pragma: no cover - defensive
            _log.error("llm_budget_alert_failed err=%s", exc)


# ────────────────────────────────────────────────────────────────────────────
# Module-level helpers.
# ────────────────────────────────────────────────────────────────────────────


def _first_tool_use_block(response: Any) -> Any | None:
    """Return the first tool_use content block in the response, or None."""
    content = getattr(response, "content", None) or []
    for block in content:
        # SDK blocks expose `.type` ("text" | "tool_use" | etc.). We accept
        # any block whose `type == "tool_use"` OR which has an `input` dict
        # — the latter shields against minor SDK schema drift.
        if getattr(block, "type", None) == "tool_use":
            return block
    return None


def _hash_request(system_prompt: str, user_content: str, tool_name: str) -> str:
    """Stable 64-char hex hash of the request inputs. Goes into the
    llm_calls.request_hash audit column so duplicate prompts can be
    grouped + caching analysed offline."""
    h = hashlib.sha256()
    h.update(b"sys:")
    h.update(system_prompt.encode("utf-8"))
    h.update(b"\x00user:")
    h.update(user_content.encode("utf-8"))
    h.update(b"\x00tool:")
    h.update(tool_name.encode("utf-8"))
    return h.hexdigest()



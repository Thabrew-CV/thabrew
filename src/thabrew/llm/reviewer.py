"""Daily prompt improver + weekly Opus meta-audit — Phase A layers 6 & 7.

Two scheduled jobs that read the day's / week's (proposal, outcome) pairs
from `llm_calls` + `trades` + `system_events` and produce written reports.

Both run on Opus 4.7 — this is the rare path where the 5x cost premium
over Sonnet actually earns its keep:
  - daily improver: ~$0.50/day amortised (one long-context call/day)
  - weekly meta:    ~$0.71/day amortised (one bigger call/Sunday)

Together: ~$1.21/day of the $5/day budget goes to senior-analyst review.

The reports are stored in `system_events` (kind='prompt_review' or
'weekly_meta_audit') AND optionally posted to Telegram. The improver
NEVER auto-applies prompt edits — operator reviews them.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from thabrew.llm.client import LLMClient
from thabrew.storage.models import LLMCall, SystemEvent, Trade
from thabrew.storage.system_events import write_system_event

_log = logging.getLogger(__name__)


# Telegram-shaped alert callback (same shape as elsewhere in the codebase).
AlertCallback = Callable[[str, dict[str, Any]], Awaitable[None]]


# ────────────────────────────────────────────────────────────────────────────
# Tool schema — the reviewer emits structured findings.
# ────────────────────────────────────────────────────────────────────────────


_REVIEWER_TOOL: dict[str, Any] = {
    "name": "emit_review",
    "description": (
        "Emit the structured review of recent trading activity. The "
        "`summary` is shown to the operator on Telegram; "
        "`prompt_suggestions` and `config_suggestions` are operator-action "
        "items recorded for manual review (NEVER auto-applied)."
    ),
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "summary": {
                "type": "string",
                "description": "1-3 short paragraphs. Plain text. Hit the "
                "highlights: per-tier calibration, drift detection, P&L "
                "attribution, anything that surprised you.",
                "maxLength": 1600,
            },
            "per_tier_calibration": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "tier": {"type": "string"},
                        "expected_win_rate": {"type": "number"},
                        "realized_win_rate": {"type": "number"},
                        "sample_size": {"type": "integer"},
                        "drift_pp": {"type": "number"},
                    },
                    "required": ["tier", "sample_size"],
                },
            },
            "prompt_suggestions": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Suggested edits to the event-analysis prompt. "
                "Each item is a one-paragraph suggestion the operator will review.",
            },
            "config_suggestions": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Suggested risk/runtime config changes. "
                "Each item is a one-paragraph suggestion the operator will review.",
            },
        },
        "required": ["summary"],
    },
}


_DAILY_OVERLAY = """\
You are the SENIOR ANALYST conducting end-of-day review.

You will see:
  - all LLM calls made in the last 24h (input/output token counts, model,
    purpose, cost, structured outputs)
  - all trades closed in the last 24h (entry, exit, realized PnL,
    confidence at proposal time, tier)
  - all calibration & calibration_drift events in the last 24h

Your job: produce a concise daily report via the `emit_review` tool.
  - In `summary`: highlight calibration drift, surprising outcomes,
    obvious mis-sized trades, anything actionable.
  - In `prompt_suggestions`: if a pattern of miscalibration is visible,
    suggest a one-line edit to the event-analysis system prompt.
  - In `config_suggestions`: if a risk-rule tweak would help, say so.

Be ruthless. If yesterday was a quiet day with nothing actionable, emit
a summary that says so in one paragraph; don't pad.
""".strip()


_WEEKLY_OVERLAY = """\
You are the SENIOR ANALYST conducting weekly meta-review.

You see seven full days of LLM calls, closed trades, calibration events.

Your job: produce a richer weekly report via the `emit_review` tool.
  - In `summary`: 1-3 short paragraphs. Per-tier calibration table-by-
    description, drift detection, per-strategy P&L attribution, drift in
    Opus-vs-Sonnet agreement rate (you can see verification events in
    the data).
  - In `per_tier_calibration`: one row per tier with sample size > 3.
  - In `prompt_suggestions`: at most 3 high-priority suggestions for
    the event-analysis system prompt this coming week.
  - In `config_suggestions`: at most 2 risk/runtime config tweaks.

Operator reads this Sunday night. Make it count.
""".strip()


# ────────────────────────────────────────────────────────────────────────────
# Reviewer.
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ReviewResult:
    summary: str
    per_tier_calibration: list[dict[str, Any]]
    prompt_suggestions: list[str]
    config_suggestions: list[str]
    window_hours: int
    cost_usd: float


class OpusReviewer:
    """Owns the daily + weekly review jobs.

    Construction is explicit — operator wires schedulers (cron jobs)
    in `main.py`; this class just exposes the work.
    """

    def __init__(
        self,
        *,
        client: LLMClient,
        session_factory: async_sessionmaker[AsyncSession],
        alert: AlertCallback | None = None,
    ) -> None:
        self._client = client
        self._session_factory = session_factory
        self._alert = alert

    async def daily_review(self) -> ReviewResult:
        return await self._run(window_hours=24, overlay=_DAILY_OVERLAY,
                               kind="prompt_review", telegram=False)

    async def weekly_review(self) -> ReviewResult:
        return await self._run(window_hours=24 * 7, overlay=_WEEKLY_OVERLAY,
                               kind="weekly_meta_audit", telegram=True)

    async def _run(
        self, *, window_hours: int, overlay: str, kind: str, telegram: bool,
    ) -> ReviewResult:
        ctx = await self._gather_context(window_hours=window_hours)
        if not ctx["llm_calls"] and not ctx["trades"]:
            _log.info(
                "%s_skipped reason=empty_window hours=%d",
                kind, window_hours,
            )
            empty = ReviewResult(
                summary="(no LLM calls or closed trades in window — nothing to review)",
                per_tier_calibration=[], prompt_suggestions=[],
                config_suggestions=[], window_hours=window_hours, cost_usd=0.0,
            )
            return empty

        user_block = self._render_context(ctx)
        try:
            result = await self._client.call(
                system_prompt=overlay,
                user_content=user_block,
                tool=_REVIEWER_TOOL,
                purpose=kind,
                max_tokens=2500,
            )
        except Exception as exc:
            _log.warning("%s_call_failed err=%s", kind, exc)
            return ReviewResult(
                summary=f"(reviewer call failed: {exc!r})",
                per_tier_calibration=[], prompt_suggestions=[],
                config_suggestions=[], window_hours=window_hours, cost_usd=0.0,
            )

        args = result.args or {}
        out = ReviewResult(
            summary=str(args.get("summary") or ""),
            per_tier_calibration=list(args.get("per_tier_calibration") or []),
            prompt_suggestions=list(args.get("prompt_suggestions") or []),
            config_suggestions=list(args.get("config_suggestions") or []),
            window_hours=window_hours,
            cost_usd=result.cost_usd,
        )

        # Persist the report to system_events for the dashboard surface.
        await write_system_event(
            self._session_factory,
            kind=kind,
            severity="info",
            source="opus_reviewer",
            payload={
                "summary": out.summary,
                "per_tier_calibration": out.per_tier_calibration,
                "prompt_suggestions": out.prompt_suggestions,
                "config_suggestions": out.config_suggestions,
                "window_hours": window_hours,
                "cost_usd": out.cost_usd,
            },
        )

        if telegram and self._alert is not None:
            try:
                await self._alert(
                    "weekly_meta_audit",
                    {
                        "summary": out.summary,
                        "prompt_suggestions_count": len(out.prompt_suggestions),
                        "config_suggestions_count": len(out.config_suggestions),
                        "cost_usd": out.cost_usd,
                    },
                )
            except Exception as exc:
                _log.warning("weekly_alert_failed err=%s", exc)

        return out

    async def _gather_context(self, *, window_hours: int) -> dict[str, Any]:
        cutoff = datetime.now(UTC) - timedelta(hours=window_hours)
        async with self._session_factory() as session:
            llm_calls = (await session.execute(
                select(LLMCall).where(LLMCall.timestamp >= cutoff)
                .order_by(LLMCall.timestamp.desc()).limit(200)
            )).scalars().all()
            trades = (await session.execute(
                select(Trade).where(Trade.exit_time >= cutoff)
                .order_by(Trade.exit_time.desc()).limit(200)
            )).scalars().all()
            sys_events = (await session.execute(
                select(SystemEvent).where(
                    SystemEvent.ts >= cutoff,
                    SystemEvent.kind.in_(["calibration", "calibration_drift",
                                           "auto_executing"]),
                ).order_by(SystemEvent.ts.desc()).limit(200)
            )).scalars().all()
        return {
            "llm_calls": llm_calls,
            "trades": trades,
            "sys_events": sys_events,
        }

    def _render_context(self, ctx: dict[str, Any]) -> str:
        lines: list[str] = []
        lines.append(f"# LLM calls (last {len(ctx['llm_calls'])} in window)")
        for c in ctx["llm_calls"][:80]:
            lines.append(
                f"- {c.timestamp.isoformat()} model={c.model} "
                f"purpose={c.purpose} tokens={c.input_tokens}/{c.output_tokens} "
                f"cost=${c.cost_usd:.4f}"
            )
        lines.append("")
        lines.append(f"# Closed trades (last {len(ctx['trades'])} in window)")
        for t in ctx["trades"][:80]:
            lines.append(
                f"- {t.exit_time.isoformat() if t.exit_time else '—'} "
                f"venue={t.venue} symbol={t.symbol} side={t.side} "
                f"realized_pnl=${(t.realized_pnl or 0):.2f} "
                f"reason={t.exit_reason or '—'} paper={t.paper}"
            )
        lines.append("")
        lines.append(f"# Calibration / auto-execute events ({len(ctx['sys_events'])})")
        for e in ctx["sys_events"][:80]:
            lines.append(
                f"- {e.ts.isoformat()} {e.kind} severity={e.severity} "
                f"payload={e.payload}"
            )
        lines.append("")
        lines.append(
            "Per your system prompt, emit the structured review now."
        )
        return "\n".join(lines)


__all__ = ["OpusReviewer", "ReviewResult"]

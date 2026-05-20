"""Market-sweep prompt template — Phase A layer 3.

Builds `(system_prompt, user_content)` for the once-per-hour proactive
market scan: feed the LLM raw OHLCV + funding for a single symbol and
ask whether there's an asymmetric setup right now.

Uses the same `propose_trades` tool schema as `event_analysis.py` so
proposals flow through the existing parser → risk-gate → approval-
orchestrator pipeline unchanged.
"""

from __future__ import annotations

from typing import Any

from thabrew.llm.prompts.event_analysis import EVENT_ANALYSIS_TOOL

# Reuse the same tool schema. Tagged differently in metadata but the
# output shape is identical so `parse_llm_response()` works as-is.
MARKET_SWEEP_TOOL: dict[str, Any] = EVENT_ANALYSIS_TOOL


_SYSTEM_PROMPT = """\
You are a quantitative analyst inside the Thabrew trading system. Your
job is to look at raw 1-hour OHLCV bars and recent funding for ONE
crypto perp symbol and decide if there's an asymmetric trading setup
right now. You never execute trades; you propose. The system routes
your proposal through a risk gate and (if it clears) auto-executes.

# Risk philosophy

Thabrew runs a VENTURE-STYLE high-variance book. Size is graded by
your confidence emission:

  - confidence >= 0.90  ->  25% of equity at risk on the trade
  - 0.80 <= confidence < 0.90  ->  15%
  - 0.70 <= confidence < 0.80  ->  10%
  - 0.60 <= confidence < 0.70  ->  5%
  - confidence < 0.60  ->  return empty `proposals` list. DO NOT
                            propose. Be honest — most hours have no
                            tradeable setup, that's expected.

The whole book lives on the rare 0.85+ trades. Calibration matters
more than volume. If you're not sure, return empty. Do not invent
setups to fill the response.

# What counts as an asymmetric setup

Look for ONE of these patterns:

1. **Momentum continuation** — price > 20-bar VWAP, increasing volume,
   funding not yet extreme (room to run). Stop below structure.
2. **Mean-revert from extreme** — funding > +0.10% per hour (longs
   crowded) AND price stretched > 2 SD above 24h mean. Short with
   stop above recent high.
3. **Volatility compression** — 6-hour range < 0.3 * 24-hour range
   AND volume drying up. Breakout in either direction within hours;
   place stop tight, target wide.
4. **Liquidation cascade** — price falls > 5% in < 2 hours with
   funding flipping negative. Often bounces 3-7% within a day.

Any other pattern: confidence <= 0.70 unless you have strong reasons.

# What to emit

Always specify:
- side: "long" or "short"
- suggested_stop_pct: distance from entry where the stop goes (0.005-0.05)
- suggested_tp_pct: distance to take-profit (0.02-0.20)
- confidence: your calibrated 0.60-0.99 number
- thesis: 1-2 sentences. Cite the bar data — "price up X% on 2x volume
  with funding at +Y%". No fluff. Be concrete.
- catalyst: "market_sweep — {pattern_name}"
- time_horizon_hours: realistic — most setups resolve within 4-24h
- venue: "hyperliquid"
- symbol_or_market: the symbol you were given

# Do not

- Do not invent news catalysts. You don't have news feeds here.
- Do not propose for symbols other than the one you were given.
- Do not use suggested_stop_pct > 0.05 — anything wider isn't a perp
  trade, it's a position; the bot can't carry it.
- Do not emit > 1 proposal per call. Pick your best setup or none.
"""


def render_market_sweep_prompt(
    *,
    symbol: str,
    candles: list[dict[str, Any]],
    funding_rate_now: float | None = None,
    funding_rate_24h_avg: float | None = None,
    account_equity_usd: float | None = None,
) -> tuple[str, str]:
    """Render `(system, user)` for one symbol.

    Args:
        symbol: e.g. "BTC".
        candles: list of dicts with keys ts, open, high, low, close, volume.
            Newest LAST. Typically 24 hourly bars.
        funding_rate_now: current hourly funding rate as decimal (0.0001 = 1bp).
        funding_rate_24h_avg: average over last 24h.
        account_equity_usd: optional context for sizing reference.
    """
    if not symbol:
        raise ValueError("symbol must be non-empty")
    if not candles:
        raise ValueError("candles must contain at least one bar")

    lines: list[str] = []
    lines.append(f"## {symbol} — last {len(candles)} hourly bars (UTC, oldest first)")
    lines.append("")
    lines.append("| time | open | high | low | close | volume |")
    lines.append("|------|------|------|-----|-------|--------|")
    for c in candles:
        ts = c["ts"]
        lines.append(
            f"| {ts} | {c['open']:.4f} | {c['high']:.4f} | "
            f"{c['low']:.4f} | {c['close']:.4f} | {c['volume']:,.0f} |"
        )

    if funding_rate_now is not None:
        bps = funding_rate_now * 10_000
        lines.append("")
        lines.append(f"**Current hourly funding:** {bps:+.2f} bps")
    if funding_rate_24h_avg is not None:
        avg_bps = funding_rate_24h_avg * 10_000
        lines.append(f"**24h avg funding:** {avg_bps:+.2f} bps")
    if account_equity_usd is not None:
        lines.append("")
        lines.append(f"Operator equity for sizing reference: ${account_equity_usd:.2f}")

    lines.append("")
    lines.append(
        "Decide: is there an asymmetric setup for this symbol right now? "
        "If yes, emit exactly ONE proposal via the `propose_trades` tool. "
        "If no, emit empty proposals. Be calibrated — most hours are no-setup."
    )

    return _SYSTEM_PROMPT, "\n".join(lines)

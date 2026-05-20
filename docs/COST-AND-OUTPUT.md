# Pre-Live-Trading · Cost & Output Analysis

> **Purpose.** Everything the operator needs to make an informed go/no-go on
> flipping the paper dry-run and then the Phase-9 tiny-live tranche.
> Numbers come straight from the codebase, the foundation charter, and the
> phase ledger — no fabricated figures.
>
> **Read with:** `docs/00-foundation.md` (the charter above this), `docs/03-risk-rules.md` (the hard floors), `docs/07-build-phases.md → Phase 8 / 9 / 10` (the sequencing).

---

## 0. TL;DR (one screen)

| | **Test (paper dry-run)** | **Live (Phase 9 tiny-live)** |
|---|---|---|
| **Trading capital at risk** | **$0** (testnet + paper engine) | **$100 max** ($50–100 Hyperliquid + $30 Polymarket USDC + $5 MATIC gas) |
| **Anthropic spend (default cap)** | $0.25/day = ~$7.50/month | $0.25/day = ~$7.50/month |
| **Anthropic spend (charter default if cap raised)** | up to $5/day = ~$150/month | up to $5/day = ~$150/month |
| **X API spend** | **$0** (X feed not yet integrated; planned as metered research input only) | **$0** (same) |
| **Other infra** | DigitalOcean droplet ~$6/mo (already paid, runs collectors) | same droplet, same ~$6/mo |
| **Expected trade volume** | **~30 closed paper trades over 2–4 weeks** (Phase 8 acceptance floor) | **≥ 14 days of live trades** at the same cadence as paper |
| **Target P&L** | **Aggregate EV ≥ 0** across the window (positive but tiny) | **Live realized matches paper ±20% per strategy** (correctness gate, not a yield gate) |
| **Failure modes that stop the run** | Aggregate EV < 0, < 30 trades in 6 weeks, any risk-rail bypass, crash with state corruption | Any reconciliation error, > 20% paper-vs-live divergence, drawdown ≥ 25% in a single day, drawdown ≥ 60% from HWM (full halt) |
| **What unblocks scaling** | Phase 8 acceptance (`docs/07 → Phase 8`) | Phase 9 acceptance + 30 days stable → step up $100 → $250 (`docs/07 → Phase 10`) |

> The headline: **the largest controllable cost during both test and live is the LLM bill, not the trading capital.** A $100 stake at 60% halt = max $60 loss. The Anthropic budget at $5/day for the same month = $150. The hard cap below collapses inference to ~$7.50/month so the LLM bill is never the largest line.

---

## 1. Anthropic API · the only meaningful recurring cost

### 1a. Pricing table (canonical, from `src/thabrew/llm/client.py`)

| Model | Use | Input ($/MTok) | Output ($/MTok) | Notes |
|---|---|---|---|---|
| `claude-haiku-4-5` | **Default for live runs.** Cost-sensitive fallback. | **$1.00** | **$5.00** | ~5× cheaper than Sonnet. Cap-friendly. |
| `claude-sonnet-4-6` | Routine event analysis if cap raised. | $3.00 | $15.00 | Configured as `LLM_PRIMARY_MODEL` default in code — but the operator runbook uses Haiku via `.env` override. |
| `claude-opus-4-7` | **Manual weekly review only.** | $5.00 | $25.00 | Never used in the live loop — too expensive. Audit only. |

### 1b. Cost per LLM call (event-analysis path)

The router fires **one Anthropic call per surfaced news/social event that survives the pre-filter** (cheap classifier rejects obvious junk before the LLM is invoked). Typical sizes:

- Input tokens: ~3 000 (news payload + system prompt + minimal context history)
- Output tokens: ~400 (structured JSON proposal — symbol, side, confidence, stop, TP, thesis)

**Cost per call on Haiku** = (3 000 × $1/Mtok) + (400 × $5/Mtok) = **$0.003 + $0.002 ≈ $0.005**.

**Cost per call on Sonnet** = (3 000 × $3/Mtok) + (400 × $15/Mtok) = **$0.009 + $0.006 ≈ $0.015**.

### 1c. Daily call count (real-world expectations)

The scanner fires every **5 minutes** (`_DEFAULT_SCAN_INTERVAL_S = 5 * 60`), so up to 288 scans/day. **The vast majority short-circuit at the pre-filter** — only events with meaningful catalyst signals reach the LLM. Empirically (from the charter and ops profile):

| Daily news/social conditions | LLM calls/day | Cost/day (Haiku) | Cost/day (Sonnet) |
|---|---|---|---|
| Quiet market (no major catalysts) | **5–10** | $0.025–$0.05 | $0.075–$0.15 |
| Typical (1–2 macro events, ETF flows, normal news flow) | **15–30** | $0.075–$0.15 | $0.225–$0.45 |
| Active (CPI/FOMC week, ETF approval, listing news) | **40–60** | $0.20–$0.30 | $0.60–$0.90 |
| Pathological (false-positive runaway) | hard-capped — see §1d | hard-capped | hard-capped |

### 1d. Hard cap on LLM spend (the only one that actually matters)

`.env.example` ships with `ANTHROPIC_DAILY_BUDGET_USD=5.0`. **The operator-preferred override for both test and live is `0.25`** — the foundation charter explicitly treats this as a finite multi-month research resource, not a recurring opex.

| Setting | Hard cap | What happens when hit | Monthly ceiling |
|---|---|---|---|
| `ANTHROPIC_DAILY_BUDGET_USD=0.25` (recommended) | $0.25/day | Scanner stops calling Claude for the rest of the UTC day; emits a `system_event` of kind=`budget_halt`. **No trades happen** until tomorrow. | **$7.50/month** |
| `ANTHROPIC_DAILY_BUDGET_USD=5.0` (default if not overridden) | $5/day | Same behavior, larger ceiling. | $150/month |
| `LLM_HALT_THRESHOLD_MULTIPLIER` | 1.5× the daily cap before *full bot halt* (vs the per-day pause) | The whole bot halts; operator must restart with `--confirm-restart`. | n/a |

**Implication:** at the recommended $0.25/day cap, the LLM spend is **$7.50/month**. Across both the paper window (Phase 8, ~3 weeks) and the live tranche (Phase 9, ≥ 14 days), total Anthropic exposure is roughly **$8–$10** end-to-end.

### 1e. The ~$40 Anthropic credit (operator's actual budget)

Per charter §4, the operator has ~$40 of pre-paid Anthropic credit available. At the recommended $0.25/day cap, this lasts:

```
$40 ÷ $0.25/day = 160 days ≈ 5.3 months
```

That covers the entire paper-validation window + initial Phase-9 live tranche + early Phase-10 scaling steps with margin to spare. **The LLM bill is solved for the foreseeable future.**

If the cap is raised to the $5/day default, the credit lasts **8 days** — which is why the operator-preferred cap exists.

---

## 2. X API · the conditional cost

### 2a. Current state

`X_API_BEARER_TOKEN` exists in `.env.example` (commented out). **No X-API client is in the production code path.** The event scanner currently consumes:

- RSS / news feed payloads
- Polymarket Gamma + CLOB read-only APIs (free, no key)
- On-chain Polygon RPC for redemptions (free, public)

So **X API spend is $0 today, both test and live**, until someone integrates it.

### 2b. When X gets added (Phase 7 step 7 / Track C extension)

Per `docs/07-build-phases.md → Phase 7 step 7` ("remaining feed clients") + foundation §4: when integrated, X is treated as a **metered research input, not an always-on feed.**

Concretely:
- **Plan tier:** X API Basic ($100/month) or the operator's existing **~$40 credit** — operator confirms this is pre-paid in the foundation charter §4.
- **Quota:** ~10 000 tweet reads/month on the Basic tier. Used selectively for high-signal accounts (e.g. Whale Alert, FOMC live blogs) — NOT for general scraping.
- **Spend pattern:** $0 marginal during paper dry-run (no API calls). Activated only when Phase 7 step 7 lands AND the operator opts in. The dashboard's bottom-dock cell `X API today / $40 budget` is already wired to surface this when it comes online.

### 2c. The honest answer for live trading right now

> **X API doesn't factor into the cost calculus until Phase 7 step 7 — which is *after* the paper dry-run and *after* Phase 9 tiny-live.** When it comes online, it's bounded by the existing $40 credit (= ~5 months of light use) and never bills the operator on a recurring credit card.

---

## 3. Expected trade volume & sequence

### 3a. Per-strategy throughput

| Strategy | State | Signals per day (typical) | Closed trades per day (typical) |
|---|---|---|---|
| Strategy 1 — trend bot | **KILLED** | 0 | 0 |
| Strategy 2 — LLM event router (perps + asymmetric Polymarket) | **PRIMARY for paper + Phase 9** | 1–4 proposals | 0–2 entries (after risk filter) |
| Strategy 3 — Polymarket structural arb scanner | **DEPLOYED on VPS · 0 opportunities so far** (skeptical prior confirmed) | 0–1 per week | < 1/week realistically |
| Strategy 4 — memecoin sniper | **OFF** (`STRATEGIES_MEMECOIN_ENABLED=false`); off through Phase 9 | 0 | 0 |

**Aggregate expectation: ~1–2 closed trades per day** in normal conditions. The Phase-8 floor of **≥ 30 closed trades** therefore typically takes **2–4 weeks**, possibly up to **6 weeks** in a quiet news period (the per `docs/07 → Phase 8` extension clause).

### 3b. Trade sequence — what a typical paper day looks like

```
00:00 UTC                            ← daily-loss limit + LLM budget reset
00:05, 00:10, …, 23:55               ← scanner fires every 5 min (288 ticks)
                                       │
                                       ├── ~280 ticks: pre-filter says "no catalyst" → no LLM call
                                       ├── ~5–25 ticks: catalyst present → LLM call ($0.005 each on Haiku)
                                       │     │
                                       │     ├── confidence < 0.60 → rejected, no order
                                       │     ├── confidence ≥ 0.60 BUT risk filter rejects (e.g. drawdown,
                                       │     │   position count, isolation, etc.) → rejected, no order
                                       │     └── confidence ≥ 0.60 AND risk filter passes →
                                       │           ProposedOrder → operator approval via Telegram
                                       │             │
                                       │             ├── operator rejects → no order
                                       │             └── operator approves → ORDER PLACED
                                       │                                     stop + TP attached at entry
                                       │                                     bracket-watcher tracks
                                       │
                                       └── existing positions: stops/TPs may fire → trade closes
                                                                                    P&L booked
                                                                                    equity snapshot taken
```

**Operator touch-points:** Telegram approval cards. Without a tap, no order is placed. The operator can fully ignore the bot for a day and zero positions open — the worst that happens is signal cards pile up unread.

### 3c. Sequence to live (the explicit gate path)

```
NOW                       paper dry-run starts (just needs .env populated)
  │
  │  ~ 2–4 weeks (could stretch to 6) of paper trades
  │  · 30 closed trades minimum
  │  · aggregate EV ≥ 0
  │  · zero risk-rail bypasses
  │  · confidence calibration within ±15pp per tier
  ▼
PHASE 8 ACCEPTANCE        operator reviews paper record + dashboard /v2 KPIs
  │
  │  IF FAIL: stop, diagnose. DON'T fund a losing paper record. (charter §3a · falsification bar)
  │
  ▼
PHASE 9 TINY-LIVE         fund $50–100 Hyperliquid + $30 Polymarket USDC + $5 MATIC
  │                       flip --mode live
  │
  │  ≥ 14 days of live trades
  │  · live P&L within 20% of paper-equivalent (parallel paper run for comparison)
  │  · zero risk-rail bypasses
  │  · zero isolated-margin failures
  │  · no crashes / unhandled exceptions
  ▼
PHASE 9 ACCEPTANCE        operator manually verifies the first 3-5 live trades
  │
  ▼
PHASE 10 SCALING          $100 → $250 → $500 → $1000 → $2500 → $5000
  Each step needs:
  · 30 days stable performance at the prior level
  · Sharpe positive across the prior 30 days
  · no -40%-from-HWM intra-step drawdown
  · no persistent calibration drift
```

---

## 4. Position sizing — what each trade looks like in dollars

### 4a. Confidence-tier mapping (canonical, from `docs/03-risk-rules.md`)

| LLM-emitted confidence | Equity at risk per trade | At $100 equity | At $250 | At $1 000 | At $5 000 |
|---|---|---|---|---|---|
| < 0.60 | **REJECTED** | — | — | — | — |
| 0.60–0.70 | 5% | $5 | $12.50 | $50 | $250 |
| 0.70–0.80 | 10% | $10 | $25 | $100 | $500 |
| 0.80–0.90 | 15% | $15 | $37.50 | $150 | $750 |
| ≥ 0.90 | 25% | $25 | $62.50 | $250 | $1 250 |

**Important:** these are *risk-dollars at the stop*, not notional size. With leverage capped at 20× and isolated margin only, the worst-case loss per position is **bounded by the single-position margin cap = 40% of equity** (50% hard cap).

### 4b. Worst case under the hard floors

At a $100 Phase-9 tranche:

- **Worst single-position loss:** 40% of $100 = **$40** (single position hits stop + margin cap binds)
- **Worst-case if 5 stops fire same day:** 25% daily-loss halt fires first → trading stops at **$25 loss** for the day
- **Worst-case before bot halt:** 60% drawdown from HWM → trading stops at **$60 loss** total
- **Hard cap (non-overridable):** 70% drawdown → emergency flatten

At $100 the system **cannot lose more than $60 before halting itself**. The remaining $40 is unreachable without an operator manually restarting with `--confirm-restart` after diagnosing.

### 4c. Polymarket specifics (Phase 7.5 venue)

| Cap | Value | Notes |
|---|---|---|
| Per-position max | $100 default; **$15 in Phase 9** (configured via `risk.polymarket_max_per_position=15`) | At $100 tranche, default $100 cap would consume 100% in one bet — Phase 9 explicitly tightens this |
| Concurrent positions | 7 max | Hard cap |
| Total Polymarket exposure | ≤ 40% of active capital | i.e. $40 at $100 tranche |
| Minimum market 24h volume | $50k | Below this, exit slippage is unpredictable |
| Resolution window | 1 hour to 180 days | Outside this, fees / capital lock-up kill the edge |

---

## 5. Target profitability · what counts as "working"

### 5a. The right mental model

The system is **not** designed to earn yield from $100. Per charter §4, **$100 is the exam, not the engine.**

> "Real compounding requires more capital. That is a *future* operator decision, never a blocker to the research program now."

What we're measuring with the $100 tranche is **correctness of the live pipeline against the paper pipeline.** The dollar P&L is incidental.

### 5b. Per-phase target

| Phase | What "good" looks like | What "bad" looks like (stop signal) |
|---|---|---|
| Paper dry-run (pre-Phase 8) | 30+ closed trades, aggregate EV ≥ 0, calibration within ±15pp, zero crashes | EV negative, calibration drifts > 15pp from confidence, any risk-rule bypass logged |
| Phase 9 tiny-live | Live realized P&L within ±20% of parallel paper P&L, zero reconciliation errors, no isolated-margin slips | Live diverges > 20% from paper (a real bug, NOT to be papered over), drawdown > 60% from HWM, any unhandled exception |
| Phase 10 step 1 ($100 → $250) | 30 days stable performance, Sharpe > 0, no -40%-from-HWM intra-step DD | Trailing 30d DD > 40% → revert to prior level |

### 5c. Asymmetric Polymarket bets — the highest-EV slot (from `docs/02 → Strategy 2.7`)

The charter and strategy doc identify this as the highest-EV opportunity the LLM is positioned to find:

> EV calculation example: 30% × $1.00 − 70% × $0.15 = **+$0.195 expected per $0.15 spent → ~130% expected return per shot.**
>
> Even if true probability is overestimated by half (true = 15%, not 30%), EV remains positive: 15% × $1.00 − 85% × $0.15 = +$0.0225 per share.

These bets have **enormous variance** — most lose, the wins pay 5–10×. The book is designed to take many such shots, not to feel good after each one. **The operator must mentally accept a string of small losers between rare big winners** — abandoning the strategy during a normal cold-streak is the primary way this book dies.

---

## 6. Kill switches & halt conditions (already enforced in code)

These are hard-coded in `src/thabrew/risk/`. They cannot be bypassed without an explicit code change committed to the repo. They fire automatically:

| Trigger | Action | Reset |
|---|---|---|
| Daily loss ≥ 25% of day-starting equity | Daily trading halt | Auto-clear at next UTC midnight |
| Daily loss ≥ 30% (hard cap) | Bot halt | Manual restart with confirmation flag |
| Drawdown ≥ 60% from HWM | Full bot halt | Manual restart with confirmation flag |
| Drawdown ≥ 70% (hard cap) | Emergency flatten + halt | Manual restart with confirmation flag |
| LLM spend ≥ daily cap | Scanner stops calling Claude | Auto-clear at next UTC midnight |
| LLM spend ≥ 1.5× daily cap | Bot halt | Manual restart with confirmation flag |
| Risk-rule rejection (any reason code) | Reject the order, log to `risk_rejected` | n/a — working as designed |
| 60% portfolio drawdown HWM | Full halt | Manual restart |

The dashboard /v2 surfaces all of these in the retractable status dock (drawdown bar, daily-loss bar, LLM-today bar). The Telegram alerts also fire on each.

---

## 7. Operator go/no-go decision matrix

### 7a. Before flipping paper dry-run

| Check | Status |
|---|---|
| `.env` populated: `ANTHROPIC_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | ☐ Operator's hand |
| `TRADING_MODE=paper`, `HYPERLIQUID_TESTNET=true` | ☐ Operator's hand |
| `ANTHROPIC_DAILY_BUDGET_USD=0.25` (recommended) | ☐ Operator's hand |
| `LLM_PRIMARY_MODEL=claude-haiku-4-5` (recommended for cap-friendly use) | ☐ Operator's hand |
| **ROTATE the previously-exposed Anthropic key + Telegram token** (task #22) | ☐ **24h deadline; unconditional before any non-paper run** |
| `pytest -q` clean (currently 649/649) | ✅ |
| `ruff check .` clean | ✅ |
| Dashboard `/v2` paper + live both render 200 | ✅ |
| VPS collectors still running | ☐ Verify via `systemctl status thabrew-track-a` over SSH |
| 60% halt + 25% daily-loss + isolated-only + no-DCA-into-losers all enforced in code | ✅ |

When all green: `python -m thabrew.main --mode paper` from the project root. The dashboard's hero `PHASE 9 UNLOCK n/30` ticker starts moving.

### 7b. Before flipping Phase 9 live

| Check | Threshold |
|---|---|
| Closed paper trades | ≥ **30** |
| Aggregate EV across paper window | **≥ 0** |
| Per-tier calibration drift | within **±15pp** |
| Risk-rail bypasses logged | **0** |
| Unhandled exceptions during paper window | **0** |
| Operator personally reviewed `/v2 → § 02 Proposals` funnel | ☐ Manual |
| Polymarket per-position cap tightened to $15 | ☐ Set `risk.polymarket_max_per_position=15` in `.env` |
| Hyperliquid mainnet funded $50–100 | ☐ Operator deposits |
| Polymarket funded $30 USDC.e + $5 MATIC | ☐ Operator deposits |
| Memecoin sniper still OFF | ✅ (default) |

When all green: flip `TRADING_MODE=live`, `HYPERLIQUID_TESTNET=false`, `python -m thabrew.main --mode live`. **Manually verify the first 3–5 live trades end-to-end on the venue's UI.**

### 7c. Recurring monthly cost summary (operator's wallet view)

| Cost | Test (paper) | Live (Phase 9, $100 tranche) |
|---|---|---|
| Trading capital exposure | $0 (testnet) | up to $100 (hard-capped by halt at -$60) |
| Anthropic API (recommended cap, $0.25/day) | $7.50/month | $7.50/month |
| Anthropic API (charter default, $5/day) | up to $150/month | up to $150/month |
| X API | $0 (not integrated) | $0 (not integrated) |
| DigitalOcean droplet (already provisioned) | ~$6/month | ~$6/month |
| Telegram (free) | $0 | $0 |
| GitHub (free private repo) | $0 | $0 |
| **Realistic monthly total** | **~$14** | **~$14 + capital at risk** |

The operator has ~$40 Anthropic credit pre-paid, so the **first ~5 months of LLM spend is already covered.** The actual monthly cash burn during the paper + Phase 9 window is therefore **~$6 (the droplet).**

---

## 8. What this analysis is NOT

- It is **not** a guarantee the book will profit at $100. Charter §4 explicitly rejects that framing. The exam is correctness, not yield.
- It is **not** a substitute for reading `docs/00-foundation.md`. That charter is the layer above this; risk philosophy, autonomy↔approval reconciliation, and the falsification bar live there.
- It does **not** include the Phase-10 scaling spend ($100 → $250 → $500 → $1000 → $2500 → $5000). Each step is gated on 30 days of stable performance at the prior level; details in `docs/07-build-phases.md → Phase 10`. Anthropic spend at $0.25/day stays flat as capital scales — that's the whole point of the cap.
- It does **not** model black-swan-tier venue failures (Hyperliquid insolvency, Polymarket oracle dispute). These are not zero-probability — sizing the book at $100 of disposable capital is the answer the foundation charter chose.

---

## 9. References

- `docs/00-foundation.md` § 4 (Realistic expectations from $100), § 5 (Risk posture), § 7 (Six-month milestone)
- `docs/03-risk-rules.md` (confidence tiers, hard floors, halt thresholds, Polymarket caps)
- `docs/07-build-phases.md → Phase 8 / 9 / 10` (sequencing & acceptance criteria)
- `src/thabrew/llm/client.py` (canonical pricing table)
- `src/thabrew/config/settings.py` (default `LLM_PRIMARY_MODEL`)
- `.env.example` (default `ANTHROPIC_DAILY_BUDGET_USD=5.0`; operator override to `0.25`)
- `docs/STATE.md § 7` (pre-live audit checklist)

---

*Synced 2026-05 against repo `HEAD`. Update this doc whenever the pricing table, scan interval, confidence tiers, or phase ledger changes — those are the inputs the dollar figures here depend on.*

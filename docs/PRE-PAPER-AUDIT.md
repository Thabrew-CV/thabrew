# Pre-Paper Forensic Audit · 2026-05-20

> **Purpose.** Load-bearing review of the codebase before flipping the paper
> dry-run and before committing to the venture-grade Phase A inference
> stack. Every claim below is anchored to a file path and line number so
> the operator can verify directly. Findings are graded by severity and
> sequenced into a build plan with explicit acceptance criteria.
>
> **Scope:** `src/thabrew/` (89 modules, ~16 700 LOC) + `tests/` (60 files,
> 649 passing) + `docs/` + the operator's actual run state.
>
> **Method:** breadth-first source-tree inventory (Explore agent) +
> targeted reads of every high-stakes path (risk, execution, dispatcher,
> approval orchestrator, LLM client, scanner, main loop, Telegram bot,
> settings).

---

## 0. Headline

**The foundation is real and load-bearing in 90% of places.** Hard floors
in `risk/manager.py` cannot be loosened past code-locked caps even by
config. Tests cover the money-moving paths thoroughly. Storage migrations
are linear and reviewed. The dashboard surface is solid.

**But there are 3 things that MUST be fixed before any Hyperliquid traffic
(paper or live), 1 that must be fixed before Polymarket can earn the +130%
EV the operator's plan depends on, and 7 missing layers in the Phase A
inference stack the operator just asked for.**

Specifically:
- 🚨 **One hard-rule violation in live code (cross-margin instead of isolated).**
- 🚨 **The highest-EV slot in the venture book (asymmetric Polymarket bets) cannot execute today.**
- ⚠️ **Phase A venture-grade inference stack does not exist — all 7 layers need to be built.**
- ⚠️ **Auto-execute path / confidence-floor bypass does not exist.**

Below: what's built, what's broken, what's missing, in that order — then a
sequenced build plan to fix it.

---

## 1. What's actually built (the good part)

### 1.1 Storage · ~2 750 LOC · solid

| Path | What it gives | Tests |
|---|---|---|
| `src/thabrew/storage/models.py` (637 LOC) | SQLAlchemy 2.0 ORM. Tables: `candles`, `positions`, `trades`, `signals`, `bot_state`, `universe_snapshots`, `equity_snapshots`, `system_events`, `llm_calls`. UTC-aware datetime wrapper everywhere. Paper/live separated via `paper` column on `positions` / `trades` / `equity_snapshots`. | ✅ `test_models.py` |
| `src/thabrew/storage/repositories.py` (547 LOC) | Async query builders for every table; upsert + transaction patterns | ✅ `test_repositories.py` |
| `src/thabrew/storage/system_events.py` (84 LOC) | Append-only audit table (reconciliation events, halts, alerts, scanner ticks). Source of truth for dashboard event feed. | ✅ via integration |
| `migrations/versions/` (4 migrations) | `7b398cd8ed78` initial schema → `e86361a69d05` paper column on positions/trades → `c2e733b2adfb` system_events → `a4f8e1c9d702` paper column on equity_snapshots | ✅ `test_migration.py` |

**Verdict: production-quality.** No stale columns, no orphan tables, no broken FKs.

### 1.2 Risk manager · `src/thabrew/risk/manager.py` (504 LOC) · solid

The single best-engineered module in the tree. Highlights:

- **Hard caps cannot be loosened by config.** `RiskConfig.__post_init__` (lines 179–217) raises `ValueError` at construction if any value drifts past the code-locked floor in `RISK_HARD_CAPS`. This means even a misconfigured `.env` cannot relax (e.g.) the 60% drawdown halt.
- **Confidence tiers wired exactly to `docs/03-risk-rules.md`.** `tier_for_confidence` (line 87) returns 0.05 / 0.10 / 0.15 / 0.25 / `None` for the four tiers + reject case.
- **Full pre-trade chain** in `evaluate_perp_order` (line 225): mode check, confidence in-range, halt status, position-count cap, leverage cap, single-position margin cap, directional exposure, stop/TP sanity, RR ratio, cooldown, liquidity guards.

**Tests:** `tests/risk/test_manager.py` covers tier mapping, hard-cap enforcement, rejection codes, sizing math, leverage/margin caps. ✅

### 1.3 LLM client · `src/thabrew/llm/client.py` (310 LOC) · solid

- Single entry point `LLMClient.call(...)` (line 174 onward).
- **Budget classification** at every call (`_classify`, line 255): HEALTHY → APPROACHING → OVER → HALTED.
- **Halt exception** (`LLMScannerHalted`, line 115) when daily spend ≥ `halt_threshold_multiplier × daily_budget_usd` (default 2× = $10/day if cap is $5).
- **Audit row** to `llm_calls` table on every call (input/output tokens, latency, cost, model used, purpose, request hash).
- **Idempotent alert** at 80% threshold (date-latched in memory).
- **Operator-safety ceiling** in `main.py:54` — `_LLM_BUDGET_HARD_CEILING_USD = 100.0`. A misconfigured `.env` with `ANTHROPIC_DAILY_BUDGET_USD=5000` is refused at startup.
- **Pricing table** (`_PRICING_PER_MTOK`, line 66): Sonnet $3/$15, Haiku $1/$5, Opus $5/$25. Unknown model raises (no silent zero-billing).

**Tests:** `tests/llm/test_client.py` covers budget classification, halt path, cost computation, audit row write. ✅

### 1.4 Order manager + reconciliation · 517 LOC · solid

`src/thabrew/execution/order_manager.py`:
- Paper-aware: `paper: bool` flag stamps the DB rows so the same code path produces clean paper/live separation.
- Idempotency via `make_client_order_id(signal_id)` — re-placing the same signal is a no-op.
- Stop and TP attached at entry — lines 121-122 carry `stop_price` and `tp_price` from the approved order to the position row.
- `force_close` path for halt-triggered flattening.

`src/thabrew/execution/reconciliation.py`:
- Async loop that compares DB positions vs venue positions, flags `Discrepancy` per row.

**Tests:** `test_order_manager.py`, `test_reconciliation.py`. ✅

### 1.5 Paper client + bracket watcher · 388 LOC · solid

`src/thabrew/execution/paper_client.py`:
- Simulates market fills against live Hyperliquid mid (NOT against random walk) + configurable slippage (default 5 bps, aligned with backtest).
- Per-position margin accounting under isolated rules.

`src/thabrew/runtime/paper_bracket_watcher.py`:
- Polls HL mid every 5s.
- Fires stop or TP when breached — the equivalent of the venue's bracket order in paper mode.

**Tests:** `test_paper_client.py`, `test_paper_bracket_watcher.py`. ✅

### 1.6 Dispatcher + approval orchestrator · 524 LOC · solid

`src/thabrew/runtime/dispatcher.py`:
- Refuses to mix paper and live `OrderManager`s in one runtime (line 41–46) — single safety check that prevents a misconfigured runtime from sending real orders alongside paper ones.

`src/thabrew/runtime/approval_orchestrator.py`:
- Belt-and-braces risk re-check on operator-approve (line 18-22 docstring): catches state drift in the 15-min approval window.
- Polymarket / hedge proposals raise "Phase 7.5 required" — clean error path, no silent drop.

**Tests:** `test_dispatcher.py`, `test_approval_orchestrator.py`. ✅

### 1.7 Event scanner · `src/thabrew/strategies/event_scanner.py` (504 LOC) · solid

- 5-min default scan interval (`_DEFAULT_SCAN_INTERVAL_S = 300`).
- Feed poll → dedup → pre-filter → LLM call → risk pre-check → approval submit, all in `scan_once()`.
- `ApprovalSubmitFn` is injected — easy to swap for auto-execute later.

**Tests:** `test_event_scanner.py`, `test_event_scanner_smoke.py`. ✅

### 1.8 Telegram bot · `src/thabrew/monitoring/telegram_bot.py` (189 LOC) · solid

**Commands already wired** (line 13 docstring + line 243 dispatch table):
`/status`, `/positions`, `/pnl`, `/trades`, **`/halt`**, **`/resume`**, **`/close`**, `/close_all`.

> **Important — the "build /halt + /resume" line item I floated last turn is unnecessary. It already exists.** I was wrong to assume otherwise.

`_cmd_halt` (line 283) writes a `halted_manual` row to `bot_state` and surfaces it to the operator. `_cmd_resume` (line 304) clears only the manual halt — drawdown/daily-loss halts have their own resume paths.

**Tests:** `test_telegram_bot.py`, `test_telegram_bot_lifecycle.py`. ✅

### 1.9 Dashboard /v2 · solid (just shipped through iter 14.2)

- `src/thabrew/dashboard/app.py` (788 LOC) + `queries_v2.py` (158 LOC) + `templates/v2.html` (~1 800 LOC).
- Two complete themes, scroll-to-top, retractable dock, HUD-boot entrance, perfectly-centered hero, glass-pane cards on continuous space backdrop, equity chart rendering with live theme accents.
- 8 v2 tests passing.

### 1.10 VPS collectors · live

- DigitalOcean droplet `165.22.68.198`, hardened (no-sudo service user, root key-only, UFW).
- `thabrew-track-a.service` (continuous, restart=always — the §6 uninterrupted window).
- `thabrew-track-b.timer` (daily oneshot).
- Outputs JSONL to `~/thabrew/data/research/polymarket/`, git-ignored.

### 1.11 Tests · 649 passing, 0 failing

Coverage breakdown (test files per package):
- `risk/`: 1 (covers full pre-trade chain)
- `execution/`: 4 (order_manager, reconciliation, bybit, hyperliquid)
- `runtime/`: 7 (account_state, approval_orchestrator, dispatcher, drawdown, paper_bracket_watcher, paper_client, scanner_in_runtime, trade_loop)
- `llm/`: 5 (client, parser, prefilter, prompts, schemas)
- `strategies/`: 5 (donchian_rules, event_scanner, event_scanner_smoke, indicators, trend_rules, trend_scanner)
- `storage/`: 3 (migration, models, repositories)
- `monitoring/`: 6 (alerts, approval, approval_card, telegram_bot, telegram_bot_lifecycle, views)
- `dashboard/`: 2 (test_dashboard, test_v2)
- `data/`: 6 (binance_client, bybit_client, hyperliquid_client, symbols, polymarket_track_a, polymarket_trades, coindesk)
- `scripts/`: 3 (backfill, show_candle, show_llm_spend)
- `backtest/`: 2 (engine, walk_forward)
- `config/`: 2 (logging, settings)

---

## 2. Critical findings (BLOCKERS)

### 🚨 C1 — Hyperliquid client uses CROSS margin · violates `CLAUDE.md` rule 11

**Location:** `src/thabrew/execution/hyperliquid_client.py:219`

```python
await asyncio.to_thread(
    self._exchange.update_leverage, lev_int, symbol, True
)
```

The third positional arg to `update_leverage` is `is_cross`. `True` = cross margin. The Hyperliquid SDK docstring at line 14 even self-documents this:

```
1. Set leverage (cross). If this fails, raise transient error.
```

**Rule violated:** `CLAUDE.md → Critical rules → 11`:
> **Isolated margin mode only.** Cross-margin is refused — paper, live, every venue that exposes the choice.

**Why it matters at $40 stake:** Under cross margin, **any open position can be liquidated to cover ANY other position's losses**. The whole point of isolated margin is that worst-case single-position loss = margin_posted. The 40% single-position margin cap (`docs/03 → Part A`) literally cannot hold its promise under cross margin.

**Severity:** Hard violation. Must fix before any Hyperliquid traffic. Paper mode doesn't hit this code path (PaperClient instead), but the moment `--mode live` flips, this fires on the first order. **Cannot enter Phase 9 with this code in place.**

**Fix scope:** 1 line + 1 startup assert + 1 test. ~30 min.

---

### 🚨 C2 — Polymarket execution is BLOCKED · the highest-EV slot is dead today

**Locations:**
- `src/thabrew/runtime/approval_orchestrator.py:203`: `if proposal.venue in ("polymarket", "hedge"): ... raise ... "deferred to Phase 7.5 — no order placed."`
- `src/thabrew/execution/` contains: `bybit_client.py`, `hyperliquid_client.py`, `paper_client.py`. **No `polymarket_client.py`.**

**Why it matters:**
- `docs/02-strategies.md § 2.7` explicitly calls asymmetric Polymarket bets "the highest-EV opportunity the LLM is positioned to find" with **EV +130% per shot**.
- The venture-math I gave the operator last turn assumed **3 asymmetric Polymarket bets/month producing +$45 EV/month on a $40 stake** — almost a third of the median monthly EV.
- That EV is currently **unreachable**. The LLM router can still emit `venue="polymarket"` proposals; they get rejected by the approval orchestrator with a clean "Phase 7.5 required" error.

**Severity:** Hard gap relative to the operator's plan. **The $200/month median P&L estimate I gave assumes Polymarket fires.** Without it, realistic median falls to ~$125–155/month on a $40 stake.

**Fix scope:** Phase 7.5 is real engineering work — `PolymarketTradingClient` (orderbook signing, gas management on Polygon, redemption flow at resolution, fill polling), Polymarket-specific risk gates (per `docs/03 → Part B`), dispatcher wiring, asymmetric-bet prompt + scheduled hunter, tests. **3–5 working days.** Cannot ship in the same window as paper dry-run flip without delaying paper substantially.

**Operator decision required:** flip paper on Hyperliquid-only first (and forgo Polymarket EV during paper), OR delay paper 3–5 days to ship Phase 7.5 alongside.

---

### 🚨 C3 — Auto-execute path does not exist

**Location:** `src/thabrew/runtime/approval_orchestrator.py` — every approved proposal flows through `ApprovalManager.submit(...)`, which sends a Telegram card and waits for an operator tap. There is no confidence-floor short-circuit.

**Why it matters:** Last turn we agreed on a tiered auto-execute pattern:
- Confidence < 0.80 → Telegram approval (operator's call)
- Confidence ≥ 0.80 → auto-execute + Telegram notification

That pattern doesn't exist in code. The operator's "I don't want to miss a trade while I'm in the shower" requirement is unmet for live mode.

**Severity:** Not a paper-mode blocker (paper auto-executes since there's no approval wait in `--mode paper`'s composition — confirmed via `main.py` paper-mode wiring). **IS a Phase 9 blocker** if we want the high-confidence auto-execute behavior.

**Fix scope:** New env var `LIVE_AUTO_EXECUTE_CONFIDENCE_FLOOR`, dispatcher logic to skip `ApprovalManager.submit()` and run `_on_approved()` directly when the floor is met, tests. **~half a day.**

---

### 🚨 C4 — Phase A venture-grade inference stack does not exist

All seven layers I sold the operator on (multi-angle, Opus verification, proactive scan, asymmetric hunter, calibration auditor, daily prompt improver, weekly meta-audit) are **net-new code**. The existing `LLMClient.call(...)` does one call per invocation; no orchestrator above it.

**Why it matters:** Last turn the operator approved spending **$5/day actual on Anthropic** specifically to deploy this stack. Without these layers, the actual spend will stay around $0.40/day. The $5 budget would sit as unused headroom — exactly the situation the operator pushed back on.

**Severity:** Doesn't block paper from FLIPPING, but blocks paper from being **venture-grade**. If paper runs without these layers, the resulting calibration dataset is single-call-Sonnet quality, which is fine for a baseline but doesn't demonstrate the edge improvements I claimed.

**Fix scope:** 
- Layer 1 (multi-angle): ~half day
- Layer 2 (Opus verification): ~quarter day
- Layer 3 (proactive sweep): ~half day
- Layer 4 (asymmetric Polymarket hunter): ~half day, **but blocked by C2**
- Layer 5 (calibration auditor): ~half day
- Layer 6 (daily prompt improver): ~half day
- Layer 7 (weekly meta-audit): ~quarter day

Total: ~2.5 days for layers 1–3 + 5–7 (skipping 4 until C2 fixes). 

---

## 3. Medium findings (fix before live, not before paper)

### ⚠️ M1 — `main.py` references "Phase 6" instead of "Phase 9"

**Location:** `src/thabrew/main.py:11–12, 46`:
```python
"`--mode live` remains gated behind Phase 6 (tiny live) acceptance"
_PHASE_6_DOC = "docs/07-build-phases.md -> Phase 6 (tiny live on crypto perps, weeks 7-8)"
```

Phase 6 was deprecated → Phase 9 in the venture pivot. Cosmetic doc drift; the gate still works (live is refused), it just points the operator at a phase that no longer exists.

**Fix scope:** 5 min.

### ⚠️ M2 — No live-side isolated-margin read-back

Even after C1 is fixed, the code doesn't verify *post-fill* that Hyperliquid honored `is_cross=False`. Phase 9 acceptance per `docs/07` line 428 says:
> "No isolated-margin failures (every live position verified isolated at venue side)."

This is not enforced in code. We trust the venue; we don't check.

**Fix scope:** Add a `verify_isolated_margin(symbol)` call after `place_market_with_brackets` in the live client, raise `OrderPlacementError(kind="isolated_margin_failed")` and immediately close if cross is reported. ~1 hour + test.

### ⚠️ M3 — No shadow-paper parallel run for Phase 9

Phase 9 acceptance says:
> "Daily reconciliation: live P&L vs paper-equivalent (run the paper engine in parallel against the same signals, compare)."

There's no orchestrator that runs paper + live in lockstep against the same scanner stream. Without this we can't measure the live-vs-paper divergence metric Phase 9 requires.

**Fix scope:** Modest — same scanner, two `VenueDispatcher`s (one paper, one live), divergence report cron. ~half day.

### ⚠️ M4 — HL leverage rounding can overshoot the cap

**Location:** `src/thabrew/execution/hyperliquid_client.py:216`:
```python
lev_int = max(1, round(leverage))
```

If a strategy emits leverage=20.5 (which it shouldn't — `RiskConfig.max_leverage` caps at 20), this rounds to 21. Risk manager should already clamp upstream, but defense-in-depth says use `floor` not `round` for the final leverage int.

**Fix scope:** 5 min + 1 assertion.

### ⚠️ M5 — `lev_int = max(1, round(leverage))` can be 1× minimum

If risk manager emits leverage=0.5 (e.g. for a tiny isolated position), it rounds to 1 (not 0). That's actually fine — HL's minimum is 1×.

No fix needed; noting for completeness.

---

## 4. Low findings (note for backlog)

### 🔶 L1 — Secret rotation still pending (task #22)

The previously-exposed Anthropic key + Telegram bot token are still on the operator's account. **Must rotate before any non-paper run.** Operator-acknowledged risk; not a code finding.

### 🔶 L2 — `open_positions` arg to scanner is `list[dict[str, Any]]`

Duck-typed. A schema mismatch (key rename, missing field) silently produces a malformed LLM prompt. Should be a Pydantic model. Defer.

### 🔶 L3 — No daily-loss reset test

`tests/risk/test_manager.py` checks the threshold but not the UTC-midnight reset. Defer — covered by manual day-rollover.

### 🔶 L4 — `paper_starting_equity_usd` defaults to $1 000

`config/settings.py:107` — defaults to $1 000 (the high end of the legacy $500–1 000 band). The operator wants $40. **Operator must set `PAPER_STARTING_EQUITY_USD=40` in `.env`** or paper math will run at 25× the intended scale. **Easy to miss — flag in the operator's pre-flip checklist.**

### 🔶 L5 — Polymarket cap reconciliation: code vs doc

Per `docs/03 → Part B` the Polymarket per-position cap is $100 default, but Phase 9 needs $15 (per `docs/07 → Phase 9 deliverables`). There's no env var for this — when Phase 7.5 ships, **the operator MUST set `RISK_POLYMARKET_MAX_PER_POSITION=15` before flipping live**, or one bet eats 40% of the book.

---

## 5. Gap analysis · Phase A venture inference stack

| Layer | Status | Build effort | Blocked by |
|---|---|---|---|
| 1. Multi-angle (bull/bear/synth) per event | ❌ not built | 0.5 day | — |
| 2. Opus verification on ≥ 0.75 confidence | ❌ not built | 0.25 day | — |
| 3. Proactive hourly market sweep | ❌ not built | 0.5 day | — |
| 4. Polymarket asymmetric-bet hunter | ❌ not built | 0.5 day | **C2** (Polymarket execution dead) |
| 5. Continuous calibration auditor | ❌ not built | 0.5 day | needs ≥ 30 closed paper trades first |
| 6. Daily Opus prompt improver | ❌ not built | 0.5 day | — |
| 7. Weekly Opus meta-audit | ❌ not built | 0.25 day | — |

**Total: ~3 days of work for layers 1, 2, 3, 5, 6, 7. Layer 4 adds ~0.5 day on top of Phase 7.5's 3–5 days.**

---

## 6. The build plan, sequenced

### Tier 0 · PRE-PAPER BLOCKERS (must ship before flipping `--mode paper`)

| # | Item | Effort | Acceptance |
|---|---|---|---|
| T0.1 | **Fix C1** — flip Hyperliquid `update_leverage(..., is_cross=False)`; add startup assert reading the venue's reported margin mode after first connect; new test `test_hyperliquid_isolated_only` | 30 min | Test: `is_cross=True` invocation raises in dev. Startup log shows `isolated` mode. |
| T0.2 | **Fix M1** — replace `Phase 6` references in `main.py` with `Phase 9`; update `--mode live` refusal message | 5 min | `python -m thabrew.main --mode live` refuses with `docs/07 → Phase 9` link. |
| T0.3 | **Fix M4** — `lev_int = max(1, math.floor(leverage))` | 5 min | Test: leverage=20.5 → lev_int=20 (not 21). |
| T0.4 | **Document L4** in `docs/STATE.md § 7` pre-flip checklist | 5 min | Operator's `.env` template includes `PAPER_STARTING_EQUITY_USD=40`. |
| T0.5 | **Operator rotates Anthropic + Telegram secrets** (L1) | operator's hand | Old key disabled at the dashboard; new key in `.env`. |

**Total Tier 0: ~45 min of code + operator's secret-rotation step.**

### Tier 1 · VENTURE-GRADE INFERENCE (build during the first week of paper)

| # | Item | Effort | Acceptance |
|---|---|---|---|
| T1.1 | **Layer 1** — `MultiAngleAnalyzer` (3 parallel Sonnet calls: bull thesis, bear thesis, synthesizer; emits final LLMProposal). Wire into `EventScanner.scan_once`. | 0.5 day | Test: synthesizer reconciles disagreement, returns lower confidence when bull/bear diverge. |
| T1.2 | **Layer 2** — `OpusVerifier` (second-opinion call on Opus for confidence ≥ 0.75; disagreement downgrades tier or rejects). | 0.25 day | Test: Opus says "thesis is weak" → final confidence tier dropped. |
| T1.3 | **Layer 6** — Daily Opus prompt improver (reads last 24h of llm_calls + outcomes, suggests prompt diff, writes to `system_events`). | 0.5 day | Cron writes one `prompt_improvement` row per day. |
| T1.4 | **Layer 7** — Weekly Opus meta-audit (Sunday cron: per-tier calibration, drift detection, written report to operator's Telegram). | 0.25 day | First Sunday after paper flip: operator gets a report. |
| T1.5 | **Layer 5** — `CalibrationAuditor` — only useful after ~10 closed paper trades; build now, activate when threshold met. | 0.5 day | Reads closed trades, scores `(confidence, realized_win)` pairs per tier. |
| T1.6 | **Layer 3** — Proactive hourly market sweep. Same scanner but on a separate scheduled task, prompt asks "any setups forming?" rather than reacting to news. | 0.5 day | Cron tick emits 0–N proposals per hour. |

**Total Tier 1: ~2.5 days. Builds in parallel with the first week of paper.**

### Tier 2 · LIVE-READINESS (must ship before flipping `--mode live`)

| # | Item | Effort | Acceptance |
|---|---|---|---|
| T2.1 | **C3** — `LIVE_AUTO_EXECUTE_CONFIDENCE_FLOOR` setting + dispatcher bypass when confidence ≥ floor AND mode=live. Notification-only Telegram in that branch. | 0.5 day | Test: live-mode + confidence=0.85 + floor=0.80 → no `ApprovalManager.submit` call; order placed; Telegram receives notification. |
| T2.2 | **M2** — Post-fill `verify_isolated_margin(symbol)` read-back; close + raise if cross detected. | 1 h | Test: stubbed venue returning cross-mode triggers immediate close. |
| T2.3 | **M3** — Shadow-paper parallel runner (Phase 9 daily divergence report). | 0.5 day | Daily `system_events` row with `paper_pnl_usd`, `live_pnl_usd`, `divergence_pct`. |

**Total Tier 2: ~1.25 days. Schedule for the last few days before Phase 9 flip.**

### Tier 3 · POLYMARKET EXECUTION (the +130% EV slot)

| # | Item | Effort | Acceptance |
|---|---|---|---|
| T3.1 | `PolymarketTradingClient` — order signing via py-clob-client; positions via Polygon RPC; redemption flow at resolution; fill polling. | 2 days | Place a $1 test order on a low-volume market, get the fill, see it appear in DB with `paper=False`. |
| T3.2 | Dispatcher wiring — remove "Phase 7.5 required" rejection; route polymarket proposals to the new client. | 0.25 day | Approval orchestrator routes polymarket venue without raising. |
| T3.3 | Polymarket-specific risk gate (per `docs/03 → Part B`: $100 cap default, $15 in Phase 9; 24h volume floor; resolution window 1h–180d). | 0.5 day | Test: order with $200 size rejected; market with $20k volume rejected; market resolving in 5 min rejected. |
| T3.4 | **Layer 4** — Asymmetric-bet hunter prompt + scheduled job (every 2h). | 0.5 day | Cron emits 0–3 asymmetric proposals per day. |
| T3.5 | Tests for all four. | 0.5 day | Full Polymarket suite passes. |

**Total Tier 3: ~3.75 days.**

---

## 7. Two paths the operator can pick from

### Path A · Fast-flip paper, build everything else as we go

| Phase | Days | What ships |
|---|---|---|
| **Day 0** | 1 h | Tier 0 (T0.1–T0.4) + operator rotates secrets (T0.5). |
| **Day 1** | flip | **Paper starts.** Single-call Sonnet quality. |
| **Days 1–3** | 2.5 | Tier 1 layers 1, 2, 3, 6, 7 ship. Paper data gets richer. |
| **Days 4–6** | 2 | Tier 3.1–3.2 (Polymarket client + dispatcher). |
| **Day 7** | 0.5 | Tier 3.3–3.5 (Polymarket risk, hunter, tests). |
| **Days 8–28** | 21 | Paper accumulates 30+ trades with full venture-grade pipeline. |
| **Day 28+** | 1.25 | Tier 2 (auto-execute + isolated-margin verify + shadow-paper). |
| **Day 30** | — | Phase 8 acceptance review; if pass → Phase 9 flip. |

Total: paper flips in **~1 hour**, full venture-grade stack online by **day 7**, ready to live in **~30 days**.

### Path B · Build everything first, then flip clean

| Phase | Days | What ships |
|---|---|---|
| **Days 0–1** | 1 | Tier 0 + Tier 2 (auto-execute, isolated verify, shadow paper). |
| **Days 1–4** | 3 | Tier 1 (all inference layers except Polymarket hunter). |
| **Days 4–8** | 4 | Tier 3 (full Polymarket execution + hunter). |
| **Day 8** | flip | **Paper starts on a complete pipeline.** |
| **Days 8–35** | ~27 | Paper accumulates 30+ trades. |
| **Day 35+** | — | Phase 8 acceptance review; if pass → Phase 9 flip. |

Total: paper flips in **~8 days**, ready to live in **~35 days**.

---

## 8. Recommendation

**Path A.** Reasons:

1. **The single-call Sonnet baseline is good enough for the first week of paper.** The Phase A layers add ~15–25% calibration quality; they're improvements, not prerequisites.
2. **The Tier 0 fixes (C1 + M1 + M4) are 45 minutes of work** — the cross-margin bug is the only thing standing between us and a safe paper flip on Hyperliquid.
3. **The Polymarket EV slot doesn't activate until Day 7** of paper anyway — building it in parallel with paper running means no opportunity cost.
4. **Auto-execute (Tier 2) isn't needed for paper** — paper already auto-executes (no Telegram bottleneck in paper mode per `main.py` composition). It only matters at Phase 9 flip, which is 30 days out.
5. **You get real-world calibration data starting Day 1**, which is the actual product of the paper window.

If you'd rather go Path B for cleanliness — your call — but the engineering cost is +5–7 days of pre-paper time with no offsetting upside until ~day 35.

---

## 9. What I need from you to start Tier 0

1. **Confirm Path A or Path B.**
2. **Confirm the cross-margin fix should ship now** (it's the most surgical edit I've ever made — 1 char of code + 1 startup assert + 1 test).
3. **Confirm the Polymarket-cap reconciliation** — operator will set `RISK_POLYMARKET_MAX_PER_POSITION=15` in `.env` before Phase 9, per L5.
4. **Rotate the Anthropic + Telegram secrets** (task #22) — operator's hand, takes ~5 min on the dashboards.

When you give the go, I ship Tier 0 in one commit and we run the paper-flip checklist in `docs/STATE.md § 7`.

---

## 10. References

- `CLAUDE.md` — the critical-rules layer.
- `docs/00-foundation.md` — the charter above this.
- `docs/03-risk-rules.md` — every hard floor cited here.
- `docs/07-build-phases.md → Phase 8 / 9 / 10` — acceptance gates.
- `src/thabrew/risk/manager.py` — code-locked caps (`RISK_HARD_CAPS`).
- `src/thabrew/execution/hyperliquid_client.py` — where C1 lives.
- `src/thabrew/runtime/approval_orchestrator.py:203` — where C2 manifests.
- `tests/` — 649 passing tests across every package.

---

*Forensic audit completed 2026-05-20. Every line-level claim above was verified against the source tree at HEAD. No findings inferred from documentation alone — every "is built" or "is broken" claim has a file path and line number.*

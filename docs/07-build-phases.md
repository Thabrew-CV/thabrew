# 07 — Build Phases

Phased roadmap. Each phase has a goal, deliverables, and acceptance criteria. Don't move to the next phase until acceptance criteria are met. Skipping phases is how money gets lost.

---

## Current status (2026-05)

| Phase | State |
|---|---|
| 1 — Foundation | ✅ Complete |
| 2 — Trend strategy + backtest | ✅ Infra complete · ⚠️ Strategy 1 **KILLED** (documented negative result) |
| 3 — Risk + crypto execution | ✅ Complete — **Hyperliquid PASS**, **Bybit DEFERRED** (geofenced) |
| 4 — Telegram + monitoring | ✅ Complete |
| 5 — Paper trade (5a plumbing) | ✅ 5a plumbing complete · 5b **DEFERRED INDEFINITELY** (replaced by Phase 8) |
| 6 — Conservative tiny-live | ⛔ **DEFERRED INDEFINITELY** — superseded by Phase 9 (venture sizing). *Not "complete"; the conservative-sizing scope no longer matches the book.* |
| 7 — LLM event router | ✅ Steps 1–6b complete + tested · 🔜 step 7 (remaining feed clients) queued |
| 7.6 — Web dashboard | ✅ **Complete (2026-05).** 7.6a–c (structure) + 7.6d (`system_events`) + 7.6e (visual rebuild iter 4 through 14.2 — full /v2 surface with two-theme accent system, WebGL globe, HUD-boot entrance, glass-pane cards, parallax space backdrop, retractable dock, scroll-to-top, equity chart rendering). Browser-verified end-to-end. |
| Live LLM dry-run | 🔜 **Ready.** Plumbing built end-to-end. Operator-run when `.env` populated with `ANTHROPIC_API_KEY` + `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` + `ANTHROPIC_DAILY_BUDGET_USD=0.25` + `TRADING_MODE=paper` + `HYPERLIQUID_TESTNET=true`. |
| 7.5 — Polymarket | 🔜 Queued |
| 8 — Venture paper validation | 🔜 Queued (replaces calendar-driven 5b) |
| 9 / 10 / 11+ | 🔜 Future |

> Phase 6 note: the operator's running shorthand sometimes lists "6" among completed phases — that refers to the Phase 4 monitoring + Phase 5a plumbing that *scaffolded* the live gate. The numbered **Phase 6 (conservative tiny-live) is DEFERRED INDEFINITELY and replaced by Phase 9**, per the 2026-05 venture-book pivot. This table is the canonical record.

> **Foundation charter (2026-05) — `docs/00-foundation.md` is the layer above this roadmap.** Active near-term workstream (now post-7.6e):
> - **Research Track A** — structural-arb study + harness **built, live-validated, and DEPLOYED**. Continuous collector running on a DigitalOcean droplet as `thabrew-track-a.service` (the sustained §6 window).
> - **Research Track B** — pre-registered whale-persistence study + trade ingester **built and DEPLOYED**. Daily `thabrew-track-b.timer` accumulates rolling recent trades (acquisition only, frozen analysis plan).
> - **VPS deployment (LIVE)** — both collectors run on a DigitalOcean droplet (Hetzner blocked at signup); hardened (no-sudo user, root key-only, UFW). Doubles as the eventual live-bot host. Zero keys/capital on the box.
> - **Track C (LLM-router)** dry-run unblocked by 7.6e sign-off. Awaiting operator `.env` populate + `python -m thabrew.main --mode paper`.
> These tracks operationalise the charter's **falsification pipeline + paper tournament w/ bandit allocation** (`00-foundation.md §3a`). Phase 8 below is the trade-count-driven validation gate the tournament winner must clear; Phase 10's stepped scaling ($100→$250→…) is the post-proof capital path. **No phase was renumbered or skipped** — the charter governs *why/whether* capital flows, not the phase order.

---

## Phase 1 — Foundation (week 1)

**Goal:** Repo bootstrapped, data flowing in; backtest module itself lands in
Phase 2 on top of this foundation.

**Deliverables:**

- `pyproject.toml` with deps, ruff/mypy config, pre-commit hooks
- `src/thabrew/config/` — env loading, settings via Pydantic Settings; structlog logger
- `src/thabrew/storage/` — SQLAlchemy 2.0 async models, Alembic migrations, init script
- `src/thabrew/data/` — Hyperliquid client (read-only: candles, funding, universe), Bybit client via CCXT (read-only), symbol helpers
- Historical data backfill script — pulls N days of configured timeframes for top-N perps (default: 2 years × 15m+4h for top 30)
- Universe snapshot persisted to `universe_snapshots` table at backfill time
- Logger configured (structlog → JSON files)
- Basic pytest setup with smoke tests

**Acceptance:**

- `pytest` passes.
- `python -m thabrew.scripts.backfill --venue hyperliquid --days 730` completes; `candles` table has expected rows.
- `python -m thabrew.scripts.show_candle --venue hyperliquid --symbol BTC --timeframe 4h` prints the latest candle.
- Logs go to `logs/`, not stdout.

---

## Phase 2 — Trend strategy + backtest (week 2) — COMPLETE (infra) / DEFERRED (strategy)

**Goal:** Trend-following strategy implemented and validated on historical data.

**Outcome:**

- **Infrastructure: complete.** Vectorised backtest engine (4h entries, 15m exit-walking, faithful spec), walk-forward analysis, metrics + report generator, integrity-checked Binance backfill (4 years × top 30 × 4h+15m+1d), 163+ unit tests. All operational.
- **Strategy 1: deferred.** See `docs/02-strategies.md → Strategy 1` for the full set of variants tested (Spec / Tuned / No-trailing / Variant C / Variant D), the clean-data results, and concrete redesign directions for when we return to this. Neither EMA20-breakout nor Donchian + chandelier produced positive edge over BTC buy-and-hold on the 2022-04 → 2026-05 window. Both strategies execute correctly — failures are signal-quality, not implementation.

**Deliverables (built):**

- `src/thabrew/strategies/indicators.py` — EMA, RSI, ATR, SMA, true-range, all pure-numpy and unit-tested.
- `src/thabrew/strategies/trend_rules.py` — EMA20-breakout entry + exit rules (Strategy 1a-DEFERRED).
- `src/thabrew/strategies/donchian_rules.py` — Donchian-10 entry + chandelier-3 exit (Strategy 1b-DEFERRED).
- `src/thabrew/strategies/trend_scanner.py` — live wrapper (currently produces no signals because Strategy 1 is deferred; the wrapper itself works).
- `src/thabrew/backtest/engine.py` — EMA20-strategy simulator.
- `src/thabrew/backtest/donchian_engine.py` — Donchian-strategy simulator.
- `src/thabrew/backtest/loader.py` — DB → pandas with outlier clamping at read time.
- `src/thabrew/backtest/metrics.py` + `report.py` — summary stats + acceptance-criteria report.
- `src/thabrew/backtest/walk_forward.py` — rolling IS/OOS analysis.
- `src/thabrew/scripts/backtest.py` + `walk_forward.py` — CLIs.
- `src/thabrew/data/binance_client.py` — backtest-only Binance USDT-perp client.
- `src/thabrew/scripts/backfill.py` — extended with integrity-check filter at ingest (close-jumps > 50%, OHLC inconsistency, anomalous wicks, zero-volume).

**Acceptance status:**

- ✓ Backtest runs on a 4-year cross-symbol window.
- ✓ Trade-by-trade ledger reconciles to summary stats.
- ✗ No parameter set meets the criteria in `docs/02-strategies.md → Backtest acceptance criteria` for Strategy 1. Per the "do NOT proceed" clause, the strategy is **deferred** rather than deployed; phase work continues to Phase 3 (infrastructure) so that when a successor strategy is designed, the risk + execution stack is ready to host it.

**Next return to Strategy 1:** see redesign directions in `docs/02-strategies.md` — primarily wider Donchian lookback, multi-bar volume confirmation, pullback-archetype experimentation, and a crypto-only universe filter.

---

## Phase 3 — Risk manager + crypto execution layer (week 3) — COMPLETE (HL-only)

**Goal:** The dangerous bits, with tests. Crypto perps only at this phase.

**Deliverables (built):**

- `src/risk/manager.py` per `docs/03-risk-rules.md`. Handles perps rules. Polymarket-specific rules stubbed but not yet active.
- `tests/risk/` — comprehensive tests of every check + every reason code
- `src/execution/protocol.py` — `ExchangeClient` protocol
- `src/execution/hyperliquid_client.py` — full implementation incl. bracket orders, position fetch, cancel, WS user events. 5-sig-fig price rounding applied at every trigger point.
- `src/execution/bybit_client.py` — same, via CCXT. **Code complete and tested, dormant pending venue access** (see acceptance below).
- `src/execution/order_manager.py` — takes `ApprovedOrder`, places, tracks lifecycle, reconciles. Includes `force_close()` for manual halt path.
- Reconciliation loop every 60s.
- `src/thabrew/scripts/testnet_integration_check.py` — operator-facing tiny-order smoke test, refuses to run unless `*_TESTNET=true`.

**Acceptance status:**

- ✓ `pytest tests/risk/` covers ≥95% of risk manager branches.
- ✓ "Stop attachment fails" test confirms the entry is cancelled.
- ✓ **Hyperliquid testnet: PASS.** Real order placed, brackets attached at 5-sig-fig rounded prices, manual close clean, `trades` row correct, position record cleaned up.
- ✗ → DEFERRED **Bybit testnet: blocked at venue.** retCode 10024 + KYC_PROMPT_TOAST on every derivative order placement. Sri Lanka geofence on Bybit derivatives. Spot reads and testnet faucet work; trading does not. Code is complete and unit-tested but cannot be exercised end-to-end from this jurisdiction. Bybit is therefore **deferred as a deployment venue** — the client stays in the repo but is dormant until `BYBIT_API_KEY` is populated (operating-entity change, jurisdiction change, or unrestricted-region routing). See `docs/05-api-integrations.md → Bybit` for the activation path.
- ✓ Kill bot mid-trade, restart; reconciliation recovers state from exchange (verified on HL testnet).

**Net Phase 3 verdict: COMPLETE.** Hyperliquid is the sole live execution venue going forward. Trend-bot universe restricted to HL-listed symbols (see `docs/02-strategies.md → Strategy 1 universe`). The "backup venue" wiring exists but routes nothing in current deployment.

---

## Phase 4 — Telegram + monitoring (week 4)

**Goal:** Operator interface.

**Deliverables:**

- `src/monitoring/telegram_bot.py` — commands from `docs/05-api-integrations.md`
- Approval flow: callback handler, 15-min timeout, signal expiration
- `src/monitoring/dashboard.py` — `rich`-based terminal dashboard
- Heartbeat task — hourly status ping
- Alert routing — risk halts, reconciliation errors, LLM budget warnings, exchange errors → Telegram

**Acceptance:**

- Every documented command works from the operator's phone.
- Manual `/halt` halts; `/resume` brings it back only from `halted_manual`.
- Force a drawdown halt in paper mode; positions close, alert fires, bot refuses new signals.

---

## Phase 5 — Paper trade live (weeks 5–6)

**Goal:** Real signals, real execution path, fake money. Catch the bugs that don't show in backtest.

**Scope note:** `--mode paper` is the entire Phase 5 deliverable.
`--mode live` stays gated behind Phase 6 (tiny live) acceptance. The
Phase 4 scaffolding in `src/thabrew/main.py` already refuses both
modes with a Phase-5 pointer — Phase 5 fills in `--mode paper` only.
The `--mode live` branch continues to refuse with a Phase-6 pointer
until that gate opens.

**Deliverables:**

- `src/thabrew/execution/paper_client.py` — `ExchangeClient`-shaped paper venue. Fills simulated against the live HL order book top-of-book plus the same slippage parameter used in backtests (so paper P&L is directly comparable to expected live P&L). Maintains its own in-memory positions + bracket-trigger state. Honours the same Pydantic contracts as `HyperliquidClient`.
- `src/thabrew/execution/dispatcher.py` — `signal.venue` → live HL client OR paper client based on `--mode`. Strategies remain venue-agnostic; the dispatcher is the only place that sees the mode flag.
- `src/thabrew/runtime/account_state.py` — builder that constructs the `AccountState` snapshot the risk manager needs (equity, positions, open-order count, bot status from DB).
- `src/thabrew/main.py` — fill in `run_main_loop`, `run_scanner_dispatcher_loop`, `run_risk_to_order_manager`, `run_reconciliation_tick`, `run_telegram_polling`, `run_heartbeat`, `run_drawdown_halt_orchestrator`. All composed via `asyncio.TaskGroup`. Graceful shutdown on SIGINT/SIGTERM.
- Paper-mode trades written to `trades` with `paper=True`.
- Drawdown-halt orchestrator wired to the same code path manual halt uses (force-close every open paper position).
- Telegram bot + heartbeat run alongside; approval flow tested against paper venue.

**Watch for:** reconciliation across restarts, LLM cost matching expectations, signal frequency in expected range, no unhandled exchange API errors.

**Acceptance:**

- **Plumbing acceptance (gateable on this phase):** end-to-end paper signal path exercised with synthetic injected signals — `thabrew.scripts.inject_test_signal` produces a `ProposedOrder` that flows scanner → dispatcher → risk → order_manager → PaperClient → DB Position row. Brackets simulated, fill recorded, force-close clean, paper Trade row written. ≥3 distinct flows tested (entry-then-stop-hit, entry-then-tp-hit, entry-then-force-close).
- **Strategy-driven acceptance:** moved out of Phase 5 entirely. Phase 5b (calendar-driven) is DEFERRED INDEFINITELY; Phase 8 (trade-count-driven) replaces it. See below.
- ~~Operator approval flow tested with ≥5 real-time Telegram prompts.~~ — **Deferred to Phase 7.** The trend bot is fully automated and never asks for approval (`docs/02-strategies.md → Strategy 1`). The approval-flow infrastructure (`monitoring/approval.py`) is built and unit-tested but only gets wired into a live runtime when the LLM event router lands. Re-validate at Phase 7 acceptance.
- Kill-and-restart drill: paper positions persist via DB; reconciliation rebuilds in-memory state cleanly.
- Drawdown-halt orchestrator exercised in paper mode: force a 30% drawdown via injected equity snapshots, confirm bot transitions to `halted_drawdown`, all paper positions force-closed, alert fires.

---

## Phase 5b — Calendar-driven paper trial (DEFERRED INDEFINITELY)

> **STATUS: DEFERRED INDEFINITELY (2026-05).** The original Phase 5b
> ran 14 days of continuous paper trading driven by a
> medium-frequency strategy (Strategy 1 trend bot). With Strategy 1
> KILLED (`docs/02-strategies.md`), the system has no signal generator
> that produces enough trades to make a calendar-driven trial
> meaningful. Strategy 2 (LLM event router) is event-driven —
> signal count varies with the catalyst stream — so a "14 days × N
> trades/day" trial isn't the right validation shape for the venture
> book. The replacement validation is Phase 8: trade-count-driven
> rather than calendar-driven.

---

## Phase 6 — Tiny live under conservative sizing (DEFERRED INDEFINITELY)

> **STATUS: DEFERRED INDEFINITELY (2026-05).** Phase 6 was scoped
> around the original conservative-sizing book: $50–100 funded,
> 1%-per-trade trend signals, 14-day live shake-out. That scope no
> longer matches the live book. The replacement is Phase 9: tiny live
> under venture sizing, gated by Phase 8 paper validation.

---

## Phase 7 — LLM event router (CRITICAL PATH, next deliverable)

**Status:** Critical path. With Strategy 1 killed, the LLM event router is the only source of live signals; Phases 8 and 9 both depend on this phase shipping.

**Goal:** Build the venue-flexible event-driven strategy from spec (`docs/02-strategies.md → Strategy 2`). The asymmetric-Polymarket-bets sub-strategy is a first-class output of the router, not a Phase-7.5 add-on.

**Deliverables (incremental — each substep independently tested before the next builds on it):**

1. **LLM client + cost tracking** — `src/thabrew/llm/client.py`. Anthropic SDK wrapper, tool-use for structured output, every call written to `llm_calls` table, daily budget guard (`anthropic_daily_budget_usd`, default $5) → fall back to Haiku at 1× budget, halt LLM scanner at 2× budget. Telegram alert at 80% of cap.
2. **Prompt template** — `src/thabrew/llm/prompts/event_analysis.py`. Renders per `docs/02-strategies.md → Strategy 2 → LLM prompt structure`. Requires a calibrated `confidence ∈ [0, 1]` on every proposal (the risk manager consumes this directly). Golden-file tests verify the rendered string + the parsed-response shape without burning real API tokens.
3. **Feed clients** — `src/thabrew/data/feeds/{cryptopanic,coindesk,theblock,whale_alert,coinalyze}.py`. Each exposes `poll() -> list[FeedItem]`. Polymarket Gamma market-discovery feed lands here too (the LLM needs the candidate-market list to propose asymmetric bets).
4. **Pre-LLM filter** — small async function: dedup, age window (< 60 min), symbol/market relevance. Batches up to 20 items per LLM call.
5. **Event scanner** — `src/thabrew/strategies/event_scanner.py`. Orchestrates feeds → filter → LLM → post-filter → `ProposedOrder` per surviving proposal. Emits to the same `TradeLoop.process_signal` path Phase 5 already supports.
6. **Approval wiring** — `ApprovalManager` (built in Phase 4) registers each proposal, sends Telegram card via the existing `TelegramBot.send_approval()`, 15-min server-side timeout. On approval, the proposal flows through the risk manager → OrderManager. On rejection or timeout, the proposal is dropped with audit row.
7. **Tests** — `tests/llm/` for prompt/response golden files; `tests/strategies/test_event_scanner.py` for the scan-once orchestration with fakes; runtime test for the full approval roundtrip in paper mode.

**Acceptance:**

- Event scanner runs 7 days in paper mode; surfaces 1–5 actionable proposals per day.
- Operator approval flow tested with ≥5 real-time Telegram prompts (paper-mode approvals end-to-end: card sent, operator taps, position opens via PaperClient).
- Daily LLM cost ≤ $5 budget; cost tracking accurate to within 5% of Anthropic's billing.
- Asymmetric Polymarket bet path: at least 1 candidate market surfaced in the 7-day window with calibrated confidence ≥ 0.80 + full justification trail. (Polymarket *execution* is gated by Phase 7.5; Phase 7 produces the proposals, the dispatcher rejects Polymarket venue with a clear "Phase 7.5 required" error until that lands.)
- Risk-manager rejection visibility: rejected proposals (LOW_CONFIDENCE, INSUFFICIENT_LIQUIDITY, NO_AVERAGING, etc.) logged with reason codes; daily summary surfaced via `/status`.

### Operator runbook — live dry-run

> **Status: READY (2026-05).** Phase 7.6 + 7.6e shipped. Dashboard /v2
> instrumentation in place — the operator can observe the first live
> LLM calls through proper UI rather than `jq | tail` against the
> JSONL log. Operator flips the dry-run when `.env` is populated.

Before the 7-day acceptance trial begins, the first end-to-end run with real Anthropic tokens. Steps 1–6b of Phase 7 are complete and tested against stubbed responses; this is the first time real money (~$0.01–$0.05 worth of tokens) is spent.

**Required `.env` (or shell env) values:**

| Variable | Purpose | Required? |
|---|---|---|
| `ANTHROPIC_API_KEY` | Authenticates the LLM client. | Yes — scanner refuses to start without it. |
| `TELEGRAM_BOT_TOKEN` | Send approval cards to the operator. | Yes — scanner refuses without both Telegram vars. |
| `TELEGRAM_CHAT_ID` | Lock the bot to the operator's chat. | Yes. |
| `HYPERLIQUID_TESTNET` | Read client always uses mainnet (see `docs/05-api-integrations.md`); trading-side respects this. | Yes; `true` for the dry-run. |
| `ANTHROPIC_DAILY_BUDGET_USD` | Daily LLM cap. Default `5.0`. Hard ceiling `$100`. | Optional; defaults to spec. |
| `TRADING_MODE` | Must be `paper`. The Phase-6 `--mode live` gate refuses anyway. | Required for `--mode paper`. |

**Start command:**

```
.venv/Scripts/python.exe -m thabrew.main --mode paper
```

**Expected startup log signature (in order):**

```
llm_budget_active daily_cap_usd=5.00 alert_at=$4.00 over_at=$5.00 halt_at=$10.00 primary=claude-sonnet-4-6 fallback=claude-haiku-4-5
runtime_starting venues=['hyperliquid'] paper=True telegram=True scanner=True
trade_loop_starting ...
reconciliation_loop_starting ...
drawdown_orchestrator_starting ...
paper_bracket_watcher_starting ...
telegram_bot_started chat_id=<your-id>
event_scanner_starting feeds=['coindesk'] interval_s=300
```

If `scanner=True` is missing, one of `ANTHROPIC_API_KEY` / `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` isn't set. If `llm_budget_active` doesn't appear, the budget guard refused to start — check `ANTHROPIC_DAILY_BUDGET_USD`.

**Expected scan cadence:**

- One scan every 5 minutes (`event_scanner_starting interval_s=300`).
- Each scan calls Claude **at most once per batch**, and only when ≥ 1 item survives the pre-LLM filter. CoinDesk-only on the dry-run, so most scans will produce 1–3 fresh items; some 5-min windows may produce zero items → zero LLM calls.

**Expected cost profile (CoinDesk-only, no real news storms):**

- Per-call cost: ~$0.008–$0.012 (Sonnet at ~1k input + 400 output tokens per scan).
- Per-day cost: ~$2.30–$3.50 (12 scans/hour × 24h, assuming most have ≥1 item to evaluate; lower if some scans produce zero items).
- Quiet-news days will run well under $1. The $5 daily cap should never bind on a CoinDesk-only feed; if it does, that's a signal worth investigating (e.g. someone enabled debug-level retries).

Monitor cost during the run via `python -m thabrew.scripts.show_llm_spend` (prints today's spend, the current budget band, and the last 10 calls).

**Expected operator-facing surface:**

- Telegram approval card per surviving proposal, in the format pinned by `tests/monitoring/test_approval_card.py` (perp / polymarket / hedge templates). Each card carries `generated_at`, `expires_at`, `current_market_price`, computed sizing (clamped or uncamped).
- Card never appears for risk-rejected proposals (decision (i) — pre-check at scanner emit time). Rejection reasons surface in logs only.
- On approval: re-check runs, perp proposals route to `PaperClient`, position written with `paper=True`. Polymarket / hedge approvals raise the Phase-7.5 polite refusal.
- On reject / 15-min timeout / stale tap: the bot replies with a short acknowledgement.

**Stop conditions (any of these = stop the dry-run and investigate before resuming):**

1. **LLM cost trajectory exceeds expectation** — e.g. >$1 in the first hour, or any per-call cost > $0.05. Likely a token-bloat regression or a retry loop. Check `logs/thabrew-main.jsonl` for `llm_call` lines with unusual token counts.
2. **`llm_budget_approaching` alert fires unexpectedly** — at < 50% of expected daily cost, this likely indicates the daily-spend SQL query is broken, OR retries are accumulating.
3. **Scanner-halt fires (`LLMScannerHalted`)** — daily cap exceeded. Other strategies continue; LLM scanner pauses until UTC midnight. Investigate the cost trajectory; verify nothing is looping.
4. **Approval card shows malformed content** — broken Pydantic shape, missing fields, prompt-injection artefact in the thesis/catalyst text. Tap Reject, screenshot, restart with a fresh log.
5. **Paper position writes diverge from card-stated sizing** — e.g. card says "5x leverage / $2000 notional" but the Position row shows different numbers. This breaks the operator's trust contract; halt and diagnose.
6. **Any unhandled exception in `logs/thabrew-main.jsonl`** — `event_scanner_tick_failed` is recoverable (logged + skipped); anything else (especially TaskGroup-cancelled traces, asyncio exceptions, DB errors) deserves a halt.
7. **Telegram chat-id auth rejections logged** — `telegram_auth_rejected` indicates a misconfigured bot or a chat-id mismatch. Verify the chat ID matches `.env`.

**Clean shutdown:** `Ctrl+C` on Windows / SIGINT / SIGTERM elsewhere. The TaskGroup drains every task (scanner, telegram bot, reconciliation, paper watcher, drawdown orchestrator) before exit. Existing paper positions persist via the DB; restarting picks them up via `PaperClient.rehydrate_from_db()`.

**Success criteria for the dry-run (before extending to the 7-day acceptance trial):**

- At least one full scan-to-approval-to-fill cycle completed end-to-end.
- Cost profile within ~$0.05/hour ballpark of expectation.
- No items in the Stop-conditions list triggered.
- Telegram approval card content visually matches what the goldens render (no surprise field, no missing field).

---

## Phase 7.6 — Web dashboard (CRITICAL PATH, ahead of dry-run)

**Status:** Pivoted ahead of the live dry-run (2026-05). Reasoning: the dashboard is read-only against existing DB state and adds no failure surface to the live LLM/Telegram path. Building it first means when the operator runs the dry-run, they observe it through structured panels rather than tailing JSONL.

**Sub-phase progression (actual):**

| Sub-phase | Scope | State |
|---|---|---|
| 7.6a–b | FastAPI app, base layout, HTMX nav, queries skeleton | ✅ Done |
| 7.6c | Three views structured (Live / Proposals / Equity), demo-seed CLI, layout review | ✅ Done & ack'd |
| 7.6d | `system_events` table + persistence (ReconciliationLoop / AlertRouter / EventScanner write rows; bot-status panel reads them); latent `main.py` alert-wiring bugs fixed | ✅ Done & ack'd |
| 7.6e | Visual upgrade — hero KPI bands, ApexCharts (sparklines/funnel/donut/tier-bar), TradingView lightweight-charts equity curve, `?window=` chip rows, full-viewport-ish layout. **2026-05: superseded in-place by the operator-driven `/v2` rebuild — 11 iterations (4 → 14.2) culminating in a complete two-theme immersive console (WebGL globe, HUD-boot entrance, glass-pane cards on parallax space backdrop, retractable dock, scroll-to-top, equity chart rendering, perfect-centered hero).** Browser-verified at each pass. | ✅ **Done & accepted (2026-05).** |

The HTMX nav-stacking regression (duplicate `<nav>` on boosted swaps) was found and fixed during 7.6e with a `hx-select="#main-content"` + `outerHTML` swap and a per-view single-nav regression test.

**Goal:** Single operator-facing web console at `http://localhost:8080`. Read-only, local-only, no auth (chat-id-lock semantics on Telegram are the trust anchor; the dashboard's surface is one machine, one operator).

**Stack:** FastAPI + HTMX + Tailwind CSS (CDN) + Chart.js (CDN). No build step. No npm. The Tailwind CDN runtime is acceptable for a single-operator local console; if Phase 9+ moves the dashboard to a public-facing surface, that decision triggers a Tailwind build pipeline.

**Three views, polled every 10 seconds via HTMX:**

1. **Live ops** — what's happening right now. Bot status, equity + day P&L, open positions, pending Telegram approvals, latest LLM call, today's spend + budget band, recent feed activity.
2. **Proposals & trades** — historical record. LLM proposals (executed / rejected by risk / timed out), closed trades, with filters by date range / venue / status. Long thesis strings truncate with hover-expand.
3. **Equity & attribution** — performance analysis. Equity curve (line chart over `equity_snapshots`), drawdown ribbon, HWM overlay. Per-strategy / per-venue / per-confidence-tier P&L breakdowns. Win-rate + W/L summary stats.

**Deliverables:**

- `src/thabrew/dashboard/app.py` — FastAPI app + route definitions.
- `src/thabrew/dashboard/templates/` — Jinja2 templates (base + per-view + per-panel partials for HTMX swap targets).
- `src/thabrew/dashboard/queries.py` — read-only DB query functions, one per panel.
- `src/thabrew/scripts/dashboard.py` — `python -m thabrew.scripts.dashboard` launches uvicorn against the local DB.
- `tests/dashboard/` — view-rendering tests + query tests against in-memory SQLite.

**Acceptance:**

- Operator opens `http://localhost:8080`, sees all three views render against the current DB without errors.
- HTMX partials refresh on 10-second cadence without full-page reload.
- Mobile-responsive — readable on a phone via local network (operator's laptop running the bot, phone on same network).
- Read-only — no panel can mutate state; the route signatures enforce this.
- Time zones: UTC everywhere (no timezone-conversion bugs to debug; the spec already runs in UTC).

---

## Live dry-run (after Phase 7.6 acceptance)

The dry-run runbook above runs verbatim once 7.6 lands. The operator launches the dashboard alongside `python -m thabrew.main --mode paper` and observes the first live cycle through structured panels.

---

## Phase 7.5 — Polymarket integration (weeks 11–12)

**Goal:** Bring the third venue online. Read `docs/08-polymarket-integration.md` before starting.

**Prerequisites before starting:**

- Verify Polymarket access from operator's actual location (Sri Lanka — confirm not geofenced).
- Fund Polymarket primary wallet with **$30 USDC.e + $5 MATIC for gas**. Generate bot signer wallet, fund separately if using the dual-wallet pattern.
- Read `docs/08-polymarket-integration.md` in full.

**Deliverables:**

- `src/execution/polymarket_client.py` — wraps `py-clob-client`, implements `ExchangeClient` with Polymarket-specific extensions (no-leverage, no-stop semantics).
- `src/data/polymarket_markets.py` — Gamma API client, market discovery and metadata caching.
- Extend `src/risk/manager.py` to activate Polymarket-specific checks (rules 11–14 in `CLAUDE.md`).
- Extend `src/storage/` with `polymarket_positions` table per `docs/04-data-schema.md`.
- Update `src/llm/prompts/event_analysis.py` to enable Polymarket as a `venue` output. The dispatcher now routes accordingly.
- `src/strategies/polymarket_arb_scanner.py` — Strategy 3 from `docs/02-strategies.md`. Negative-spread arbitrage + cross-market inconsistency detection. Stale-price arb deferred to Phase 8.
- `src/scripts/redeem_resolved.py` — daily cron job to redeem winning shares from resolved markets.

**Acceptance:**

- Place a real order on Polymarket with $5 — buy YES on a low-stakes market with > 24h to resolution. Verify position appears in `polymarket_positions`, mark price updates, manual close (sell-back) works, P&L logged correctly.
- LLM venue routing tested: feed a known catalyst that the LLM should route to Polymarket; verify it does, operator approves via Telegram, position opens.
- Arb scanner runs 7 days in paper mode; either it finds opportunities (validate the math manually on first 5) or it finds none (acceptable — the edge is rare).
- Daily redemption script runs without errors on at least one resolved market.

---

## Phase 8 — Venture-book paper-trade validation (replaces calendar-driven Phase 5b)

**Goal:** Validate the venture book's realized edge over a sample large enough to be statistically meaningful, without artificially constraining to a calendar window.

**Scope:** Runs after Phase 7 ships (LLM event router operational + Phase 7.5 Polymarket execution wired) and continues until the trade-count floor is hit. Typical duration 2–4 weeks depending on catalyst frequency; could be longer in quiet news periods, shorter during active ones.

**What's measured:**

- Realized P&L per strategy (Strategy 2 perps, Strategy 2 Polymarket asymmetric, Strategy 3 arbitrage).
- Realized win rate per strategy.
- W/L ratio per strategy (average winner / average loser).
- Signal frequency per strategy per day.
- Confidence-tier calibration: for each tier, does the realized win rate roughly match the LLM's implied probability? (e.g. 0.85-confidence Polymarket bets should hit ~85% of the time, or the LLM is miscalibrated and the prompt needs tightening.)
- Per-tier P&L attribution.

**Acceptance:**

- **Trade-count floor: ≥ 30 closed trades across all strategies during the validation window.** Anything below this is sample-size-insufficient to judge realized EV.
- **Positive realized EV across the window** at the aggregate level. Per-strategy EV need not all be positive (one losing strategy is acceptable if the others compensate), but aggregate must be ≥ 0.
- **No risk-rule bypasses logged.** Every rejection has a reason code; every executed trade has a clean audit trail.
- **No paper-mode crashes or unhandled exceptions** during the window. Reconciliation across restarts is clean.
- **Confidence calibration sanity check:** realized win rate within ±15 percentage points of the average confidence per tier. Larger gaps trigger an LLM-prompt review before Phase 9.

If the trade-count floor isn't met inside 6 weeks, extend the window — don't proceed to live with under-sampled data. If aggregate EV is negative, **stop and diagnose before Phase 9**; do not fund a venture book with a losing paper record.

---

## Phase 9 — Tiny live under venture sizing (replaces conservative Phase 6)

**Goal:** First real-money exposure under the venture sizing policy. Confirms paper matches live across confidence tiers + per-position margin cap + drawdown halt path.

**Deliverables:**

- Switch `--mode live` (the CLI gate added in Phase 5).
- **Fund Hyperliquid with $50–100 only.** Polymarket: $30 USDC.e + $5 MATIC (asymmetric-bets sub-strategy is live, but at micro size — the per-position cap is $100 default which would consume a third of a $300 Polymarket budget per bet, so adjust the cap proportionally for this phase: `risk.polymarket_max_per_position=15` during Phase 9).
- Manually verify the first 3–5 live trades end-to-end: confidence tier applied, sizing math matches paper, stops attached, isolated margin set.
- Daily reconciliation: live P&L vs paper-equivalent (run the paper engine in parallel against the same signals, compare).
- **Memecoin sniper (Strategy 4) stays OFF** for Phase 9.

**Acceptance:**

- ≥ 14 days of live trading with the seed funding.
- Live realized P&L within reasonable variance of paper-equivalent (no systematic bias > 20% per strategy).
- No reconciliation errors that weren't operator-acknowledged.
- No risk-rule bypasses in logs.
- No isolated-margin failures (every live position verified isolated at venue side).

If Phase 9 surfaces a delta between paper and live behavior, **fix in paper, don't paper-over in live**. The whole point of paper is to catch this.

---

## Phase 10 — Full venture deployment + capital scaling

**Goal:** Grow capital deliberately as live results validate the book.

**Scaling steps:** $100 → $250 → $500 → $1000 → $2500 → $5000. Each step requires:

- 30 days of stable performance at the prior level.
- Aggregate Sharpe (across all strategies) positive over the prior 30 days.
- No -40%-from-HWM intra-step drawdown.
- No persistent confidence-tier miscalibration (the calibration check from Phase 8 stays live as a weekly report).

If at any step trailing 30-day drawdown exceeds 40% (note: tighter than the bot-halting 60%, because this is an *operator decision* gate, not a panic flatten), **revert to the prior capital level** and investigate.

**Deliverables in this phase:**

- Performance attribution reporting per strategy/venue/confidence-tier.
- Stale-price arbitrage in the Polymarket scanner (latency-sensitive; was originally Phase 8 in the old plan).
- Strategy 4 (memecoin sniper) opt-in toggle, once the operator decides whether the book has room for that style. Disabled by default.

---

## Phase 11+ — Enhancements (ongoing)

Once the venture core is stable and profitable enough to justify time:

- Postgres migration (when DB > 1 GB or query latency matters).
- Mean-reversion strategy on perps (would slot in as Strategy 5 under the same confidence-graded framework).
- Funding-rate arb on perps (delta-neutral spot+perp pairs).
- Improved LLM prompts with feedback loop (closed-trade outcomes refining prompts; confidence-calibration auto-tuning).
- Web dashboard (Phase 4 dashboard is terminal-only).
- Multiple sub-accounts on Hyperliquid (one per strategy, clean attribution).
- Kalshi integration if/when geographic access becomes possible.

These are explicit non-goals until the core (Phases 7–10) is profitable.

---

## Discipline notes

- **No phase-skipping.** The reason most retail bots blow up is skipping the validation phases. Phase 8 (paper validation under venture sizing) is non-negotiable before any real capital.
- **Drawdowns will happen — by design.** Venture-style sizing means individual trades can lose 40% of equity. The strategy-level acceptance criteria (Phase 8 + Phase 10) are designed so only *sustained* underperformance across the trade-count floor triggers a step-back. A single -40% trade is not failure; a 30-trade record of net-negative EV is.
- **The bot is not the only risk.** Operator discipline (not over-funding, not bypassing the system to ape a manual trade, not approving Telegram cards on gut feel rather than reading the LLM justification) matters as much as the code.
- **Document deviations.** If a parameter is changed mid-run, log the rationale in `CHANGES.md` (or the change-log section at the bottom of the relevant spec doc) so future-you knows why.
- **Polymarket is now a first-class venue, not a diversifier.** The asymmetric-bets sub-strategy of Strategy 2 expects Polymarket to be the highest-EV slot in many setups. If geographic access closes (operator location change), the LLM router falls back to perps-only and the asymmetric-bets slot goes idle — that's acceptable but it's a meaningful loss of book breadth.

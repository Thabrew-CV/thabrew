# Thabrew — Claude Code Context

> Read this file at the start of every session. Reference `/docs` for module-specific specs.

---

## Project identity

**Thabrew** is a personal, long-running, multi-strategy automated trading system spanning crypto perps and prediction markets. Operator: Dumidu Thabrew. Project namesake. Not a product, not a service — a single-operator system designed to grow a small starting capital while staying alive through drawdowns.

The name is the project. Throughout this repo, "Thabrew" refers to the entire system (engines + risk manager + execution + monitoring). In conversation and logs, you can refer to it as Thabrew, the bot, or the system interchangeably.

---

## Mission

Grow $500–1000 of starting capital systematically. The book is a **venture-style, confidence-graded** book — concentrated swings at high-conviction asymmetric setups, sized by LLM-emitted confidence (see `docs/03-risk-rules.md`), not a fixed-percent vol-targeting book.

> **Read `docs/00-foundation.md` first — it is the charter above this file.** It records the operator profile, the capital-follows-proven-edge doctrine, the falsification bar + paper-tournament/bandit mechanism, the upgraded risk philosophy, and the autonomy-vs-approval-hard-floor reconciliation. The **$500–1000 above is the aspirational design basis; the actual current tranche is $100 one-shot** ("exam, not engine" — see `00-foundation.md §4`). No rule or hard floor was changed by the charter.

Current strategy roster (see `docs/02-strategies.md` for the canonical spec). **⚠️ Roster reordered by the 2026-05-23 pivot — see the Status "PIVOT" box below before treating any of this as live:**

1. **Strategy 3 — Polymarket structural arbitrage scanner (NOW PRIMARY direction).** Pure-math negative-spread / cross-market mispricing hunt. No LLM, no prediction — risk manager approves and the bot executes deterministically. **The only validated edge (Track A).** Realistic: rare/slow. Live-small once the wallet is funded.
2. **Strategy 2 — LLM event router: FALSIFIED on HL perps (2026-05-23).** Predictive (LLM forecasts price/probability from public news). 0/7 live on Hyperliquid, −$8.32; HL trading paused. The **asymmetric Polymarket** sub-strategy rests on the same predictive premise → **paper-prove on the calibration scoreboard before any real money** (do NOT auto-fund). Full write-up: Status box + `docs/02-strategies.md → Strategy 2`.
3. **Strategy 4 — memecoin / early-listing sniper (OPTIONAL).** Off by default (`STRATEGIES_MEMECOIN_ENABLED=false`); opt-in no earlier than Phase 9/10.
4. **Strategy 1 — trend bot: KILLED.** Phase 2 backtests produced no edge over BTC buy-and-hold on a clean 4-year window across every variant tried (EMA20-breakout, Donchian+chandelier, tuned/no-trailing/Variant C/D). Implementation is correct — the signal has no edge. Removed from active rotation 2026-05. Full negative-result write-up in `docs/02-strategies.md → Strategy 1`.

> **The pattern across Strategy 1 + Strategy 2: PREDICTIVE strategies (forecast price from data) have shown no edge here. STRUCTURAL strategies (capture a mathematical mispricing) are the validated direction. Point the intelligence at finding structure, not at forecasting price.**

**Venues:** Hyperliquid is the **sole active crypto-perp venue**. Bybit is built + unit-tested but **DEFERRED** — derivatives geofenced from the operator's jurisdiction (Sri Lanka); dormant until `BYBIT_API_KEY` is populated (`docs/05-api-integrations.md → Bybit`). Polymarket is the third venue, integrated in Phase 7.5. Binance is **backtest-only** historical data (no keys, no funds, never a deployment venue).

This is a production system, not a one-off script.

---

## Who is doing what

- **Operator** (Dumidu): defines strategy parameters, approves LLM event proposals on Telegram, monitors performance, decides capital scaling.
- **Claude Code** (you, in this repo): implements Thabrew per these specs, writes tests, fixes bugs, extends features. Does NOT make discretionary trading decisions.
- **Claude API** (called by Thabrew at runtime): analyzes news/sentiment/on-chain context, returns structured JSON with venue selection. Never executes trades directly.

---

## Stack

| Layer | Choice | Notes |
|---|---|---|
| Language | Python 3.11+ | Async-first |
| Crypto exchange interface | CCXT + Hyperliquid Python SDK | **Active venue: Hyperliquid only.** Bybit code is built and tested but DORMANT — venue geofenced from operator's jurisdiction (Sri Lanka), see `docs/05-api-integrations.md → Bybit`. Activates automatically when `BYBIT_API_KEY` is populated. |
| Backtest data | Binance Public Data (CCXT, no auth) | **Backtest-only.** Binance is NOT a deployment venue. No API keys, no trading, no funds. Historical OHLCV only, used because of its multi-year clean perp history. Live trading remains HL/Bybit/Polymarket. |
| Polymarket interface | `py-clob-client` (official) | Plus direct Polygon RPC for on-chain operations |
| LLM | Anthropic Python SDK | `claude-sonnet-4-6` default; `claude-haiku-4-5-20251001` for high-frequency cheap calls |
| Data models | Pydantic v2 | All inter-module data |
| Storage | SQLite (Phase 1) → Postgres (Phase 4+) | |
| Notifications | python-telegram-bot | Approvals + alerts |
| Testing | pytest + pytest-asyncio | |
| Hosting | Hetzner VPS (CX22 or similar) | systemd services |
| Logging | structlog → JSON files | One file per component, all prefixed `thabrew-` |
| Secrets | `.env` (never committed) + systemd EnvironmentFile in prod | |

---

## Repo structure

```
thabrew/
├── CLAUDE.md                       ← this file
├── README.md
├── pyproject.toml                  ← package name: thabrew
├── .env.example
├── .gitignore
├── docs/
│   ├── 01-architecture.md
│   ├── 02-strategies.md
│   ├── 03-risk-rules.md
│   ├── 04-data-schema.md
│   ├── 05-api-integrations.md
│   ├── 06-deployment.md
│   ├── 07-build-phases.md
│   └── 08-polymarket-integration.md
├── src/
│   └── thabrew/                    ← Python package root
│       ├── config/                 ← settings, env loading
│       ├── data/                   ← market + news data fetch and cache
│       ├── strategies/             ← trend bot, event scanner, polymarket arb scanner
│       ├── llm/                    ← Claude API client + prompts
│       ├── risk/                   ← pre-trade checks + kill-switch
│       ├── execution/              ← venue clients (hyperliquid, bybit, polymarket)
│       ├── monitoring/             ← Telegram + dashboards + logging
│       ├── storage/                ← DB models + migrations
│       └── main.py                 ← entrypoint (run as `python -m thabrew.main`)
├── tests/
├── scripts/                        ← one-off CLI tools (backtests, redemptions, migrations)
└── logs/                           ← thabrew-main.jsonl, thabrew-risk.jsonl, etc.
```

---

## Critical rules — never violate

These are hard-coded constraints. Thabrew enforces them; Claude Code must not write paths that bypass them.

> **Risk philosophy:** this is a venture-style high-variance book. Concentrated positions in high-conviction asymmetric setups, sized aggressively by LLM-emitted confidence. The risk floors below cap *single-position blow-up* and *combined drawdown*, not per-trade volatility. The full sizing policy lives in `docs/03-risk-rules.md`; these are the constants no path may bypass.

**For all venues (hard floors regardless of risk mode):**

1. **The risk manager runs BEFORE any order is sent.** If pre-trade checks fail, the order is rejected. There is no override path in code.
2. **No live trading without paper-trade reconciliation passing.** Each new strategy goes paper → reconcile → tiny live → scale. No skipping steps.
3. **Code must refuse to average into a losing position.** No "DCA the dip" logic anywhere, on any venue.
4. **All API keys and secrets via `.env` or systemd EnvironmentFile.** Never committed, never logged.
5. **All API errors logged with full context.** Never silently swallowed.

**For crypto perps (Hyperliquid + Bybit):**

6. **Every perp trade has a stop loss attached at entry, never after.** Use exchange-native bracket/OCO orders.
7. **Position sizing is confidence-graded, not fixed-percent.** See `docs/03-risk-rules.md → Confidence-graded sizing`. Tiers (operator revision 2026-05): 0.60–0.70 → 8%, 0.70–0.80 → 20%, 0.80–0.90 → 25%, 0.90+ → 30% of equity at risk. Signals with confidence < 0.60 are rejected.
8. **Max single-position margin: 40% of equity** (hard cap 50%). Under isolated margin + no-liquidation-beyond-deposit, this bounds worst-case single-position loss to 40% of equity.
9. **Max 5 concurrent perp positions** (hard cap 7).
10. **Max 20x leverage** (hard cap 25x). Stop-attached-at-entry rule (rule 6) still applies regardless of leverage.
11. **Isolated margin mode only.** Cross-margin is refused — paper, live, every venue that exposes the choice.
12. **60% portfolio drawdown from high-water mark → full Thabrew halt** (hard cap 70%). Manual restart with explicit confirmation flag.
13. **Daily loss limit: 25% of day-starting equity → daily halt** (hard cap 30%). Auto-clears at the next UTC midnight.

**For Polymarket:**

14. **Max $100 per position; max 7 concurrent positions; total Polymarket exposure ≤ 40% of active capital.**
15. **Minimum market 24h volume $50k before entry.** Below this, slippage on exit is too unpredictable.
16. **Resolution date between 1 hour and 180 days.** Outside this range, fees or capital lock-up kill the edge.
17. **Behavioral stops only** — no exchange stops exist on Polymarket. Worst case is full loss of position cost. Size per rule 14.

If a future change appears to require relaxing one of these, stop and ask the operator in chat. Do not infer permission.

---

## Working principles for Claude Code

- **Read the relevant `/docs` file before touching a module.** `02-strategies.md` before signal code, `03-risk-rules.md` before risk code, `08-polymarket-integration.md` before any Polymarket-specific code.
- **Async by default for IO** — exchange calls, LLM calls, Telegram, DB writes, Polygon RPC.
- **Pydantic models for all inter-module data.** Typed contracts, not dicts.
- **Tests for `src/thabrew/strategies/`, `src/thabrew/risk/`, `src/thabrew/execution/`** — these are the modules that move money. The rest can be tested lighter.
- **No `print()` in production code.** Use the structured logger.
- **Small dependency surface.** Don't add libraries without justification. Audit new dependencies for typosquatting (especially relevant in the Polymarket ecosystem — see `08-polymarket-integration.md`).
- **Idempotency matters.** Order placement, DB writes, Telegram messages, Polymarket redemptions — design so a retry doesn't double-fire.
- **Venue-agnostic interfaces where possible.** Strategies emit signals; the execution layer routes to the right venue based on the signal's venue field.

---

## Don'ts

- Don't add new venues without updating `docs/05-api-integrations.md` and writing an integration test.
- Don't add new strategies without updating `docs/02-strategies.md` and running them through paper trading first.
- Don't relax a risk rule without explicit operator confirmation in chat.
- Don't mix the backtest path and the live-trading path. They share signal logic but execution paths are isolated.
- Don't write code that calls `claude-opus-*` models for routine inference — too expensive. Opus is for one-off analysis tasks only.
- Don't `npm install` or `pip install` an unaudited dependency, particularly anything Polymarket-adjacent. The ecosystem has had documented supply-chain attacks targeting trading bots.

---

## Pointers

- **`docs/00-foundation.md`** — **Charter above this file. Read first.** Operator profile, capital-follows-proven-edge doctrine, falsification bar + paper-tournament/bandit, upgraded risk philosophy, autonomy-vs-approval reconciliation, $100-vs-$500–1000 capital reconciliation.
- **`docs/01-architecture.md`** — System architecture, components, data flow.
- **`docs/02-strategies.md`** — Strategy specs: trend bot, LLM event router (with venue selection), Polymarket arb scanner.
- **`docs/03-risk-rules.md`** — Risk manager spec. Read before any work in `src/thabrew/risk/`.
- **`docs/04-data-schema.md`** — DB tables and Pydantic models (includes `polymarket_positions`).
- **`docs/05-api-integrations.md`** — Hyperliquid, Bybit, Polymarket, Anthropic, Telegram.
- **`docs/06-deployment.md`** — Local dev → Hetzner VPS, systemd, logging, secrets.
- **`docs/07-build-phases.md`** — Phased roadmap. Work through in order. Polymarket integration is Phase 7.5.
- **`docs/08-polymarket-integration.md`** — Polymarket-specific spec. Mandatory reading before Phase 7.5.
- **`docs/COSTING.md`** — **Two-projects doctrine.** Hyperliquid and Polymarket are separate books with separate capital + cost budgets (AI $5/day each; X API is a PM cost, $5 soft / $10 hard). Read before touching budgets, costs, or per-venue dashboard/reporting.

---

## Status

**⏸️ BOTH VENUES PAUSED/SHELVED (2026-05-24). HL event-router FALSIFIED (2026-05-23); Polymarket V2 automation BUILT + TESTED but BLOCKED UPSTREAM — shelved pending Polymarket's deposit-wallet API fix (auto-watcher live). Money safe (~$29 pUSD in the operator's wallet); no live trading on either venue.**

### ⛔ POLYMARKET V2 — built, blocked upstream, SHELVED (2026-05-24) — read before any PM work

The Polymarket sleeve was fully migrated to **CLOB V2** and is **built + tested (1043 passing)**: V2 SDK adapter (`py-clob-client-v2`), pUSD balance reads, on-chain CTF redeemer + POL gas preflight, resolution detection in the reconcile loop, PM-wallet drawdown/HWM risk basis (decoupled from the HL halt), and balance-aware arb sizing. Two earlier blockers were CLEARED — the funding/custody confusion, and the **geoblock** (solved by running from the operator's residential IP, not the datacenter VPS, which Polymarket 403s). The **final wall is upstream + out of our hands:**

- `py-clob-client-v2` (v1.0.1) **cannot mint API credentials for deposit/proxy wallets** — the CLOB `/auth/api-key` endpoint is ECDSA-only (no EIP-1271); ~15 OPEN issues (#70/#76 et al.). The operator's account is a MetaMask **deposit wallet** (`0x923E`, **signature_type 3**), squarely in the broken cohort.
- We reverse-engineered the working UI order (sig type 3, `maker==signer==0x923E`, ERC-7739 signature, L2 HMAC, `POLY_ADDRESS=EOA`) — but the only way to replicate it is with the **website's scraped session credentials**, which Polymarket **revokes when used outside the UI (401)**, risks an account freeze under their TOS, and trips safety guardrails. **That circumvention was abandoned (correct call).**
- **Decision: SHELVE PM live automation until Polymarket ships deposit-wallet API support.** A weekly **watcher** (`scripts/pm_v2_api_watch.py`, VPS cron, Mon 09:00 UTC) Telegram-pings the operator the moment issues #70/#76 close or a new SDK release lands → then resume the ready-built bot (re-add key, derive OFFICIAL creds, $1 test). `from_credentials` already accepts supplied/derived API creds for that day. Meanwhile: operator trades PM **manually** (his +46% edge is real — the UI works); the **$0 shadow scanner** + reconciler keep running on the VPS (controlled mode, `POLYMARKET_LIVE_EXECUTION_ENABLED=false`). Local dev-machine secrets wiped (keys + scraped creds). Full forensic trail: `docs/STATE.md`, `docs/POLYMARKET-V2-MIGRATION.md`, `docs/POLYMARKET-READINESS-AUDIT.md`.

---

**⏸️ HYPERLIQUID EVENT-ROUTER FALSIFIED + PAUSED (2026-05-23). Pivoted to Polymarket (structural-arb first, asymmetric bets paper-first) — see the V2 box above for where that landed.**

> Read `docs/00-foundation.md` (charter) and `docs/STATE.md` (live state) first — they are authoritative; this section is a summary.

### ⛔ THE PIVOT (2026-05-23) — read this before touching strategy code

**Strategy 2 (LLM event router) is FALSIFIED on Hyperliquid perps** — same fate as Strategy 1, but for a deeper reason. Live evidence: **7 closed trades, 0 real wins, −$8.32** (~12% of the tranche). *Not one trade ever reached its take-profit.* The losses were not bad luck or "too much volume" — they were systematic:

- Every thesis chased an **already-public, already-priced** catalyst (an RSS headline the market moved on minutes before our scan saw it). **Reacting to public news slower than everyone else is not an edge.**
- It repeatedly **entered after the move** (long *after* a 27% pop, short *after* a breakdown) → straight into mean reversion.
- It went **long into a falling market**, headline by headline, with **no regime/trend awareness.**
- A plausible LLM narrative is **not** a calibrated prediction. The AI is excellent at writing a convincing bull thesis for any coin; that is a different skill from forecasting price.

**The root lesson (load-bearing): the dividing line is PREDICTIVE vs STRUCTURAL, not HL vs Polymarket.** Predictive strategies (LLM forecasts price/probability from public info) have shown **no edge**. Structural strategies (capture a mathematical mispricing — Polymarket arb) are the only validated edge (Track A). **Polymarket *asymmetric/directional* bets rest on the SAME predictive premise that just failed — so they must be PAPER-PROVEN on the calibration scoreboard before any real money, not assumed.**

**The plan:** (1) HL trading paused (config: auto-execute off, market-sweep off, AI budget cut); operator flattens open positions via `/close_all`. (2) Polymarket becomes the focus: **structural arb live-small** once the wallet is funded (validated edge, realistic = rare/slow), **asymmetric/convex bets in paper/shadow mode first** — funded only after the scoreboard proves the AI's probability calls actually hit. (3) Capital preserved (~$61); no new unproven strategy gets real money before paper validation (the charter rule we skipped on HL).

Built & accepted (still valid):

- **Real-money pipeline proven end-to-end** on Hyperliquid mainnet — the full inference → risk → execution → reconciliation → journaling loop ran live as `thabrew-live.service` on the DigitalOcean VPS (`165.22.68.198`). The *machinery* works; the *edge* didn't. Open positions carry exchange-native stop + TP attached at entry (venue-side, survive any outage). **Auto-execute is now OFF (paused for the pivot).**
- **Phases 1, 3 (HL PASS / Bybit DEFERRED), 4, 5a, 7 steps 1–6b** — done. **Phase 2** closed as a negative result (Strategy 1 KILLED). **Strategy 2 (LLM event router) FALSIFIED on HL perps 2026-05-23** (0/7, −$8.32 — see the pivot box above). **Phase 7.5 Polymarket** fully built + **migrated to CLOB V2** (client, risk Part-B, arb scanner, executor, on-chain redeemer, resolution detection) — **SHELVED: blocked by Polymarket's upstream deposit-wallet API bug, not by us (see the V2 box above).**
- **Control Center (`/cc`)** — operator-driven rebuild, browser-verified. Five plain-English tabs: **Overview** (money hero + glance KPIs + interactive equity chart), **Trades** (open positions + closed journal), **Guardrails** (risk rails), **Usage** (AI activity + leads→trade funnel + cost breakdown + rejection reasons), **Playbook** (strategy + sizing ladder + "is the AI's confidence honest?" calibration scoreboard). Desktop wears v2's look (v2.html untouched); mobile is a bottom-tab app. A **Hyperliquid ⟷ Polymarket venue toggle** re-skins every tab. Equity chart = TradingView lightweight-charts (range filters, crosshair, trade markers, $X-start baseline, full-screen).
- **Cost controls (2026-05).** Relevance pre-filter ON (only news naming a traded coin reaches the LLM); `ANTHROPIC_DAILY_BUDGET_USD=5.0`; daily Opus prompt-improver off. **Haiku triage gate LIVE** (`LLM_TRIAGE_ENABLED=true`) — a cheap Haiku call screens fresh news before the expensive Sonnet multi-angle pass, so the bot stops going blind mid-day on budget; it also loosens the keyword pre-filter so Haiku (not a regex) judges relevance = wider, smarter intake. Hardened the live 24h-volume read (retries; a failed read can no longer masquerade as $0 liquidity and falsely reject liquid majors).
- **Sizing ladder raised (operator 2026-05): 8 / 20 / 25 / 30%** (was 5/10/15/25). Confidence is now **merit-based**: the multi-angle synthesizer no longer applies the flat mechanical disagreement penalty (avg / −0.10 / −0.15) that crushed every call into a 0.60–0.64 cluster — bull/bear are adversarial *by assignment*, so their disagreement is the expected default, not a signal. It judges whether the bull thesis survives the bear's *specific* objections and scores across the full 0.60–0.95 range. Hard caps (40% margin/position, 20x leverage, 5 concurrent, −25% daily / −60% drawdown halts) unchanged and still bind first.
- **Forensic fixes (2026-05-22, all live).** (1) **Liquidity floor $10M → $2M** (`min_perp_24h_volume_usd`) — the $10M floor falsely rejected liquid majors (BNB ~$7M/24h on HL) on our tiny tranche; the size-relative cap (0.5% of last-hour volume) remains the precise slippage guard. (2) **Reconciliation self-heal** — the loop now CLOSES stale local rows (phantoms when the exchange is flat + duplicate same-symbol fragments), debounced over 2 consecutive passes, DB-only (never touches the exchange), with audit event + Telegram alert; fixed the symbol-collapse bug that hid duplicate rows. (3) **Dust-fill guard + honest alerts** — the HL client rejects margin-starved partial fills below `HYPERLIQUID_MIN_ORDER_NOTIONAL_USD` ($5) instead of keeping a pointless dust position, and the "trade placed" alert now reports the ACTUAL filled notional (qty × entry), not the risk manager's intended size. (4) **`/close` + `/close_all` wiring fix** — the Telegram bot was built before the OrderManagers existed so those commands were dead ("no order manager registered"); now wired via `register_order_managers`.
- **Foundation charter** ACCEPTED (capital-follows-proven-edge, falsification bar, $100-exam-not-engine). **Research Tracks A/B** harnesses built + Track A live-validated. **VPS** hardened (no-sudo service user, key-only SSH, UFW, swap).

In flight / next (2026-05-24):

- **WAIT on Polymarket's upstream API fix** — the watcher (`scripts/pm_v2_api_watch.py`) Telegram-alerts when it lands; then resume the ready-built PM bot (official creds, $1 operator-present test, then small-real structural arb + paper-first asymmetric). Nothing to build until then.
- **Remaining PM hardening BEFORE any unattended run** (queued, not blocking the $1 test): #93 H2 (arb naked-leg guard) + M2 (read retries).
- **$0 shadow scanner** keeps running on the VPS (proving the structural edge appears live; so far: 0 opps — arb is rare/empty, as Track A predicted).
- **HL** stays paused (predictive engine falsified); no new perp trades.

Calibration reality (2026-05-23): tier_5 (0.60–0.70 conf) is **0 wins / 3+ recorded**, plus unrecorded HL closes — the predictive edge is empirically negative so far. This is *why* HL was paused. The PM *asymmetric* path shares that premise → paper-first when PM resumes.

Test / lint baseline:

- `pytest -q` → **1043 passing**, 0 failing.
- `ruff check src tests` → clean.

See `docs/STATE.md` for the full resume path and `docs/07-build-phases.md` for per-phase detail.

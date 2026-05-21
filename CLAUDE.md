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

Current strategy roster (see `docs/02-strategies.md` for the canonical spec):

1. **Strategy 2 — LLM event router (PRIMARY).** Claude monitors news/social/on-chain data, decides the best venue per catalyst, surfaces structured proposals to the operator on Telegram for approval. Covers directional perps (Hyperliquid) **and** asymmetric Polymarket bets (the asymmetric-bets sub-strategy is a first-class router output, not a diversifier).
2. **Strategy 3 — Polymarket structural arbitrage scanner.** Pure-math negative-spread / cross-market mispricing hunt. No LLM, no approval — risk manager approves and the bot executes deterministically. Lands with Phase 7.5.
3. **Strategy 4 — memecoin / early-listing sniper (OPTIONAL).** Off by default (`STRATEGIES_MEMECOIN_ENABLED=false`); opt-in no earlier than Phase 9/10.
4. **Strategy 1 — trend bot: KILLED.** Phase 2 backtests produced no edge over BTC buy-and-hold on a clean 4-year window across every variant tried (EMA20-breakout, Donchian+chandelier, tuned/no-trailing/Variant C/D). Implementation is correct — the signal has no edge. Removed from active rotation 2026-05. Full negative-result write-up in `docs/02-strategies.md → Strategy 1`.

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

---

## Status

**Foundation accepted · VPS collectors LIVE · dashboard /v2 visual pass done · ready for live LLM dry-run (2026-05).**

> Read `docs/00-foundation.md` (charter) and `docs/STATE.md` (live state) first — they are authoritative; this section is a summary.

Completed and accepted:

- **Phases 1, 3 (Hyperliquid PASS / Bybit DEFERRED), 4, 5a, 7 steps 1–6b** — done. **Phase 2** closed as a documented negative result (Strategy 1 KILLED, `docs/02-strategies.md`). **Phase 7.6 a–d** done & ack'd.
- **Phase 7.6e dashboard /v2** — operator-driven visual rebuild, iter 4 through 14.2, all browser-verified. Two-theme accent system (paper #00ffff / live #ff8a00) wired through every surface via `--accent` tokens. Hero centered on first load via 100vh overlapping the glass header. WebGL globe with scroll-driven rotation. Retractable status dock (collapsed by default, persisted to localStorage). Scroll-velocity warp-lines. Lenis smooth scroll. Translucent glass-pane cards on a continuous space backdrop (140 stars across 3 parallax depths + slow nebula + sparse shooting stars). Themed scroll-to-top capsule. Equity chart uses literal hex / rgba colors (lightweight-charts is canvas-based and cannot parse CSS vars). All v2 test markers passing.
- **Foundation charter (`docs/00-foundation.md`) ACCEPTED.** Capital-follows-proven-edge doctrine, falsification bar + paper-tournament/bandit, upgraded risk philosophy, autonomy↔approval reconciliation, $100-tranche vs $500–1000-aspirational. **No risk rail or hard floor changed.**
- **Research Track A** structural-arb harness built **and live-validated** end-to-end vs Polymarket (first slice `opportunities=0` — confirms the skeptical prior). **Track B** trade ingester built (acquisition only; pre-registration discipline). `docs/08` stale caps reconciled to canonical `docs/03`.
- **VPS collectors DEPLOYED and LIVE** on a DigitalOcean droplet (Hetzner pivot — fraud/ID review). Hardened: unprivileged no-sudo service user, root SSH key-only, password auth disabled, UFW SSH-in + outbound, 2 GB swap. Two systemd units: `thabrew-track-a.service` (continuous, restart=always — the uninterrupted §6 window) + `thabrew-track-b.timer` (daily). JSONL outputs land in `~/thabrew/data/research/polymarket/` (VPS-local, git-ignored). No secrets on the box. See `docs/STATE.md` for the exact IP/auth flow.

In flight:

- **Live LLM dry-run.** Plumbing built end-to-end. Needs `ANTHROPIC_API_KEY` + `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` populated in `.env`, plus `ANTHROPIC_DAILY_BUDGET_USD=0.25` (operator-preferred hard cap, well below the foundation's $5 default). Trades only `paper` (`TRADING_MODE=paper`, `HYPERLIQUID_TESTNET=true`) — zero real-money risk. Awaiting the operator to flip `python -m thabrew.main --mode paper`.

Queued (in order):

- Phase 7 step 7 (remaining data feeds beyond news/social) → Phase 7.5 Polymarket integration → Phase 8 venture paper validation (trade-count gate, not calendar) → Phase 9 tiny-live unlock once paper tournament clears.
- Track A/B analysis harnesses (pure compute on collected JSONL) → §3a paper tournament feed into Phase 8.

Test / lint baseline:

- `pytest -q` → **649 passing**, 0 failing.
- `ruff check .` → clean.

See `docs/STATE.md` for the full resume path and `docs/07-build-phases.md` for per-phase detail.

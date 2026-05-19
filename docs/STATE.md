# STATE — cross-machine resume pointer

> **Purpose.** This file is the single place a returning operator (or a
> fresh Claude Code session on a new machine) reads first to understand
> where the build is, what's deferred and why, and exactly how to bring
> the system back up. It is intentionally short and operational. The
> canonical specs live in `docs/0X-*.md`; the phase ledger lives in
> `docs/07-build-phases.md`; project rules live in `CLAUDE.md`.
>
> Last synced: 2026-05 (foundation accepted; Track A/B harnesses built;
> **collectors DEPLOYED & LIVE on a VPS** — Track A 30-day window now
> running uninterrupted).

---

## 1. Where we are

**Phase 7.6e — web-dashboard visual upgrade, in progress.**

- Done & accepted: Phases 1, 3 (Hyperliquid PASS / Bybit DEFERRED), 4,
  5a (paper plumbing), 7 steps 1–6b. Phase 2 closed with a documented
  negative result (Strategy 1 KILLED). Phase 7.6 a–c (dashboard
  structure) + 7.6d (`system_events` persistence) done & ack'd.
- In flight: **Phase 7.6e**. Structural work done and the visual
  contract ack'd by the operator. The polish pass (P1 rich demo seed,
  P2 `/live` drawdown tile, P3 `/equity` KPI hero band, plus window
  chip row on `/live`, donut-legend tightening, responsive sanity, new
  tests) is **implemented and committed (`4902d08`)** but is **pending
  operator lock-confirmation** of the three views. Treat the polish
  pass as *not yet accepted* until the operator signs off — do not
  re-implement it; it exists in the tree.

- **Foundation charter ACCEPTED (2026-05):** `docs/00-foundation.md`
  is now the layer above `CLAUDE.md`. Codifies the operator profile,
  capital-follows-proven-edge doctrine, falsification bar + paper
  tournament with bandit allocation, the upgraded risk philosophy, the
  $100-current-tranche vs $500–1000-aspirational reconciliation, and
  the autonomy-vs-approval-hard-floor reconciliation. **No risk rail or
  hard floor changed** (60% halt kept by explicit operator override,
  Claude dissent on record). Active research workstream: **Track A**
  (structural-arb math study) and **Track B** (pre-registered
  whale-persistence study) — both zero-cost, no keys, parallel to the
  7.6e gate. Track C (LLM-router) held pending inference hard-cap +
  7.6e sign-off.

- **Research harnesses BUILT (2026-05):**
  - **Track A** structural-arb recorder (`scripts/record_polymarket_arb.py`
    + read-only `data/polymarket_gamma.py` / `data/polymarket_clob.py`)
    is built **and live-validated end-to-end** against Polymarket
    (2000 markets paged, eligibility + full §3 friction model applied;
    first slice `opportunities=0` — pairs cost ~$1 pre-friction,
    confirming the Track A §0 skeptical prior). 15 fixture tests.
  - **Track B** trade ingester (`scripts/ingest_polymarket_trades.py`
    + read-only `data/polymarket_data_api.py`) built; **acquisition
    only, no analysis** (pre-registration discipline). 3 fixture tests.
    Data source = no-key public Data API (no operator to-do).
  - `docs/08` pre-pivot Polymarket caps reconciled to canonical
    `docs/03 → Part B` (commit `1342107`).
  - **Collectors DEPLOYED & LIVE (2026-05):** the two read-only,
    secret-free collectors run on a **DigitalOcean** droplet
    (`165.22.68.198`, Ubuntu 24.04, hardened: unprivileged no-sudo
    `thabrew` user, root SSH key-only, password auth disabled, UFW
    SSH+outbound, 2 GB swap). Access: `ssh -i ~/.ssh/thabrew_vps
    thabrew@165.22.68.198` (root@ for admin, key-only). Repo pulled via
    a read-only GitHub **deploy key**. Two systemd units:
    `thabrew-track-a.service` (continuous, Restart=always, boot-enabled
    — the uninterrupted §6 window) and `thabrew-track-b.timer` (daily).
    Data → `~/thabrew/data/research/polymarket/*.jsonl` (git-ignored,
    VPS-local). **`docs/06` deviations (deliberate):** provider is
    DigitalOcean not Hetzner (Hetzner stuck in new-account fraud/ID
    review); service user has **no sudo** (least-privilege; admin via
    root key-only) — *more* secure for a secret-free box; no
    `/etc/thabrew.env` (collectors need no secrets).
  - **Track B data-depth caveat (known):** `data-api.polymarket.com`
    rejects offset>3500 (400) → public API yields only ~3500
    most-recent trades/run, insufficient for the pre-registered P1/P2
    depth. Daily timer still accumulates rolling recent data. Deep
    history needs a better source (free Goldsky/Dune tier or time-
    windowed paging) — **acquisition-only matter, NOT a Track B prereg
    amendment**; the frozen plan is untouched. Track A unaffected.

**Next gate:** operator lock-confirms 7.6e → live LLM dry-run →
Phase 7 step 7 (remaining feeds) → Phase 7.5 (Polymarket) → Phase 8
(venture paper validation). The foundation's paper tournament rides
on top of Phases 7/7.5/8 — it changes *which* candidate earns the
$100 live exam, not the phase order.

---

## 2. What's deferred / killed, and why

| Item | State | Why |
|---|---|---|
| **Strategy 1 (trend bot)** | KILLED (2026-05) | No edge over BTC buy-and-hold on a clean 4-yr window across every variant (EMA20-breakout, Donchian+chandelier, tuned / no-trailing / Variant C / D). Implementation is correct; the signal has no edge. Full write-up: `docs/02-strategies.md → Strategy 1`. |
| **Bybit** | DEFERRED (geofenced) | Derivatives blocked from the operator's jurisdiction (Sri Lanka): retCode 10024 + KYC prompt on every derivative order. Code is complete + unit-tested but dormant. Auto-activates when `BYBIT_API_KEY` is populated (entity/jurisdiction change). `docs/05-api-integrations.md → Bybit`. |
| **Polymarket** | Queued for Phase 7.5 | Third venue. Router already emits Polymarket proposals; the dispatcher rejects the venue with a "Phase 7.5 required" error until that phase lands. |
| **Strategy 4 (memecoin sniper)** | OPTIONAL, off by default | `STRATEGIES_MEMECOIN_ENABLED=false`. Not enabled before Phase 9/10. |
| **Phase 5b (calendar paper trial)** | DEFERRED INDEFINITELY | Replaced by Phase 8 (trade-count-driven) — an event-driven book can't be validated on a fixed calendar window. |
| **Phase 6 (conservative tiny-live)** | DEFERRED INDEFINITELY | Superseded by Phase 9 (tiny-live under venture sizing). The conservative-sizing scope no longer matches the book. |
| **Binance** | Backtest-only data | Historical OHLCV only. No keys, no funds, never a deployment venue. |

---

## 3. Resume path on a new machine

> **Step 0 — read `docs/00-foundation.md` first.** It is the charter
> above `CLAUDE.md`; everything below serves it.


```bash
# 1. Clone (private repo).
git clone https://github.com/Thabrew-CV/thabrew.git
cd thabrew

# 2. Python 3.11+ venv + deps.
python -m venv .venv
.venv/Scripts/python.exe -m pip install --upgrade pip
.venv/Scripts/python.exe -m pip install -e ".[dev]"     # see pyproject.toml

# 3. Secrets — copy the template and fill in. NEVER commit .env.
cp .env.example .env
#   Operator TODO — populate before the live dry-run:
#     ANTHROPIC_API_KEY      (scanner refuses to start without it)
#     TELEGRAM_BOT_TOKEN     (approval cards; required with chat id)
#     TELEGRAM_CHAT_ID       (chat-id-lock trust anchor)
#   For the dry-run also: HYPERLIQUID_TESTNET=true, TRADING_MODE=paper
#   (ANTHROPIC_DAILY_BUDGET_USD optional; defaults to 5.0)

# 4. DB migrations + (optional) dashboard demo data.
.venv/Scripts/python.exe -m thabrew.scripts.seed_dashboard_demo --reset

# 5. Dashboard (read-only, local-only, http://127.0.0.1:8080).
.venv/Scripts/python.exe -m thabrew.scripts.dashboard

# 6. Live LLM dry-run (only after 7.6e lock-confirmation; operator-run).
.venv/Scripts/python.exe -m thabrew.main --mode paper
```

The full dry-run runbook (expected log signature, cost profile, stop
conditions, success criteria) is in
`docs/07-build-phases.md → Phase 7 → Operator runbook — live dry-run`.

**Smoke checks (no creds needed):**

```bash
.venv/Scripts/python.exe -m thabrew.main --version
.venv/Scripts/python.exe -m thabrew.scripts.dashboard --help
.venv/Scripts/python.exe -m pytest -q
.venv/Scripts/python.exe -m ruff check .
```

**Research collectors (read-only, no keys, no capital):**

```bash
# Track A — bounded smoke (proves Gamma+CLOB reachable & math runs):
.venv/Scripts/python.exe -m thabrew.scripts.record_polymarket_arb --once --max-markets 8
# Track A — real window (operator/VPS, long-running, see docs/06):
.venv/Scripts/python.exe -m thabrew.scripts.record_polymarket_arb --window-hours 720 --interval-seconds 300
# Track B — single trade-history pull (acquisition only):
.venv/Scripts/python.exe -m thabrew.scripts.ingest_polymarket_trades --once
```

Output appends JSONL under `data/research/polymarket/` (git-ignored).
The sustained Track A window must run as a systemd service on the VPS
(`docs/06`) — an interrupted window is a contaminated dataset; reliable
collection is a Track A §6 research-integrity requirement, not a nicety.

---

## 4. Working contract (unchanged — still operating today)

- **Surface ambiguities before deciding.** When two instructions
  conflict or scope is unclear, ask — don't guess.
- **Tests as you go.** Money-path modules (`strategies/`, `risk/`,
  `execution/`) carry real coverage; the rest tested lighter.
- **Checkpoint visual/structural work for operator ack** before
  locking a contract (the 7.6 layout-review pattern).
- **No risk-rule relaxation without explicit operator confirmation in
  chat.** The `CLAUDE.md → Critical rules` floors are hard.
- **Read the relevant `docs/0X-*.md` before touching a module.**
- **Secrets only via `.env` / systemd EnvironmentFile** — never
  committed, never logged.
- **Don't mix backtest and live execution paths.**

---

## 5. Test / lint baseline

- `pytest -q`: **641 passing, 0 failing.** (623 after the freezegun
  fix; +15 Track A + +3 Track B fixture tests — all the new
  research-harness pure logic, zero network.) The previously-documented
  test-clock fragility is **RESOLVED** (2026-05, new-machine setup).
  Root cause was a class of test-clock bug: three tests pin a fixed
  `_NOW` while the production path they exercise reads real wall-clock
  UTC, so seeded fixtures age out of the default 24h window once the
  real date passes `_NOW`. Affected (now fixed with
  `@freeze_time(_NOW)`, `freezegun` was already a declared dev dep):
    - `tests/strategies/test_event_scanner.py::TestHaltAndSubmit::test_budget_halt_propagates`
      (the originally-documented single failure — seeded over-budget
      `llm_calls` row fell outside "today" so the budget gate never
      tripped)
    - `tests/dashboard/test_dashboard.py::TestRouteRender::test_proposals_renders_risk_filter`
    - `tests/dashboard/test_dashboard.py::TestPhase76eRender::test_equity_has_kpi_band_and_lightweight_charts`
      (these two surfaced only when setup ran a day past `_NOW`:
      seeded equity/proposal rows aged out of the routes' default 24h
      window → empty render → assertions missed)
  Fix is pure test-side (no production change); the shared
  `_build_llm_client` helper was left untouched so the ~15 other tests
  using it keep their behavior. Not a 7.6e regression in any case.
- `ruff check .`: **clean** (10 pre-existing lint nits in the
  7.6d/7.6e code were cleared in a dedicated chore commit during the
  prior state-sync; the freezegun fix re-verified clean).
- One benign artefact remains on Windows: pytest prints a
  `Windows fatal exception: access violation` line from aiosqlite at
  interpreter teardown. It fails **zero** tests (641/641, clean exit);
  `pyproject.toml` already filter-ignores the related
  Unraisable/Resource warnings for exactly this reason.

---

## 6. Known stale-doc flags (not fixed here — operator's call)

- `docs/07-build-phases.md` Phase 6 is correctly recorded as
  **DEFERRED INDEFINITELY**. The operator's running shorthand
  occasionally lists "6" among completed phases; the canonical phase
  table at the top of that file documents the reconciliation. No doc
  change made — flagged per the state-sync contract.
- The polish pass is committed (`4902d08`) yet labelled "pending"
  everywhere because *pending = pending operator acceptance*, not
  *pending implementation*. A resuming session must not re-build it.
- **RESOLVED:** the `docs/08` pre-pivot Polymarket caps
  ($30/30%/5) that contradicted canonical `docs/03 → Part B`
  ($100/40%/7) were reconciled 2026-05 (commit `1342107`) — `docs/08`
  now points to `docs/03` as authoritative. No longer an open flag.

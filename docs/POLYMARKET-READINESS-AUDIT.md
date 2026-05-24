# Polymarket Readiness Audit — 2026-05-23

> **⚠️ UPDATE 2026-05-24 — superseded by the V2 outcome.** This audit drove the
> V2 rebuild: CR1 (funding) resolved; CR2/H3 (PM-wallet risk basis) fixed; CR3
> (resolution detection) + CR4 (on-chain redeemer + gas preflight) built; H1
> (cap rescale → wallet-aware arb sizing) done; M2 (read retries) + H2 (arb
> naked-leg guard) still queued for the unattended run. **But PM live
> automation is now SHELVED — blocked by Polymarket's upstream deposit-wallet
> API bug** (geoblock solved by running local; scraped-creds circumvention
> abandoned for TOS/safety). Current source of truth: `docs/STATE.md` +
> `docs/POLYMARKET-V2-MIGRATION.md`.

> **Scope.** End-to-end forensic audit of the Polymarket pipeline (code + live
> infrastructure) for an **unattended multi-day run**, against the philosophy in
> `docs/POLYMARKET-STRATEGY.md §0`. Conducted while the live-funding/custody
> blocker is open (see `docs/STATE.md`).
>
> **Verdict: NOT YET ready for an unattended live run.** The *entry* path
> (scan → risk gate → sizing → order) is sound and tested. The **exit/redemption
> path is not wired into the runtime**, the risk math is computed off the wrong
> (Hyperliquid) book, the bot is currently **halted**, the caps are mis-scaled
> for a ~$58 wallet, and — critically for expectations — the one *validated*
> edge (structural arb) is finding **zero** opportunities live. The **$0-risk
> shadow scanner is safe to keep running**; do not enable live PM until the
> CRITICAL items below are closed.

---

## Philosophy re-reference (POLYMARKET-STRATEGY §0) vs. what's built

The doctrine: a **venture/convex** book — swing on AI-verified asymmetric
setups, **keep the upside** (let convex winners resolve), **mitigate risk with
intelligence + small bounded stakes + a total-exposure cap + diversification**,
and **earn conviction from our own calibration record** ("no edge → no bet").

Build alignment is **good** where it exists: convexity sizing
(`risk/manager.py` `_polymarket_size`), the edge gate (`polymarket_executor.py`),
the exposure cap as ruin-control, and the calibration scoreboard as the gate are
all present and tested. **But the philosophy's core promise — "never cap upside,
let winners resolve" — is currently un-deliverable, because resolved winners
cannot be redeemed (CR3/CR4 below).** And "belief from our own record" is moot
until trades can actually happen.

---

## Findings (severity-ordered; code findings cross-checked, infra findings live)

### 🔴 CRITICAL — block the run

- **CR1 · Funding/custody.** The ~$58 sits in Polymarket's **managed** balance, not the self-custody proxy the API bot spends from (collateral USDC.e `0x2791…`, proxy `0x923E` holds **0 + 0 allowances**; UI shows $58.53; a manual $1 trade worked). The bot reads **$0 spendable**. *Owner: operator* (move to self-custody, or verify relayer settlement with a present-for $1 test). Detail in `STATE.md`.
- **CR2 · Bot is HALTED (false drawdown).** `bot_state = halted_drawdown` (`drawdown -1.0 <= -0.6`, 06:07 UTC). Cause: withdrawing all USD from HL dropped equity to **$0 vs stale HWM $71.45** → tripped the −60% halt. The money was *moved, not lost*. **Until cleared + HWM reset to the PM capital basis, the bot will not trade anything** (and would re-halt instantly because the drawdown uses the wrong book — see H3). *Owner: me, at go-live.*
- **CR3 · Exit/redemption never invoked.** `reconciler.settle_resolved` / `redeem_and_settle` exist + are tested, but **nothing in the runtime calls them** — `_run_polymarket_reconcile_loop` calls only `reconcile_marks()`. Over days, resolved positions stay `open`, capital stays "deployed" against the cap, and **winnings are never claimed.** *Owner: me — add a resolution-detection pass.*
- **CR4 · No live redeemer + no gas.** The live client is built with `redeemer=None`; `redeem_resolved` then raises `NotImplementedError`. No on-chain CTF `redeemPositions` exists, and the wallet has **0 MATIC/POL for gas**. *Owner: me (implement redeemer + gas preflight/alert) + operator (keep ~$2 POL).*

### 🟠 HIGH

- **H1 · Caps mis-scaled for a tiny wallet.** `polymarket_max_per_position_usd = $100` and the arb leg cap reads it directly — on a $58 wallet a single bet/leg can be **>170% of the wallet**; arb `cap_shares` is computed against $100, not the real balance → on-chain insufficient-funds rejects. *Fix: per-position cap → ~$10–15; make arb sizing read the live wallet balance.*
- **H2 · Arb naked-leg risk.** `make_arb_on_opportunity` fires `execute(yes)` then `execute(no)` with **no leg-1 fill check and no unwind if leg-2 fails/rests** → a one-sided directional position (the opposite of an arb). *Fix: verify leg-1 fill; on leg-2 failure, immediately unwind leg-1 + alert.*
- **H3 · Risk math uses the wrong book.** `active_capital_usd = perp.equity` (Hyperliquid equity) — so the PM exposure cap *and* the drawdown halt are computed off the HL book, not the PM wallet. This is *also the cause of CR2.* *Fix: drive PM risk off the PM wallet balance (needs CR1's balance-read resolved).*

### 🟡 MEDIUM

- **M1 · Arb 2-concurrent cap race** — counts committed DB rows; multiple opportunities in one tick can each pass before any persists → >2 concurrent. *Fix: reserve at dispatch.*
- **M2 · No retries on Gamma/CLOB reads** — a transient HTTP blip makes the scanner see 0 markets / the state provider return None (silent skip). Multi-day runs will have invisible blind spots. *Fix: bounded retry/backoff.*
- **M3 · AI budget starved (operational).** Budget was cut to $0.50 for the HL wind-down; the LLM/triage is now **hard-halted for the day** ("daily spend $1.91 ≥ 2.0x budget"). Fine for arb (no LLM), but the **asymmetric path needs the budget restored** before it can run. *Owner: config, when asymmetric is wanted.*

### 🟢 LOW / NOTED
- **L1** `seconds_to_resolution` falls back to 0 when Gamma lacks `end_date` → fail-closed reject (safe but silently blocks some markets).
- **L2** `market_last_hour_volume_usd` hardcoded 0 → size-vs-flow liquidity sub-check disabled; only the $50k/24h floor protects exit liquidity.

### 🧱 INFRASTRUCTURE (live) — healthy
Both services **active, enabled, 0 restarts, Restart=always**; disk **24% used (18G free)**; daily DB-backup cron present; reconciliation clean (`db=0 exchange=0`). Watch: memory is tightish (~110MB free / 370MB available + 2GB swap); `thabrew-main.jsonl` has no rotation (3.5MB now, disk ample — low priority).

---

## ⚠️ Strategic reality (the most important finding for "a good run")

**The validated edge is producing nothing.** The shadow arb scanner has run **15 scans over ~75 min across ~2,000 live markets each and found 0 opportunities.** This matches Track A ("arbs are rare") — but it means **a multi-day run powered by arb alone will generate ~no trades and ~no growth.** The growth the operator wants would have to come from the **asymmetric/predictive** bets — which share the premise that *just failed on Hyperliquid* and must therefore be **paper-proven on the calibration scoreboard before real money.** Honest expectation: structural arb is a slow, occasional floor; it is not a multi-day money engine.

---

## Pre-run punch-list (ordered; do NOT run unattended until ✅ through #5)

1. **[operator] Resolve funding** — get USDC.e into the self-custody proxy (or verify relayer settlement via a present-for $1 bot test) + keep ~$2 POL for gas.
2. **[me] Clear the drawdown halt + reset HWM** to the PM capital basis, and drive PM risk off the **PM wallet** (fixes CR2 + H3).
3. **[me] Wire resolution-detection + redemption** into the reconcile loop + implement the on-chain CTF redeemer with a gas preflight/alert (fixes CR3 + CR4).
4. **[me] Rescale caps** to the real wallet ($10–15 per position) + make arb sizing balance-aware (H1).
5. **[me] Naked-leg guard** on the arb (H2) + read retries (M2).
6. **[both] Tiny-live test** (operator present): one $1–5 bot-placed bet, watch it enter, mark, resolve, redeem cleanly. Only then scale.

Until #1–#5: keep the **shadow scanner** running ($0 risk), keep HL flat/off, leave the bot halted (harmless while nothing can trade).

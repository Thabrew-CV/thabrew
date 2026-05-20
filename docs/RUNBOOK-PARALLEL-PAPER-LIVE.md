# Runbook · Parallel Paper-Testnet + Live-Mainnet

> **Purpose.** Run TWO bot processes side-by-side: one trading real capital
> on Hyperliquid mainnet, one shadowing on testnet to keep a high-volume
> calibration stream flowing without risking capital. Both processes log
> to the same SQLite database (separated by the `paper` column on every
> trade-side row), or to separate DBs if you'd rather keep them isolated.
>
> This is the post-Tier-0 setup. Prerequisites:
> - Tier 0 fixes shipped (cross-margin → isolated, leverage floor, Phase 9
>   gate). Verified: `pytest -q tests/execution/test_hyperliquid_client.py`
>   passes, including the two new isolated-margin tests.
> - Anthropic key + Telegram bot token already rotated (operator's hand).
> - $40 funded to your Hyperliquid mainnet wallet.
> - Testnet wallet funded with USDC (free faucet on HL testnet).

---

## 1. Two `.env` files

Recommended approach: keep two separate env files, one per process, source
each one in its own shell. **Never commit either.**

### 1a. `.env.live` — real money

```bash
# RUNTIME
TRADING_MODE=live
HYPERLIQUID_TESTNET=false
DATABASE_URL=sqlite+aiosqlite:///./data/thabrew-live.db
LOG_DIR=./logs/live

# VENUE
HYPERLIQUID_PRIVATE_KEY=0x...           # mainnet wallet private key
HYPERLIQUID_MAIN_ADDRESS=0x...          # mainnet wallet address

# LLM
ANTHROPIC_API_KEY=sk-ant-...            # newly rotated
ANTHROPIC_DAILY_BUDGET_USD=5.0
LLM_PRIMARY_MODEL=claude-sonnet-4-6
LLM_FALLBACK_MODEL=claude-haiku-4-5

# TELEGRAM (required in live)
TELEGRAM_BOT_TOKEN=...                  # newly rotated
TELEGRAM_CHAT_ID=...

# PAPER STARTING EQUITY (used by risk math even in live; sized to your stake)
PAPER_STARTING_EQUITY_USD=40
```

### 1b. `.env.paper` — testnet shadow

```bash
# RUNTIME
TRADING_MODE=paper
HYPERLIQUID_TESTNET=true
DATABASE_URL=sqlite+aiosqlite:///./data/thabrew-paper.db
LOG_DIR=./logs/paper

# VENUE
HYPERLIQUID_PRIVATE_KEY=0x...           # testnet wallet (separate from mainnet)
HYPERLIQUID_MAIN_ADDRESS=0x...          # testnet wallet address

# LLM (share budget with live OR set lower if you want to reserve quota for live)
ANTHROPIC_API_KEY=sk-ant-...            # same key OK
ANTHROPIC_DAILY_BUDGET_USD=5.0          # see "shared LLM budget" note below
LLM_PRIMARY_MODEL=claude-sonnet-4-6
LLM_FALLBACK_MODEL=claude-haiku-4-5

# TELEGRAM (optional — paper can run headless if unset; recommend set
# to a SECOND chat or topic so you can tell them apart visually)
TELEGRAM_BOT_TOKEN=...
TELEGRAM_CHAT_ID=...

# PAPER STARTING EQUITY (paper acts at this scale)
PAPER_STARTING_EQUITY_USD=40            # match live for apples-to-apples
```

> **Shared LLM budget caveat.** Both processes hit the same Anthropic
> account. Each process tracks its own `llm_calls` table in its own DB,
> so neither sees the other's spend. To stay safely under $5/day TOTAL,
> set each process to `ANTHROPIC_DAILY_BUDGET_USD=2.5`. To intentionally
> double the budget (you said $5/day actual; one bot per env doubles it),
> keep both at $5 — your call.

---

## 2. Start the two processes

Open **two terminals**, source the right env in each.

### Terminal A — live

```bash
cd ~/Thabrew\ Code/Thabrew
export $(grep -v '^#' .env.live | xargs)    # Linux/macOS
# Windows PowerShell: Get-Content .env.live | ForEach-Object { ... } — see below
.venv/Scripts/python.exe -m thabrew.main --mode live --phase-9-unlock-ack
```

You will see a loud warning banner first:

```
========================================================================
  ⚠  THABREW LIVE MODE — REAL CAPITAL AT STAKE  ⚠
========================================================================
  • Hyperliquid mainnet, isolated margin, all risk floors active.
  • 60% drawdown halt, 25% daily-loss halt, stops at entry.
  • Bot will refuse to start without TELEGRAM_*, HL_PRIVATE_KEY,
    HL_MAIN_ADDRESS, ANTHROPIC_API_KEY in .env.
  • Ctrl+C drains positions cleanly. /halt on Telegram also works.
========================================================================
```

If anything is missing in `.env.live` the process refuses to start with a
clear message. Fix the env, retry.

### Terminal B — paper shadow

```bash
cd ~/Thabrew\ Code/Thabrew
export $(grep -v '^#' .env.paper | xargs)
.venv/Scripts/python.exe -m thabrew.main --mode paper
```

Paper mode has no `--phase-9-unlock-ack` requirement (it's testnet, no
real money). Starts immediately.

### Windows PowerShell variant

```powershell
# In each PowerShell window:
Get-Content .env.live | ForEach-Object {
    if ($_ -match '^\s*([A-Z_]+)\s*=\s*(.*)\s*$') {
        Set-Item -Path "Env:$($Matches[1])" -Value $Matches[2]
    }
}
.venv\Scripts\python.exe -m thabrew.main --mode live --phase-9-unlock-ack
```

---

## 3. Two dashboards (so you can see both)

```bash
# Terminal C — live dashboard on port 8080
export DATABASE_URL=sqlite+aiosqlite:///./data/thabrew-live.db
.venv/Scripts/python.exe -m thabrew.scripts.dashboard --port 8080
# Open http://127.0.0.1:8080/v2 → live theme (orange when LIVE toggle)

# Terminal D — paper dashboard on port 8081
export DATABASE_URL=sqlite+aiosqlite:///./data/thabrew-paper.db
.venv/Scripts/python.exe -m thabrew.scripts.dashboard --port 8081
# Open http://127.0.0.1:8081/v2 → paper theme (cyan)
```

> The dashboard reads from one DB per launch. Two launches on different
> ports = two windows into two separate runtimes.

---

## 4. What you should see in the first hour

### On live (Terminal A)
1. Banner above prints.
2. `live_account_state equity=$40.00 available=$X.XX used_margin=$0.00` log line within 5 seconds.
3. Scanner first tick at minute 0–5: probably `polled N items, kept 0` (most ticks are quiet).
4. At some point — could be 30 minutes, could be 4 hours — a real event surfaces. LLM call fires (~$0.005 on Haiku, ~$0.015 on Sonnet). If the proposal passes risk filter, **Telegram approval card arrives**.
5. You tap **Approve**. Order goes to HL mainnet. You see it in HL UI within seconds. Position appears in `/v2` live dashboard. Stop + TP attached venue-side. `_assert_isolated` check passes (logs `isolated_margin verified`).

### On paper (Terminal B)
1. Starts immediately (no banner — testnet, no risk).
2. Scanner identical cadence.
3. Same event might or might not surface to paper (different random scan windows).
4. Approval card on Telegram **clearly differentiated by the dashboard's paper theme** when you bring up `/v2` on port 8081. Approve → simulated fill against HL testnet mid + 5 bps slippage.

---

## 5. Emergency stop (operator's hand, always available)

Three ways to stop:

### Most aggressive — kill the process
- `Ctrl+C` in Terminal A or B. Both runtimes drain the TaskGroup cleanly. Any open positions on live STAY OPEN at the venue (they're not auto-closed by `Ctrl+C`). Use `/close_all` on Telegram first if you want flat.

### Less aggressive — halt new trades
- On Telegram: `/halt` → bot stops opening NEW positions immediately. Existing positions still managed by the bracket-watcher (paper) or venue brackets (live).
- To resume: `/resume` on Telegram.

### Most surgical — close specific position
- On Telegram: `/close <symbol>` → flatten one position. `/close_all` → flatten everything.

These commands are wired in `src/thabrew/monitoring/telegram_bot.py`. The audit verified them working.

---

## 6. Halt conditions (automatic, you don't need to do anything)

The bot will halt itself in these cases. All happen in code, no operator action needed.

| Trigger | Effect | Reset |
|---|---|---|
| Daily loss ≥ 25% of day-starting equity | Daily trading halt | Auto-clear at next UTC midnight |
| Drawdown ≥ 60% from high-water mark | Full bot halt | Manual: `/resume` won't clear; restart bot with operator confirmation |
| LLM spend ≥ daily cap × 2 (default = $10/day) | Scanner halts, no LLM calls | Auto-clear at next UTC midnight |
| `_assert_isolated` reports cross margin | Position closed, order error raised | Restart bot, investigate |
| Stop attach failed | Position closed immediately, error raised | Restart, investigate venue health |

---

## 7. Daily ritual (for the first week of live)

Every morning, do this 5-minute check:

1. Open `/v2` on port 8080 (live dashboard).
2. Confirm `BOT: Running` in the bottom dock.
3. Look at `TODAY P&L` and `30D RETURN` — sanity-check vs your expectation.
4. Look at `§ 02 PROPOSALS` — review the `risk-rejection reasons` panel for anything weird.
5. Look at `§ 05 EVENTS` — scan for warnings or errors.
6. Compare to `/v2` on port 8081 (paper dashboard) — paper should be in roughly the same shape with extra volume.
7. Check Telegram for `/status` if anything looks off.

If anything is wrong (paper-vs-live divergence > 20%, a risk-rejection you don't understand, a hung position), tell me and we diagnose.

---

## 8. When to stop the paper shadow

The paper-testnet shadow has two purposes:

1. **Catch live-vs-paper divergence** — if live and paper diverge by > 20% on the same signals, there's a bug in live execution that needs fixing.
2. **Higher-volume calibration data** — testnet runs faster (no real-money psychological brake on the operator approving every trade), so per-tier calibration converges quicker.

You can stop paper any time. It's not load-bearing for live. Recommend keeping it on for the first 30 days of live to catch any drift.

---

## 9. Pre-flip-live checklist

Run through this BEFORE the live banner appears for the first time:

- [ ] Anthropic + Telegram secrets ROTATED (task #22 — confirm)
- [ ] `pytest -q` clean (currently 651/651) — re-run if anything changed
- [ ] `.env.live` has all required fields, no leftover `.env.example` placeholders
- [ ] Hyperliquid mainnet wallet funded with $40 (verify on HL UI)
- [ ] Mainnet wallet is a FRESH wallet (not a wallet with other funds — isolated capital)
- [ ] Run `python -m thabrew.main --validate-config` first → expect `PASS`
- [ ] Telegram chat is open on your phone (you'll need to tap approval cards)
- [ ] `--mode paper` ran for at least one trade cycle and looked clean (recommend)
- [ ] You understand the worst case: bot halts at -$24 (60% from $40 HWM); you cannot lose more than $40 without manually disabling the halt

When all boxes tick → `python -m thabrew.main --mode live --phase-9-unlock-ack` in Terminal A.

---

## 10. References

- `docs/00-foundation.md` — the charter governing why $40 is the right starting stake
- `docs/03-risk-rules.md` — every floor cited in this runbook
- `docs/07-build-phases.md → Phase 9` — formal acceptance criteria
- `docs/PRE-PAPER-AUDIT.md` — what was broken and now fixed
- `docs/COST-AND-OUTPUT.md` — the dollar math
- `src/thabrew/main.py:_run_live_mode` — the live composition function

---

*Last updated 2026-05-20 alongside the Tier 0 commit that shipped live-mode composition + cross-margin → isolated fix + post-fill isolated verification.*

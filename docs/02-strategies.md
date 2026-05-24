# 02 — Strategies

Specifications for the strategies that run in the venture-style risk book.

**Capital allocation (active book):**

- **Strategy 2 — LLM Event Router (PRIMARY): 60%.** Covers both directional perps (Hyperliquid) and asymmetric Polymarket bets. Confidence-graded sizing per `docs/03-risk-rules.md`.
- **Strategy 3 — Polymarket Structural Arbitrage: 25%.** Deterministic math trades. No operator approval.
- **Strategy 4 — Memecoin / Early-Listing Sniper (OPTIONAL): 15%.** Bounded by hard caps; off by default (`STRATEGIES_MEMECOIN_ENABLED=false`).
- **Strategy 1 — Trend Bot: 0%. KILLED — see below.**

The percentages are upper bounds, not targets. The risk manager's single-position margin cap (40% of equity) and concurrent-position counts (5 perps, 7 Polymarket) bind first in practice. If the LLM router produces no high-conviction signals on a given day, capital sits idle — that is correct behavior for a venture book.

> **⚠️ Governance pointer — read `docs/00-foundation.md` (the charter above this file).**
> The fixed 60/25/15% allocation and the Strategy-2 "semi-automated /
> operator-approval" model below describe the **post-proof live**
> design. They are **superseded during the current validation era** by
> the foundation's **falsification pipeline + paper tournament with
> bandit allocation** (`00-foundation.md §3a`): all candidates are
> equal hypotheses competing for a *virtual* bankroll until each
> independently clears the §3 statistical gate; **nothing here trades
> real money until it passes**. The Strategy-2 operator-approval
> **hard floor is unchanged** (`docs/03-risk-rules.md` Hard floor 4;
> reconciliation in `00-foundation.md §2b`). No spec below was rewritten
> — this banner is the single-source pointer.

---

## Strategy 1 — KILLED. Trend templates do not produce edge in this universe.

> **STATUS: KILLED.** Removed from active rotation 2026-05 after Phase 2
> validation. Code (`src/thabrew/strategies/trend_rules.py`,
> `donchian_rules.py`, `trend_scanner.py`,
> `backtest/donchian_engine.py`) stays in the repo as **reference only**
> — useful for future architectural decisions about how trend signals
> *would* integrate if a fundamentally different template ever emerges.
> **Do not deploy. Do not re-test the EMA20-breakout or Donchian
> archetypes on the same universe + timeframe combination.**
>
> The pivot to a venture-style book (2026-05) made this status change
> from "DEFERRED PENDING REDESIGN" to "KILLED": the new philosophy
> doesn't depend on a medium-frequency trend strategy. The 50% capital
> slot it held has been folded into Strategy 2 (LLM event router) which
> is now the primary engine.
>
> **Why it failed, briefly (so we don't re-litigate):**
>
> | Variant | Trades | Return | WR | W/L | Max DD | Sharpe |
> |---|---|---|---|---|---|---|
> | Spec EMA20 (no regime) | 684 | +5.5% | 71.5% | 0.41 | 13.0% | 0.20 |
> | C: EMA20 + daily-regime + N=2 | 214 | -8.0% | 69.2% | 0.36 | 10.5% | -0.42 |
> | D: Donchian-10 + chandelier-3 | 1047 | -21.1% | 35.6% | 1.71 | 37.6% | -0.13 |
>
> Benchmark: BTC buy-and-hold +79.7% on the same Binance top-30
> 2022-04 → 2026-05 window. All three variants underperformed.
> EMA20-breakout produced high win rates but tiny W/L (entries scalp
> pullbacks rather than ride trends); Donchian-10 produced the right
> trade-shape (W/L 1.71) but on too many marginal entries, so the
> sum-of-edges was still negative.
>
> **Specifically what NOT to re-test:**
>   - EMA20-breakout (any flavour) on top-N crypto perps, 4h or 15m.
>   - Donchian-N entry with chandelier exit on top-N crypto perps,
>     N ≤ 20, 4h.
>   - "Crypto trend on a basket of 30 perps" as a general archetype.
>
> If a new trend approach is ever proposed, it must clear a structural
> hurdle: explain why the result will differ from these three runs
> *before* writing the backtest. The Phase 2 infrastructure (engine,
> walk-forward, integrity-checked backfill) remains operational and can
> host the test, but the burden of evidence is on the proposal.

---

## Strategy 1b — DEFERRED: Donchian + Chandelier Trend-Following

**Venues:** Hyperliquid (primary), Bybit (backup).
**Automation:** Fully automated. No human approval required.
**Frequency:** Scans every 15 minutes.
**Mode:** Long and short.

This is the second Phase-2 attempt, after Strategy 1a-DEFERRED (EMA20
breakout) failed three iterations. Donchian + chandelier is the
textbook Turtle-style template. On clean Binance data it produced the
correct trade-distribution archetype (W/L 1.71, passing the ≥ 1.6
target legitimately — spot-checked against raw candles) but net
return -21% over 4 years vs BTC +80% because the entry rule fires too
often relative to how often signals lead to durable trends.

Implementation lives in `src/thabrew/strategies/donchian_rules.py` and
`src/thabrew/backtest/donchian_engine.py`. CLI: `python -m
thabrew.scripts.backtest --strategy donchian ...`.

### Universe

- **Live deployment:** Top 20 perps on Hyperliquid by 24h volume (re-evaluated weekly). **Bybit is DEFERRED** as a deployment venue (see `docs/05-api-integrations.md → Bybit` for the venue-availability note). Until Bybit access opens up, the trend-bot universe is restricted to HL-listed symbols only — there is no fallback path. The universe-snapshot script and dispatcher both treat absent Bybit credentials as "venue disabled," not as an error.
- **Backtest validation:** Top 30 perps on **Binance** by 24h USD volume (see `docs/05-api-integrations.md` for why Binance is used for backtest data only and never for trading). The Binance universe overlaps heavily with HL's top-20 in practice (BTC, ETH, SOL, BNB, XRP, DOGE, etc.) — the larger N=30 captures a few more alts for sample size.
- **Excludes:** Stablecoins, anything with <$10M daily volume, anything listed in the last 14 days.
- **Backup venue at trading time:** *Dormant.* If Bybit access is restored later (operating-entity change, jurisdiction change, or unrestricted-region routing), the existing wire activates automatically: populate `BYBIT_API_KEY` / `BYBIT_API_SECRET` and HL-absent symbols meeting volume criteria will route to Bybit. No code change required.

### Indicators

Computed on **4-hour candles**, with the regime filter on **daily candles**:

- `Donchian_high_10` / `Donchian_low_10`: highest / lowest of the past 10 4h-bar closes (≈ 1.7 days). The "10-day Donchian on 4h close" — short for crypto's faster cycle than equities' classic 20-day.
- `ATR_14` (4h, for initial stop and chandelier distance)
- `Volume_MA_20` (4h)
- `Funding_Rate` (current, 8h-equivalent)
- `EMA_50`, `EMA_200` (daily — regime filter)

### Entry rules (long)

All must be true on the most recent closed 4h bar:

1. **Donchian breakout up:** current close > `Donchian_high_10` (computed on the *prior* 10 closes — exclude the current bar to avoid self-reference).
2. **Daily regime up:** daily `EMA_50` > daily `EMA_200`.
3. **Volume confirmation:** current 4h volume > `Volume_MA_20 × 1.5` (stricter than the EMA20 strategy's 1.2× because Donchian signals are rarer and we want conviction).
4. **Funding sane:** `Funding_Rate < 0.05%` per 8h.

### Entry rules (short)

Symmetric inverse:

1. Current close < `Donchian_low_10` (prior 10 closes).
2. Daily `EMA_50` < daily `EMA_200`.
3. Volume > `Volume_MA_20 × 1.5`.
4. `Funding_Rate > -0.05%` per 8h.

### Exit rules

- **Initial stop:** Entry ± (2 × ATR_14, 4h). Placed exchange-side at order time.
- **Take profit:** NONE. Trends run to exhaustion; the chandelier handles upside exits.
- **Chandelier trailing exit (primary exit):**
  - Long: stop = `highest_high_since_entry - 3 × ATR_14`. Monotonically tightens. Updated on every 4h close.
  - Short: stop = `lowest_low_since_entry + 3 × ATR_14`. Inverse.
- **Regime stop (secondary exit):** if daily `EMA_50` crosses back below `EMA_200` (for longs) — or above (for shorts) — close at next 4h close.
- **Time stop:** if not exited within **14 days**, close at next 4h close regardless of P&L. Donchian holds last longer than EMA20-breakout, so the time stop is much further out than Strategy 1a's 48h.

### Position sizing

Risk per trade = **1% of account equity**. Same formula as Strategy 1a, leverage capped at 10x.

### Per-symbol cooldown

After a position closes (any reason), no new entries on that symbol for **12 hours** (longer than Strategy 1a's 6h — fewer signals, want them spaced).

### Backtest acceptance criteria

Same as the bar set in Strategy 1a's footer (Total return > BTC buy-and-hold, max DD < 35%, Sharpe > 1.0, WR ≥ 35%, W/L ≥ 1.6, ≥ 100 trades). Statistical-significance note: with 10-bar Donchian on 4h, expect 60–120 trades in a 2-year window across top-20 perps. Below 50 = sample-size caveat, discuss before deploying.

---

## Strategy 1a — DEFERRED: EMA20 Breakout Trend-Following

> **STATUS: DEFERRED. Does not meet acceptance criteria.**
>
> Three Phase-2 iterations (May 2026) failed to produce a parameter set
> that beats BTC buy-and-hold on the Bybit 2024-05-13 → 2026-05-13 window:
>
> - **Variant A (spec, defaults 1.5/1.5/4.0):** 212 trades, -25.4% return,
>   Sharpe -1.75, W/L 0.59, max DD 28%.
> - **Variant B (tuned, 2.5/2.5/6.0):** 203 trades, -25.3% return,
>   Sharpe -1.74, W/L 0.61. Loosening trailing knobs did not help —
>   falsified the original "trailing too tight" hypothesis.
> - **No-trailing diagnostic (TP-only, 6.0):** 191 trades, -48.3% return,
>   Sharpe -2.74, W/L 3.44 ✓ but WR 10.5% ✗. Showed that without
>   trailing, ~9 in 10 entry signals don't reach a 6×ATR target — the
>   signal quality is poor, the trailing was masking it.
> - **Variant C (regime filter + N=2 prev-bar consolidation):** 53 trades,
>   -6.0% return, Sharpe -0.79, W/L 0.55, max DD 9.6%. Filters cut entry
>   frequency by 75% and DD by two-thirds but the W/L ratio is structurally
>   the same — 55% trailing-stop wins of ~1.5×ATR against 32% initial-stop
>   losses of ~2×ATR. The shape problem can't be fixed without changing
>   the exit architecture.
>
> Conclusion: the EMA20-breakout entry + tight trailing exit is
> structurally a scalper-of-pullbacks-after-breakouts, not a trend
> follower. Replaced by the Donchian + chandelier template (Strategy 1
> above).
>
> The spec below is kept for future reference / re-experimentation.
> **Do not deploy.** Implementation lives in `src/thabrew/strategies/trend_rules.py`.

### Indicators

Computed on **4-hour candles** for entries, **15-minute candles** for trailing stops, **daily candles** for the regime filter:

- `EMA_20`, `EMA_50` (4h)
- `RSI_14` (4h)
- `ATR_14` (4h, for stop and TP sizing)
- `Funding_Rate` (current, 8h annualized)
- `Volume_MA_20` (4h)
- `EMA_50`, `EMA_200` (daily — refreshed every 4h scan from the same symbol's daily candles)

### Entry rules (long)

All must be true:

1. `EMA_20 > EMA_50` (4h uptrend)
2. Current 4h close > `EMA_20` (price above fast MA)
3. **Tight breakout:** the previous **two** 4h bars each had `high ≤ EMA_20` (using each bar's own `EMA_20`), AND the current 4h bar has `high > EMA_20`. This filters out the "EMA20 wiggle" entries.
4. `RSI_14 > 50` and `RSI_14 < 75` (momentum, but not overheated)
5. `Funding_Rate < 0.05%` per 8h (~55% APR — avoid paying too much to be long)
6. Current 4h volume > `Volume_MA_20 × 1.2` (volume confirmation)
7. **Daily regime filter:** daily `EMA_50` > daily `EMA_200` on the same symbol. Only trade longs when the higher-timeframe trend agrees.

### Entry rules (short)

Symmetric inverse of the above:

1. `EMA_20 < EMA_50`
2. Current 4h close < `EMA_20`
3. **Tight breakdown:** the previous **two** 4h bars each had `low ≥ EMA_20`, AND the current 4h bar has `low < EMA_20`.
4. `RSI_14 < 50` and `RSI_14 > 25`
5. `Funding_Rate > -0.05%` per 8h
6. Volume confirmation as above
7. **Daily regime filter:** daily `EMA_50` < daily `EMA_200`.

#### Rationale for rules 3 and 7 (added 2026-05)

Initial backtesting on Bybit 2024-05 → 2026-05 found that the original rule set produced a high-volume / low-edge signal stream: 51% win rate but 0.59 win/loss ratio, -25% return in a +30% BTC bull window. Two adjustments were added to address the diagnosed signal-quality problem:

- **Rule 3 tightening (`N=2` consecutive prev-bar consolidation)** filters out single-bar EMA20 crosses that often mark indecision rather than breakouts.
- **Rule 7 (daily regime filter)** ensures we are only taking longs in symbols whose higher-timeframe trend agrees, addressing the observed anti-correlation with the broader bull regime.

Both are tracked under the param keys `prev_breakout_bars` (default 2, configurable) and `use_daily_regime_filter` (default true).

### Exit rules

- **Initial stop:** Entry ± (2 × ATR_14). Placed as exchange stop at order time.
- **Take profit:** Entry ± (4 × ATR_14). Risk:reward 1:2.
- **Trailing stop:** Once price moves 1.5 × ATR in favor, replace fixed stop with trailing stop at 1.5 × ATR_14 distance, updated every 15-min candle close.
- **Time stop:** If no take-profit and no stop hit within 48 hours and unrealized PnL is negative, close at next 15-min candle.
- **Regime stop:** If `EMA_20` crosses back below (above) `EMA_50` for longs (shorts), close at next 15-min candle close.

### Position sizing

Risk per trade = **1% of account equity**. Position size in base units:

```
size = (equity × 0.01) / (entry_price - stop_price)
```

Apply leverage to achieve this size, **capped at 10x** per `docs/03-risk-rules.md`. If 10x is insufficient to reach the sized position, scale the position down to fit, don't increase leverage.

### Per-symbol cooldown

After a position closes (any reason), no new entries on that symbol for **6 hours**.

### Backtest acceptance criteria

A parameter set is acceptable for live deployment only if all of these hold on out-of-sample data covering 2020-03 (COVID crash), 2022 (full year — multiple drawdowns), 2024-08 (yen carry unwind):

- Total return > buy-and-hold BTC on equivalent capital
- Max drawdown < 35%
- Sharpe > 1.0
- Win rate ≥ 35%
- Average winner ≥ 1.6 × average loser
- At least 100 trades in the backtest window

---

## Strategy 2 — LLM Event Router (⛔ FALSIFIED on HL perps, 2026-05-23)

> **FALSIFIED on Hyperliquid perps — paused 2026-05-23.** Live result: **7
> closed trades, 0 real wins, −$8.32**; *not one reached its take-profit.*
> Root cause (from the actual theses, not a code bug): the router **chases
> already-priced public news**, **enters after the move** (long after a 27%
> pop, short after a breakdown), trades **headlines in isolation, long into a
> falling market (no regime filter)**, and treats a **plausible LLM narrative
> as a calibrated prediction.** An LLM reacting to public RSS slower than the
> market has **no informational edge**. This is the same negative result as
> Strategy 1, generalised: **PREDICTIVE strategies have no edge here;
> STRUCTURAL ones (Polymarket arb) do.** The **asymmetric Polymarket** sub-
> strategy below rests on the *same* predictive premise → it must be
> **paper-proven on the calibration scoreboard before any real money**, not
> auto-funded. If this strategy is ever revived for perps, it needs at
> minimum: an **anti-chasing gate** (reject coins that already moved in-thesis),
> a **regime/trend filter**, **horizon-matched stops**, and a **hard-catalyst-
> only** gate — and even then the public-news edge is thin. See `CLAUDE.md`
> Status "PIVOT" box + `docs/STATE.md`. The spec below is preserved as the
> historical design.

**Venues:** Hyperliquid (perps) or Polymarket. (Bybit code is dormant per `docs/05-api-integrations.md → Bybit`.)
**Automation:** **Fully automatic on Hyperliquid** (Phase A, live 2026-05). Proposals at or above the auto-execute confidence floor (`LIVE_AUTO_EXECUTE_CONFIDENCE_FLOOR`, currently **0.60**) are placed automatically after a final risk re-check; the risk rails still filter every one. The Telegram approval-card path remains for floors set above the band. Polymarket stays operator-approved until funded.
**Frequency:** EventScanner tick is configurable (`SCANNER_INTERVAL_SECONDS`, default 120s). A parallel hourly proactive market sweep (`MARKET_SWEEP_*`) evaluates the top-liquidity universe directly.
**Capital allocation:** Up to 60% of active capital (the binding constraint is per-position margin cap from `docs/03-risk-rules.md`, not this percentage).

### What this strategy does

This is now the **primary engine**. With Strategy 1 killed, the LLM event router covers the full universe of tradeable catalysts:

1. *Directional perps plays* — news / sentiment / on-chain catalysts where Hyperliquid is the cleanest expression (post-CPI moves, ETF flow data, breaking macro events, major liquidation cascades).
2. *Asymmetric Polymarket bets* (new sub-strategy, see below) — markets where Polymarket's implied probability is materially lower than operator/LLM consensus.
3. *Hedges* — combined perp + Polymarket positions where you want directional exposure with bounded downside.

The LLM evaluates each catalyst for: *is this tradeable?* and *where is the cleanest expression?* and emits a **calibrated confidence score** (0.0–1.0) that the risk manager consumes directly for sizing.

### Sub-strategy: Asymmetric Polymarket bets

A specific Polymarket play type that gets explicit treatment because it's the highest-EV opportunity the LLM is positioned to find:

**Setup signature:**
- Polymarket implied probability is in the **5%–20%** range (low-priced binary outcomes).
- Operator + LLM consensus estimate true probability at **30%+**.
- The mispricing is driven by an information edge (operator/LLM has reasoned through the catalyst chain that the market hasn't fully priced) rather than just market thinness.

**Why this is the high-EV slot:**
- EV calculation: 30% × $1.00 − 70% × $0.15 = +$0.195 expected per $0.15 spent → ~130% expected return per shot.
- Even if true probability is overestimated by half (true = 15%, not 30%), EV is still positive: 15% × $1.00 − 85% × $0.15 = +$0.0225 per share.
- The asymmetric payoff means a $100 bet can return $666 if it hits at $0.15 entry → resolution $1.00.

**LLM responsibilities for these bets:**
- Identify the candidate market.
- Estimate true probability with a justification trail in the proposal (the operator approves on Telegram, so the reasoning is auditable).
- Emit `confidence` directly tied to the probability-edge magnitude:
  - 30%+ true prob vs 5–10% market price → confidence 0.90+ (25% equity tier)
  - 25–30% true prob vs 10–15% market → confidence 0.80–0.90 (15% tier)
  - 20–25% true prob vs 15–20% market → confidence 0.70–0.80 (10% tier)
  - <20% true prob estimate → don't propose

**Sizing:** confidence-graded per `docs/03-risk-rules.md`. The Polymarket per-position cap ($100 default, $200 hard cap) binds before the confidence tier on most account sizes — at $1000 equity and 25% tier, the math wants $250 risk, which is clamped to $100 by the per-position cap. That clamping is intentional: even at maximum confidence, no single Polymarket bet exceeds the per-position cap. The cap is the cap.

**Risk side:** worst case for an asymmetric Polymarket bet at $0.15 entry is the full $100 — i.e. 10% of a $1000 equity book lost on one bet. Five concurrent at the per-position cap = 50% book at risk if every single one resolves NO. The combined-drawdown halt at -60% from HWM provides the structural floor.

### Signal sources (poll every 5 min)

Defined in `docs/05-api-integrations.md`:

1. **News:** CryptoPanic API, CoinDesk RSS, The Block RSS.
2. **Social:** X/Twitter via paid API or Nitter-based RSS (Phase 1).
3. **On-chain:** Whale Alert API, Etherscan/Solscan for major wallet movements.
4. **Market structure:** Funding rate extremes (Coinalyze), open interest jumps, liquidation cascades.
5. **Polymarket market metadata:** Gamma API — new markets, markets nearing resolution, large pricing moves, low-priced markets (the asymmetric-bets sub-strategy specifically scans this feed for candidates).

### Pre-LLM filter

Cheap rules first to avoid burning tokens:

- Item must be < 60 minutes old.
- Must not be a duplicate (hash + 24h dedup window).
- **Relevance pre-filter** (`EVENT_RELEVANCE_ENABLED`, default on): a free, rules-based gate — only items naming a coin in `MARKET_SWEEP_SYMBOLS` (ticker or alias) pass. **When the Haiku triage gate is on this regex is loosened**, because Haiku (not a regex) then judges relevance — wider, smarter intake.

### Live inference pipeline (Phase A, 2026-05)

The single-call path below is the legacy skeleton; the live pipeline runs these stages in order, each cheaper-screens for the next so the daily $5 budget lasts the whole day:

1. **Relevance pre-filter** (free, rules-based) — see above.
2. **Haiku triage gate** (`LLM_TRIAGE_ENABLED`, live; `src/thabrew/llm/triage.py`). One cheap `claude-haiku-4-5-20251001` call screens the surviving fresh news and keeps only genuinely-tradeable catalysts (max `LLM_TRIAGE_MAX_KEEP`, default 8). This is the stage that stops the bot going blind mid-day on budget — without it, the budget hit "over" 176× in 31h and produced only ~15 signals. Logged as `triage_selected in=N kept=M`.
3. **Sonnet multi-angle** (`src/thabrew/llm/multi_angle.py`) — for each kept item, three parallel `claude-sonnet-4-6` calls: a **BULL** (strongest case for), a **BEAR** (strongest case against, ordered to take the opposite side), and a **SYNTHESIZER** (the only output that gets executed). **Confidence is merit-based (2026-05-22):** because bull and bear are adversarial *by assignment* they disagree on almost every item, so the synthesizer applies **no** flat mechanical penalty for disagreement (the old `avg / −0.10 / −0.15` rule crushed every score into a 0.60–0.64 cluster). Instead it judges whether the bull thesis survives the bear's *specific* objections and scores across the full **0.60–0.95** range; below genuine 0.60 conviction it emits nothing.
4. **Opus verifier** (`src/thabrew/llm/verifier.py`) — fires only on proposals with confidence ≥ `LLM_VERIFICATION_THRESHOLD`. A `claude-opus-*` second opinion; strong opposite-side disagreement vetoes the trade, agreement averages in.
5. **Risk manager → auto-execute** — survivors hit the risk rails (`docs/03-risk-rules.md`); those ≥ the auto-execute floor are placed automatically.

### LLM prompt structure

Model: `claude-sonnet-4-6` (default). Fallback to `claude-haiku-4-5-20251001` if cost budget exceeded. (The legacy single-call template below is still the per-angle base prompt the multi-angle overlays wrap.)

Prompt template lives in `src/llm/prompts/event_analysis.py`. Skeleton:

```
SYSTEM: You are a multi-venue trading analyst. Evaluate the supplied items for
tradeable setups. For each setup, decide the cleanest expression: a directional
trade on Hyperliquid perps, a binary outcome bet on Polymarket, or both as a
hedge. Output strict JSON. Do not invent items. Do not produce signals with
confidence below 0.6.

USER:
<context>
  Portfolio: <serialized state>
  Open positions (all venues): <list>
  Recent trades 24h: <list>
  Available Polymarket markets matching items: <list of slugs with current prices>
  Account equity: <number>
</context>

<items>
  <item id="..." type="news|social|onchain|market" timestamp="..." symbols="...">
    <content>...</content>
  </item>
  ...
</items>

<venue_selection_heuristics>
  - Discrete binary outcome with clean resolution date (Fed meeting, ETF
    decision, election) → Polymarket if a market exists with sufficient
    liquidity (>$50k 24h volume).
  - Expected directional price reaction (post-CPI BTC move, momentum from
    breaking news) → Hyperliquid perps.
  - Asymmetric setup where you want both upside and downside protection
    → hedge (e.g., long Polymarket "rate cut YES" + short HL BTC perp).
  - No suitable Polymarket market → default to Hyperliquid.
  - Skip if neither venue offers a clean expression.
</venue_selection_heuristics>

<schema>
  {
    "proposals": [
      {
        "item_ids": ["..."],
        "venue": "hyperliquid" | "bybit" | "polymarket" | "hedge",
        "symbol_or_market": "BTC" | "ETH" | "<polymarket-slug>" | "<hedge-pair>",
        "side": "long" | "short" | "yes" | "no",
        "thesis": "1-2 sentences, what the setup is",
        "catalyst": "what specifically moves it",
        "confidence": 0.0-1.0,
        "time_horizon_hours": <int>,
        "suggested_stop_pct": <float>,        // perps only; null for polymarket
        "suggested_tp_pct": <float>,           // perps only; null for polymarket
        "polymarket_entry_price_max": <float>, // polymarket only; max we'll pay per share
        "polymarket_target_price": <float>,    // polymarket only; price to sell back at
        "risk_flags": ["..."]
      }
    ]
  }
</schema>
```

### Post-LLM filter

- Drop proposals with `confidence < 0.60` (the risk manager's `LOW_CONFIDENCE` floor; this is a pre-check so the operator isn't pinged with unactionable proposals).
- Drop proposals for symbols/markets where we already have an open position (would trip the risk manager's `NO_AVERAGING` / `POLYMARKET_DUPLICATE` checks anyway, but better to filter early).
- For perp proposals: drop if `suggested_stop_pct > 10%`.
- For Polymarket proposals: drop if `polymarket_entry_price_max < $0.05` or `> $0.95` (avoid extreme-edge bets where one outcome already priced near certainty).
- Cap proposals per scan cycle at 3.

### Telegram approval flow

For each surviving proposal, send a Telegram message. Format varies by venue.

**Perps proposal (confidence 0.85 example, $1000 account):**

```
🎯 Event Setup — BTC LONG (Hyperliquid)
Confidence: 0.85 → 15% tier
Catalyst: ETF inflow data + funding flip negative
Thesis: Institutional flows accelerating, market positioned short
Suggested: stop 3.5%, TP 7.0%
Horizon: ~24h
Risk budget: $150 at risk; sized to 20x cap → 0.075 BTC notional ≈ $6,000
Margin posted: ~$300 (within 40% single-position cap)

[ Approve ] [ Reject ] [ Snooze 30m ]
```

**Asymmetric Polymarket proposal (confidence 0.90, $1000 account):**

```
🎯 Asymmetric Bet — "Fed cuts in June?" YES @ $0.15 (Polymarket)
Confidence: 0.90 → 25% tier, clamped to $100 per-position cap
Market: 15% YES (Polymarket implied prob)
LLM/operator estimate: ~35% true prob — 20pp edge
Catalyst: Powell dovish testimony + soft CPI + Treasury yields rolling over
Thesis: Market still anchored on "no cut" base case. Information edge:
        the testimony language pattern matched the Sept 2024 pivot setup.
Position: $100 = ~666 shares at $0.15
Target exit: sell back at $0.40 (~$167 profit) OR hold to resolution
Worst case: -$100 if NO resolves
Resolves: June 18, 2026

[ Approve ] [ Reject ] [ Snooze 30m ]
```

**Hedge proposal (LLM combines two legs as one approval):**

```
🎯 Hedge Setup — BTC + Polymarket
Confidence: 0.80 → 15% tier split across legs
Catalyst: Spot ETF decision Friday
Thesis: Win either way — long BTC perp + long "ETF approved NO" provides
        upside if approved (perp wins) and downside protection if rejected
        (Polymarket wins).
Leg 1: BTC long, HL, ~$3000 notional, stop 2%, TP 5%, ~$150 margin
Leg 2: "ETF approved NO" YES, Polymarket, $50 at $0.30/share

[ Approve ] [ Reject ] [ Snooze 30m ]
```

Auto-reject if no response in 15 minutes.

### Position sizing

Confidence-graded per `docs/03-risk-rules.md`. Tiers:

| LLM `confidence` | Equity at risk | Notes |
|---|---|---|
| ≥ 0.90 | 25% | High-conviction asymmetric setups |
| 0.80 – 0.90 | 15% | Strong setup, multiple confirming signals |
| 0.70 – 0.80 | 10% | Moderate edge, single clear catalyst |
| 0.60 – 0.70 | 5% | Marginal — still tradeable, sized small |
| < 0.60 | rejected | LLM should not produce these; if it does, the risk manager rejects |

**Perps:** the risk-dollar budget feeds the sizing math (`docs/03-risk-rules.md → Confidence-graded sizing`). Leverage cap (20x default) and single-position margin cap (40% of equity) clamp the position size. The result is meaningful but bounded.

**Polymarket:** the risk-dollar budget is also confidence-graded but the Polymarket per-position cap ($100 default, $200 hard cap) binds first on most account sizes. The cap exists because Polymarket has no exchange stops — worst case is the full position cost. A $100 max per bet is consistent with the venture philosophy (5+ concurrent asymmetric bets at $100 = $500 = 50% of a $1000 book at risk across diversified catalysts, which is the right shape).

**Hedge:** the LLM proposes a split. Each leg goes through the risk manager independently. Combined risk-dollars across both legs must not exceed the higher-tier budget of the two confidences.

### Exit rules

**Perps positions:** stop and TP placed at entry. Hard time-stop at `time_horizon_hours × 1.5`. Manual close via `/close` Telegram command.

**Polymarket positions:**

- **Target sell-back**: when mark price reaches `polymarket_target_price`, sell back to capture profit before resolution.
- **Behavioral stop**: if mark price drops 50% from entry AND time-to-resolution > 24h, sell back to limit loss.
- **Catalyst-failed exit**: daily, the LLM re-evaluates each open Polymarket position. If the original catalyst has clearly not materialized (LLM confidence drops < 0.4), sell back regardless of P&L.
- **Hold to resolution**: if no exit signal fires, hold to resolution. Winning shares auto-redeem via the daily redemption script.

---

## Strategy 3 — Polymarket Structural Arbitrage Scanner

**Venue:** Polymarket only.
**Automation:** Fully automated. No human approval required (these are deterministic math trades).
**Frequency:** Every 60 seconds.

> **Status (2026-05-24):** BUILT + migrated to **CLOB V2** + tested, but LIVE
> automation is **SHELVED — blocked by Polymarket's upstream deposit-wallet API
> bug** (`py-clob-client-v2` `/auth/api-key` is ECDSA-only; can't mint creds for
> the operator's MetaMask deposit wallet). Geoblock solved (run local);
> scraped-creds circumvention abandoned (TOS/safety). The **$0 shadow scanner**
> still runs live and finds ~0 opportunities (confirming Track A: arb is rare).
> A watcher (`scripts/pm_v2_api_watch.py`) pings when the upstream fix lands →
> resume. Full detail: `docs/POLYMARKET-V2-MIGRATION.md`, `docs/STATE.md`.

> **Status (2026-05-21, Phase 7.5):** BUILT (entry-path) —
> `src/thabrew/strategies/polymarket_arb_scanner.py` reuses the frozen
> Track A edge math, emits YES+NO hedge legs through
> `evaluate_polymarket_order` + `PolymarketExecutor`, with a
> 2-concurrent-arb cap and per-position/depth sizing. Credential-gated
> in `main.py`. Exit-path (mark-monitoring + on-chain redemption)
> pending. See `docs/STATE.md → §1 Phase 7.5`.

### What this strategy does

Hunts for purely structural mispricings on Polymarket where the math says profit is guaranteed (or near-guaranteed) regardless of opinion on the underlying outcome. No LLM involved.

### Mispricings tracked

**1. Negative-spread arbitrage**

For any binary market: `YES_ask + NO_ask < $0.98` (with 2% buffer for fees).

If YES asks at $0.42 and NO asks at $0.55, total $0.97 — buy both, lock in $1.00 payout at resolution, profit $0.03 minus fees. Capital-locked-up cost is the duration risk.

Check criteria before executing:

- Combined edge ≥ 1.5% after fees.
- Both legs have liquidity for our intended size (max 5% of last-hour volume).
- Resolution date within acceptable range (1h–180d).
- Total position cost ≤ $100 (the new per-position cap; arbitrage proposals derive a deterministic confidence — typically 0.85 for clean negative-spread setups — which under the 15% tier on a $1000 account is $150 → clamped to $100 by the cap).

**2. Stale-price arbitrage post-news**

The structural scanner subscribes to the same news feed as Strategy 2. When a high-relevance item lands AND there's a Polymarket market about that exact event AND the market price hasn't moved more than 1% in the past 60 seconds → the price is stale.

Without invoking the LLM (which adds 5-30 seconds of latency), execute a small position on the news-direction side, with a tight target-sell at the price the market should reach within 15 minutes. This is a race against other bots — first execution wins.

Sizing for stale-price arb: confidence tier 0.70–0.80 (10% equity-at-risk) clamped to half the standard per-position cap → **$50 max per stale-price bet**. Lower confidence than negative-spread arb, so less capital.

**3. Cross-market inconsistency arbitrage**

When Polymarket has multiple markets on the same underlying with logically inconsistent implied probabilities. Example:

- "BTC > $95k by July" trades at 55%.
- "BTC > $100k by July" trades at 60%.

This is incoherent — the lower threshold MUST be ≥ the higher threshold. Buy NO on "BTC > $100k" + buy YES on "BTC > $95k" generates a positive expected return that's mathematically locked.

This is rare but high-conviction when it appears. Most cases need the bot to maintain a model of which markets are related (LLM-tagged at market discovery time, cached).

### Risk manager interaction

Strategy 3 still goes through the risk manager — the Polymarket-specific checks (position size, total exposure, market liquidity, resolution date) apply. The difference from Strategies 1 and 2 is that there's no operator approval step. Risk manager approves → bot executes.

### Acceptance for live deployment

Strategy 3 deploys only after:

- Strategy 2 (LLM event router) is live and stable. With Strategy 1 killed, the gating dependency is the LLM router being operational — Strategy 3 piggybacks on the news feed Strategy 2 already consumes.
- Strategy 3 has paper-traded for 7 days with positive net-of-fees P&L.
- The first 5 real executions are operator-reviewed (manual check that math is correct before scaling).

---

## Strategy 4 — Memecoin / Early-Listing Sniper (OPTIONAL, Phase 9)

**Venue:** Hyperliquid (when HL lists a new perp); future support for direct on-chain DEX sniping on Solana / Base is out of scope.
**Automation:** Fully automated.
**Frequency:** Continuous WebSocket subscription to HL's `meta` channel for new-listing events; intra-listing price polling at 1-second cadence for the first hour.
**Default:** **OFF.** Toggle via `STRATEGIES_MEMECOIN_ENABLED=true` in `.env`. When disabled, the scanner is not constructed and the strategy contributes zero overhead.

### What this strategy does

When Hyperliquid lists a new perp, the first few hours typically exhibit an asymmetric setup: price discovery is chaotic, but if the listing has a clear narrative (mainstream memecoin, social momentum) the median outcome is a sharp impulse move in the first 1–4 hours. The sniper aims to capture a small piece of that move with strict risk bounds — never the home run, always the bounded asymmetric bet.

### Setup signature

- New listing detected on HL within the last 5 minutes.
- 1-second moving average of trades shows directional impulse (≥ 5 consecutive 1-second buckets in the same direction).
- 24h volume since listing > $500k (rules out completely illiquid listings).
- Symbol matches a `WHITELISTED_MEMECOIN_PATTERNS` regex (operator-curated list of allowed narratives).

### Risk bounds (hard, not negotiable)

| Constraint | Value |
|---|---|
| Max total equity allocated to Strategy 4 | **15%** |
| Max concurrent Strategy 4 positions | **2** |
| Max single Strategy 4 position margin | 10% of equity (tighter than the 40% global cap) |
| Stop-loss distance | 8% from entry (wider than perp default — memecoins move) |
| Hold-time stop | 4 hours max from entry |
| Confidence | Derived from listing-momentum proxy; capped at 0.80 (15% tier) regardless of input |

The confidence cap is deliberate: the system should not be allowed to size memecoin bets at the 25% tier even if a momentum proxy says so. The structural uncertainty of new listings means we don't trust the high-confidence end of the tier table here.

### Why this is OPTIONAL

- The setup category is structurally noisy and not core to the venture thesis.
- The operator may want it off entirely depending on book-volatility tolerance.
- Implementation depends on HL's new-listing event channel + WS infrastructure that isn't built yet (Phase 9 deliverable).

### Implementation status

**Not implemented.** Deferred to Phase 9. Spec exists so the risk manager / settings / dispatcher know about it; no scanner module yet. When implementation begins, the new file is `src/thabrew/strategies/memecoin_scanner.py` and the setting `settings.strategies_memecoin_enabled` (default False) gates construction in the runtime composer.

---

## How to extend with a new strategy

1. Add strategy spec to this file.
2. Implement scanner in `src/strategies/<name>_scanner.py` that emits a `*Signal` Pydantic object **carrying a confidence score**. Confidence is now a required input to the risk manager's sizing math; a strategy that cannot produce one must justify a default value in this doc and emit it explicitly.
3. Add routing rule to the dispatcher.
4. Update `docs/03-risk-rules.md` if the strategy needs new risk parameters (e.g. Strategy 4's tighter per-position margin cap).
5. Paper trade. Tiny live. Scale. No skipping.

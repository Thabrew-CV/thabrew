# 03 — Risk Rules

The single most important file in this repo. Read fully before touching anything in `src/risk/`.

The risk manager is a **pure synchronous function** that takes a proposed order and account state, and returns either an approved-and-sized order or a rejection with reason. It has no side effects beyond logging. Every trade in the system passes through it. There is no override path in code.

Venue affects the rules. Crypto perps (Hyperliquid, Bybit) and Polymarket are treated differently. The risk manager routes to the appropriate check chain based on the proposed order's venue field.

---

## Philosophy

**Venture-style high-variance.** Concentrated positions in high-conviction asymmetric setups, sized aggressively by LLM-emitted confidence. The system is designed to take meaningful swings at meaningful edges — it is **not** a fixed-2%-per-trade vol-targeting book. Most strategies will produce few signals; when they fire, they fire big.

The risk floors below cap *single-position blow-up* (40% of equity worst case, isolated margin) and *combined drawdown* (60% from HWM → full halt). They do **not** cap per-trade volatility. The expectation is wins large enough to compound, losses large enough to hurt, and a halt path that prevents the book from going to zero.

Anything in this doc that looks "too aggressive" relative to a traditional retail bot is intentional. The previous conservative-sizing policy was discarded 2026-05; do not reintroduce per-trade fractional-Kelly logic without explicit operator direction.

---

## Hard floors — regardless of risk mode

These never relax. Operator cannot override them via config; a code change is required, and the bot refuses to start until the change is confirmed via Telegram at boot. If a future strategy appears to need any of these relaxed, stop and ask the operator.

1. **The risk manager always runs.** Every order — perp or Polymarket, paper or live, LLM-routed or scanner-emitted — passes through `evaluate_*_order` before reaching `src/execution/`. No bypass branches in code.
2. **Exchange stops attached at entry** for every perp position. Single API call with stop + TP attached. If stop attachment fails, the entry is immediately cancelled (`STOP_ATTACHMENT_FAILED`).
3. **No averaging into losing positions.** Same symbol + same direction already open → reject.
4. **Operator approval gates every LLM-router signal** (Strategy 2). The risk manager approval is necessary but not sufficient — the operator must additionally tap "Approve" on the Telegram card within 15 minutes, or the signal expires.
5. **Isolated margin only.** Cross-margin is refused at the venue-client layer. Worst-case single-position loss is bounded by the margin posted.
6. **No liquidation-beyond-deposit leverage configurations.** The bot must verify (at startup, per venue) that leverage settings cannot produce a balance below zero. On Hyperliquid + Bybit isolated mode this is the venue default; the verifier check is belt-and-braces.

---

## Confidence-graded sizing

Replaces the old fixed-2%-per-trade rule. Every `ProposedOrder` carries a `confidence: float ∈ [0, 1]`. The risk manager maps confidence to a risk-dollar fraction of equity:

| Confidence | Equity at risk |
|---|---|
| ≥ 0.90 | 30% |
| 0.80 – 0.90 | 25% |
| 0.70 – 0.80 | 20% |
| 0.60 – 0.70 | 8% |
| < 0.60 | **Rejected** — reason `LOW_CONFIDENCE` |

> **Operator revision (2026-05):** tiers raised from the original 5/10/15/25 to **8/20/25/30** to bet bigger as confidence rises. Hard caps (40% margin/position, 20x leverage, 5 concurrent) are unchanged and still bind first.

Where confidence comes from:

- **LLM-router signals (Strategy 2):** Claude emits a calibrated probability estimate as part of the structured proposal. The LLM prompt explicitly demands a probability, not a vibe. This is the canonical source of `confidence` in production.
- **Polymarket arb scanner (Strategy 3):** confidence is derived deterministically from edge size (e.g. 5pp negative-spread mispricing → 0.85 tier; 2pp → 0.70 tier). Mapping table lives in `src/thabrew/strategies/polymarket_arb_scanner.py`.
- **Trend-style signals (Strategy 1 — KILLED, see `docs/02-strategies.md`):** if a future trend strategy reuses this path, it defaults to confidence 0.65 (the 0.60–0.70 tier). Aggressive sizing on trend signals is opt-in and requires the strategy to emit its own confidence score.
- **Memecoin sniper (Strategy 4, optional, Phase 9):** confidence is derived from listing-momentum proxies. Tiers apply identically.

A confidence value outside `[0, 1]` is treated as malformed and rejected. The pipeline coerces `None` to 0.65 at the proposal-construction boundary so legacy callers don't silently produce zero-sized orders.

### Sizing math

```
tier_pct      = confidence_tier(proposed.confidence)   # 0.08 / 0.20 / 0.25 / 0.30
risk_dollars  = equity * tier_pct
stop_distance = entry_price * proposed.suggested_stop_pct
quantity      = risk_dollars / stop_distance
notional      = quantity * entry_price
required_lev  = notional / equity

# 1. Leverage cap: shrink the position, never raise leverage.
if required_lev > max_leverage:
    quantity     = (equity * max_leverage) / entry_price
    notional     = quantity * entry_price
    required_lev = max_leverage

# 2. Single-position margin cap: under isolated margin, worst-case
#    single-position loss = margin_posted. Bound margin_posted at
#    max_single_position_margin_pct * equity.
margin_posted = notional / max(required_lev, 1.0)
margin_cap    = max_single_position_margin_pct * equity
if margin_posted > margin_cap:
    notional      = margin_cap * required_lev
    quantity      = notional / entry_price
    margin_posted = margin_cap
    # required_lev unchanged; the worst-case loss is now ≤ margin_cap.
```

The cap order matters: leverage first (so a high-confidence small-stop signal can't synthesise crazy leverage), then margin (so worst-case loss is bounded). A signal that bumps both caps will see its risk-dollar budget go *unused* — that's correct. The caps are the binding constraint, not the tier.

---

## Part A — Hard limits for crypto perps (Hyperliquid, Bybit)

| Rule | Default | Hard cap | Config key |
|---|---|---|---|
| Per-trade equity at risk | confidence-tiered (8/20/25/30%) | tiered — no overall cap | `risk.confidence_tiers` |
| Minimum confidence for entry | 0.60 | 0.50 (hard floor) | `risk.min_confidence_for_entry` |
| Max single-position margin | 40% of equity | 50% | `risk.max_single_position_margin_pct` |
| Max concurrent perp positions | 5 | 7 | `risk.max_concurrent_perp_positions` |
| Max leverage per position | 20x | 25x | `risk.max_leverage` |
| Max same-direction notional exposure | 800% of equity | 1000% | `risk.max_directional_exposure` |
| Daily loss limit | -25% of starting day equity | -30% | `risk.daily_loss_limit` |
| Drawdown halt | -60% from HWM | -70% | `risk.drawdown_halt` |
| Per-symbol cooldown after close | 6h (trend) / 0h (event) | — | `strategies.<name>.cooldown_hours` |

`max_directional_exposure` is intentionally permissive (800% default) because under the new sizing math a single position can hit 800% notional (40% margin * 20x leverage). Five concurrent same-direction positions at the margin cap would imply 4000% notional, which is well past the directional cap, so the cap remains a real constraint — it bounds *correlation risk* across multiple positions, not single-position size. Single-position size is bounded by the margin cap. Operator can tighten via config if real-world fills show high cross-position correlation.

---

## Part B — Hard limits for Polymarket

| Rule | Default | Hard cap | Config key |
|---|---|---|---|
| Max USD per position | $100 | $200 | `risk.polymarket_max_per_position` |
| Max total Polymarket exposure | 40% of active capital | 50% | `risk.polymarket_max_total_exposure_pct` |
| Max concurrent Polymarket positions | 7 | 10 | `risk.polymarket_max_positions` |
| Minimum market 24h volume | $50,000 | — | `risk.polymarket_min_market_volume` |
| Minimum time to resolution | 1 hour | — | `risk.polymarket_min_time_to_resolution_hours` |
| Maximum time to resolution | 180 days | — | `risk.polymarket_max_time_to_resolution_days` |
| Minimum entry price per share | $0.05 | — | `risk.polymarket_min_entry_price` |
| Maximum entry price per share | $0.95 | — | `risk.polymarket_max_entry_price` |
| Pre-trade liquidity check | Our size ≤ 5% of last-hour volume | — | — |

Polymarket positions use the same confidence-graded sizing math at the proposal layer, but the per-position cap binds first in practice — the operator's "Asymmetric Polymarket bets" sub-strategy (`docs/02-strategies.md → Strategy 2`) explicitly relies on this cap to size aggressively at high confidence without one mispriced market eating the book.

---

## Pre-trade checks — crypto perps (run in order)

The risk manager receives `ProposedOrder(signal_id, venue, symbol, side, suggested_stop_pct, suggested_tp_pct, source_strategy, entry_price_ref, confidence)`.

Checks in order. First failure → reject.

### 1. Global state checks

1. **Bot not halted.** If `bot.status != "running"`, reject. Reason: `BOT_HALTED`.
2. **Drawdown not breached.** Reject. Reason: `DRAWDOWN_LIMIT_REACHED`. (The drawdown orchestrator is the *initiator* of the halt; this check is a belt-and-braces against race conditions.)
3. **Daily loss limit not breached.** Reason: `DAILY_LOSS_LIMIT_REACHED`.

### 2. Proposal-sanity checks (state-independent)

4. **Confidence in range.** `0 ≤ confidence ≤ 1` and `confidence ≥ min_confidence_for_entry` (default 0.60). Reason: `LOW_CONFIDENCE`.
5. **Stop is sane.** `suggested_stop_pct` between 0.3% and 10%. Reason: `STOP_OUT_OF_RANGE`.
6. **Risk:reward.** `suggested_tp_pct / suggested_stop_pct >= 1.2`. Reason: `INSUFFICIENT_RR`.

### 3. Portfolio-level checks (sizing-independent)

7. **Position count.** Open perp positions ≥ limit → reject. Reason: `MAX_POSITIONS_REACHED`.
8. **No averaging.** If symbol already has an open position in same direction → reject. Reason: `NO_AVERAGING`.
9. **Symbol cooldown.** Reason: `SYMBOL_COOLDOWN`.

### 4. Sizing

Apply the confidence-graded sizing math above. Caps fire in order: leverage cap → single-position margin cap. The sizing block can itself produce rejection reasons:

- `LOW_CONFIDENCE` — confidence below floor (caught earlier as a sanity check, but also a safety net inside sizing).
- `ZERO_SIZE` — math collapses to non-positive quantity (degenerate inputs).

### 5. Sizing-dependent checks

10. **Directional exposure.** Would push same-direction notional above `max_directional_exposure × equity` → reject. Reason: `DIRECTIONAL_EXPOSURE_LIMIT`.
11. **Liquidity check.** Symbol's 24h volume ≥ **$2M** (lowered from $10M, operator 2026-05-22) **and** our size ≤ 0.5% of last-hour volume. Reason: `INSUFFICIENT_LIQUIDITY`. The absolute 24h floor is a coarse "is this market alive" gate; the **size-relative 0.5%-of-last-hour cap is the precise guard** that actually protects entry/exit at our small position sizes. On Hyperliquid even active mid-alts (BNB ~$7M/24h) sit under $10M, so the old floor needlessly excluded tradeable-for-us markets while the size cap already bounds slippage. Not a hard cap — tunable in `RiskConfig.min_perp_24h_volume_usd`.
12. **Minimum notional.** `notional ≥ exchange.min_notional`. Reason: `BELOW_MIN_NOTIONAL`.

Return `ApprovedOrder(proposed, quantity, leverage, stop_price, tp_price, notional_usd, risk_dollars)`.

> **Execution-layer dust guard (2026-05-22, separate from the risk manager).**
> The risk manager sizes against *equity*, but on a near-empty margin account
> the exchange can *partially* fill far below the sized notional (live example:
> risk sized ~$68 but only $0.09 filled). The HL client therefore rejects any
> fill below `HYPERLIQUID_MIN_ORDER_NOTIONAL_USD` (default $5) — it closes the
> scrap and raises `entry_rejected`, the same operator outcome as a margin
> rejection — instead of keeping a pointless dust position. This lives in
> `src/thabrew/execution/hyperliquid_client.py`, not the risk manager, because
> the dust only appears *after* the fill. See `docs/01-architecture.md`.

---

## Pre-trade checks — Polymarket (run in order)

The risk manager receives `ProposedPolymarketOrder(market_slug, outcome, max_entry_price, target_exit_price, position_size_usd, source_strategy, raw_signal_id, confidence)`.

### 1. Global state checks (same as perps)

1. Bot not halted.
2. Drawdown not breached (uses combined portfolio HWM).
3. Daily loss not breached.

### 2. Confidence

4. **Confidence in range and above floor.** Reason: `LOW_CONFIDENCE`.

### 3. Polymarket portfolio checks

5. **Position count.** Open Polymarket positions ≥ limit → reject. Reason: `POLYMARKET_MAX_POSITIONS`.
6. **Total exposure.** Current open Polymarket USD + this position > limit → reject. Reason: `POLYMARKET_EXPOSURE_LIMIT`.
7. **No duplicate.** Same `market_slug` + `outcome` already open → reject. Reason: `POLYMARKET_DUPLICATE`.
8. **No hedge against self.** Same `market_slug` opposite outcome already open → reject (unless this is part of an explicit hedge proposal flagged in metadata). Reason: `POLYMARKET_SELF_HEDGE`.

### 4. Market-level checks

9. **Market volume.** 24h volume ≥ $50k. Reason: `POLYMARKET_THIN_MARKET`.
10. **Resolution window.** Resolution time between 1h and 180d. Reason: `POLYMARKET_RESOLUTION_OUT_OF_RANGE`.
11. **Market liquidity.** Order book has sufficient size at or below `max_entry_price`. Reason: `POLYMARKET_INSUFFICIENT_LIQUIDITY`.

### 5. Position-level checks

12. **Entry price sane.** `max_entry_price` between $0.05 and $0.95. Reason: `POLYMARKET_PRICE_OUT_OF_RANGE`.
13. **Position size cap.** `position_size_usd` ≤ per-position cap ($100 default). Reason: `POLYMARKET_POSITION_TOO_LARGE`.
14. **Minimum order.** Shares to be purchased ≥ 5 (Polymarket protocol minimum). Reason: `POLYMARKET_BELOW_MIN_SHARES`.

If all pass, compute shares to buy:

```
shares = floor(position_size_usd / max_entry_price)
```

Return `ApprovedPolymarketOrder(market_slug, outcome, shares, max_entry_price, target_exit_price)`.

---

## Order placement contract (crypto perps)

After approval, `src/execution/` must:

1. Place the entry order **with stop and TP attached in the same API call**.
2. If stop attachment fails, **immediately cancel the entry order**. Reject with `STOP_ATTACHMENT_FAILED` log + Telegram alert.
3. There is no "we'll add the stop after" path.
4. Margin mode must be **isolated**. Cross-margin is refused at the venue-client layer (Hyperliquid: explicit per-asset isolated leverage set; Bybit: `accountType=UNIFIED` + per-position isolated mode).

## Order placement contract (Polymarket)

After approval, `src/execution/` must:

1. Place a limit order at or below `max_entry_price`, GTC.
2. Wait up to 30 seconds for fill. If unfilled, cancel and re-evaluate (price may have moved).
3. If filled, create `polymarket_positions` row with full state, compute mark price subscription.
4. Schedule a mark-price update task that runs every 5 minutes for this position until closed.
5. There is no exchange stop. The position is managed entirely by the bot's mark-price-monitoring task.

---

## Manual halt vs drawdown halt

Two failure modes, two halt behaviors, two intents. The bot is halted in all three of the `halted_*` statuses, but what "halted" *does* differs:

| Status | Trigger | New entries blocked? | Existing positions | Resume path |
|---|---|---|---|---|
| `halted_manual` | Operator `/halt` on Telegram | Yes | **Keep running.** Stops, TPs, trailing logic all continue. Operator can flatten explicitly with `/close_all` or per-symbol `/close`. | Operator `/resume` |
| `halted_drawdown` | Combined portfolio drawdown ≥ `drawdown_halt` from HWM | Yes | **Closed at market across all venues.** Open orders cancelled. | Operator runs the resume script with an explicit `--reset-hwm` confirmation flag |
| `halted_daily_loss` | Combined daily P&L ≤ `daily_loss_limit` from day's starting equity | Yes (perps + Polymarket) | **Keep running.** Existing stops/TPs manage them out. | Auto-resume at 00:00 UTC |

The pattern: **drawdown halt is a panic flatten**, because by the time we hit -60% from HWM we have evidence of a strategy failure mode that's actively hostile to remaining exposure. **Manual halt and daily-loss halt are entry freezes** — the system is fine, we just want to stop adding risk while we investigate or while the day resets.

`/close_all` is a separate Telegram command that flattens everything regardless of halt status. Using it does not change `bot.status`. This is the explicit operator-flatten path.

---

## Drawdown halt — behavior

Combined portfolio drawdown across all venues. When triggered (60% from HWM by default):

1. Set `bot.status = halted_drawdown` in DB and in-memory.
2. **Close all open perp positions at market.** Cancel open perp orders.
3. **Sell all open Polymarket positions back into their order books at best available price.** Cancel open Polymarket orders.
4. Send Telegram alert.
5. Refuse new signals until operator runs the resume script with explicit confirmation flag.

Restart resets the high-water mark to current equity (don't keep digging from old peak).

---

## Manual halt — behavior

Operator-initiated, via Telegram `/halt [reason]`.

1. Set `bot.status = halted_manual` in DB and in-memory.
2. **Existing positions keep their exchange-side stops/TPs and run.** No automatic flatten — the bot continues to manage them (trailing stop updates, time stops, reconciliation).
3. Refuse new signals until operator sends `/resume`.
4. `/resume` only transitions from `halted_manual` back to `running`. From `halted_drawdown` or `halted_daily_loss`, `/resume` does nothing — those have their own resume paths (drawdown: explicit script; daily-loss: 00:00 UTC auto).

If the operator wants to flatten on halt, the explicit sequence is `/halt` then `/close_all`. This is deliberate: most operator halts are "stop while I think," not "panic out."

---

## Daily loss halt — behavior

1. Set `bot.status = halted_daily_loss` in DB and in-memory.
2. Refuse new entries for the rest of the UTC day (both perps and Polymarket).
3. Existing positions continue to manage themselves (perp stops, Polymarket mark-monitoring).
4. Telegram alert.
5. Auto-resume at 00:00 UTC (status transitions back to `running`).

---

## Forbidden behaviors (must not appear in code)

These are signals something has gone wrong. Code review (human or Claude Code) should reject any PR containing them:

- ❌ "Move the stop further away" logic on perps.
- ❌ "Add to a losing position" logic on any venue.
- ❌ "Skip the risk check this once" branches.
- ❌ Perp stops as periodic checks rather than exchange-native orders.
- ❌ Polymarket positions sized as a percentage of remaining capital rather than fixed-dollar caps (the cap is the cap).
- ❌ Hardcoded credentials anywhere.
- ❌ `try / except / pass` blocks around exchange/CLOB API calls.
- ❌ `print()` for anything operational.
- ❌ Reading or writing equity values without going through the storage layer.
- ❌ Polymarket position state tracked in memory only — must persist to DB on every change.
- ❌ Per-trade fixed-fraction sizing (e.g. "2% of equity per trade"). The system is confidence-graded now. Any new strategy must emit confidence; if it cannot, default to 0.65 explicitly at proposal time rather than tier-bypassing.
- ❌ Cross-margin configurations. Isolated-only.

---

## Combined-portfolio considerations

Drawdown halt and daily loss limit are computed against **combined** equity across all venues, valued as:

```
total_equity = HL_balance
             + Bybit_balance               # only when Bybit access opens up; currently $0
             + Polymarket_USDC_available
             + sum(Polymarket_position_mark_value)
```

Polymarket positions are valued at mark price (best bid for sell side, best ask for buy side) for purposes of HWM and drawdown computation. They are *not* assumed to be worth $1.00 just because they might resolve favorably.

---

## Tightening vs loosening

- **Tightening** (lower caps): operator edits config, restart bot.
- **Loosening within hard caps**: same.
- **Loosening past hard caps**: code change to `RISK_HARD_CAPS` constant + Telegram approval at bot startup. Bot refuses to start without confirmation. This friction is on purpose.

---

## Change log

- **2026-05 (foundation charter — `docs/00-foundation.md`):** **No rail
  changed.** Governance/decisions recorded only:
  - **Global drawdown halt kept at 60%** by explicit operator decision,
    *overriding Claude's recommendation to tighten to 40%*. Claude's
    dissent is on record: a 60% halt on an unsupervised autonomous book
    means no human observes the descent and requires +150% to recover
    vs +67% at 40% — mathematically self-defeating for a max-return
    mandate. Operator accepts the trade-off; 70% hard cap + 25% daily
    halt remain firm beneath it. 60% was already the documented
    default, so no value/code change was made.
  - **Capital sub-floor context:** the venture sizing here assumes
    5–25% equity swings are dollar-meaningful. At the **current $100
    tranche** that produces sub-`min_notional` perp orders and
    fee-dominated Polymarket positions. Per `00-foundation.md §4` the
    $100 is the *final live exam, not a compounding engine*; all edge
    falsification is size-independent and runs in paper first. This is
    context for anyone reading the risk math at small capital — **no
    rail was relaxed to accommodate $100.**
  - **Autonomy vs Hard floor 4:** operator chose fully-autonomous
    operation; the Strategy-2 operator-approval hard floor is **not
    relaxed**. Reconciliation in `00-foundation.md §2b` (paper
    tournament is autonomous; live Strategy 2 keeps the approval gate
    until the documented friction process changes it).
- **2026-05 (this revision):** Conservative-sizing policy discarded. Confidence-graded sizing introduced. Single-position margin cap (40%) added as the binding constraint under isolated margin. Drawdown halt raised to -60% from -30%; daily loss raised to -25% from -8%; max leverage raised to 20x default; max concurrent perp positions raised to 5; Polymarket per-position cap raised to $100, total exposure cap to 40%, max concurrent 7. Hard floors section added codifying the always-on behaviors.

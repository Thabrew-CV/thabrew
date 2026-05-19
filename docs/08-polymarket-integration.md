# 08 — Polymarket Integration

Polymarket is the third venue in the system, added in the hybrid build. This doc covers how Polymarket works mechanically, what we trade on it, how it differs from the crypto perps venues, and the specific risk rules that apply.

Read fully before any work in `src/execution/polymarket_client.py` or `src/strategies/polymarket_*`.

> **Charter:** `docs/00-foundation.md` is the layer above this doc;
> `docs/03-risk-rules.md → Part B` is canonical for every Polymarket
> risk number. This file was reconciled 2026-05 to remove pre-pivot
> figures (see the Risk-rules section below). Research framing for the
> structural-arb and smart-money-copy ideas lives in
> `docs/research/track-a-structural-arbitrage.md` and
> `docs/research/track-b-whale-persistence-prereg.md`.

---

## Why Polymarket

Three reasons it earns a sleeve:

1. **Uncorrelated returns.** Polymarket outcomes resolve on real-world events (Fed decisions, elections, ETF approvals, geopolitical milestones). The P&L is largely uncoupled from crypto spot direction, which is what the rest of the book trades. A losing month in crypto trend doesn't necessarily mean a losing month here.
2. **LLM edge is real.** Polymarket markets price in a probability based on aggregate trader sentiment. An LLM with high-quality news/research ingestion can identify markets where its assessment of true probability differs materially from market price. This is exactly the kind of edge LLMs are good at — reading-and-reasoning, not predicting price action.
3. **Structural mispricings exist.** The order book is often thin, especially for newer or non-headline markets. YES + NO prices sometimes sum to < $1.00 (free money minus fees). Stale prices linger after news breaks. These are math edges, not opinion edges.

---

## What Polymarket is, mechanically

- **Venue:** A CLOB (Central Limit Order Book) running on Polygon (an Ethereum L2).
- **Asset traded:** Binary outcome shares. For a market like "Will Fed cut rates in June 2026?", there are two share tokens: YES and NO.
- **Prices:** Shares trade between $0.00 and $1.00. Price = market-implied probability. A $0.32 YES share means traders collectively give it a 32% chance.
- **Settlement:** At resolution, winning shares pay $1.00 each. Losing shares pay $0. So if you buy YES at $0.32 and it resolves YES, your return is $0.68 per share (213%). If it resolves NO, you lose your $0.32.
- **Currency:** USDC on Polygon (specifically USDC.e — the bridged version Polymarket uses).
- **Liquidity:** Variable. Headline markets (US elections, Fed decisions, BTC price) are deep. Niche markets are thin.
- **Exit before resolution:** You can sell shares back to the order book at any point. P&L is mark-to-market until resolution.

Critical mental model: this is **not leveraged perps**. There's no stop loss in the traditional sense — your max loss on a position is the dollar amount you paid for the shares. There's no margin, no liquidation, no funding. The "stop loss" equivalent is selling back into the order book at a worse price than you bought.

---

## What we trade on Polymarket

**Focus categories (highest signal-to-noise):**

- **Macro events**: Fed rate decisions, CPI prints, jobs reports, GDP releases. Discrete dates, well-defined outcomes.
- **Crypto catalysts**: ETF approvals, major listings, hard forks, regulatory rulings.
- **Geopolitical milestones with clear resolution criteria**: elections (especially binary ones), conflict-related events with sharp dates and verifiable outcomes.
- **Corporate events**: M&A announcements, earnings beats/misses for major companies with explicit thresholds.

**Avoid:**

- **Sports**: efficient markets, professional bettors with information edge we don't have.
- **Weather / random world events**: hard to model, low LLM edge.
- **Celebrity / culture markets**: noisy, vibes-based, no replicable edge.
- **Markets resolving in < 1 hour**: spread + fees eat the edge.
- **Markets resolving in > 6 months**: capital is locked up too long for opportunity cost.
- **Markets with < $50k total volume**: liquidity too thin to enter and exit at reasonable prices.

---

## Account setup

Polymarket uses a proxy wallet pattern similar to Hyperliquid's API wallet model.

1. **Primary wallet** (held in MetaMask or hardware): holds your USDC.e on Polygon. This is what you fund and what holds positions long-term.
2. **Proxy wallet** (auto-generated when you sign up): signs trades on the CLOB.
3. **API credentials** (derived from L1 signing): used by the bot to authenticate to the CLOB API.

For the bot:

- Fund the primary wallet with USDC.e on Polygon (bridge from Arbitrum or Ethereum mainnet, or buy on a Polygon DEX).
- Keep ~$5 in MATIC for gas (you'll need it for on-chain operations like merging positions and redeeming winnings).
- Generate API credentials via the official `py-clob-client` library's L1-to-L2 derivation flow. Store as `POLYMARKET_API_KEY`, `POLYMARKET_API_SECRET`, `POLYMARKET_API_PASSPHRASE`, and `POLYMARKET_PRIVATE_KEY`.
- **NEVER** put the primary wallet's private key in `.env`. Use a separate signer key derived only for the bot.

---

## API surface

Polymarket exposes three APIs:

### Gamma API (market metadata)

- Base URL: `https://gamma-api.polymarket.com`
- No auth required for read operations.
- Endpoints: list markets, filter by category/tag/closing date, fetch market details (resolution source, token IDs, current prices).
- Used by: market scanner. Run every 5–15 min to refresh universe.
- **Known gotcha**: there's a documented patch needed for time-based array filters in some client libraries. See `polymarket_client.py` for the workaround.

### CLOB API (order book + execution)

- Base URL: `https://clob.polymarket.com`
- WebSocket: `wss://clob-ws.polymarket.com` (for live order book + user events).
- Auth: API key + secret + passphrase (derived from L1 signing).
- Endpoints: get order book, place limit/market orders, cancel, fetch user balances and positions.

### Polygon RPC (on-chain operations)

- Used for: USDC.e approvals (one-time), position merges (combining matched YES + NO pairs back to USDC), redemptions after resolution.
- Recommended: a private Polygon RPC endpoint (Alchemy, QuickNode, or Polygon-bor-rpc public node as fallback).
- Store as `POLYGON_RPC_URL` and `POLYGON_RPC_URLS` (comma-separated for fallback).

**SDK**: Use `py-clob-client` (official, MIT-licensed). Don't roll your own signing.

---

## Order mechanics

Three order types we use:

1. **Market buy of YES (or NO)** — take liquidity at current ask. Fills immediately if there's depth.
2. **Limit buy at a target price** — patient entry, sit on the book. Useful when we want to be the liquidity at $0.05–$0.10 for low-probability bets, or to scale into a position.
3. **Limit sell** — used both for exits before resolution and for placing both sides of an arbitrage trade.

**Minimum order size:** 5 shares per order. At low prices that's a tiny notional ($0.25 at $0.05/share). At high prices, $4.75 at $0.95/share.

**Fees:** Polymarket has historically been 0% maker / 2% taker, but check the current schedule before deploying — fee structure has changed. Factor 2% into all edge calculations.

**Gas:** Approvals are one-time (~$0.10 in MATIC). Order placement is gasless via the CLOB. On-chain operations (merging, redeeming) cost a few cents each.

---

## Strategies on Polymarket

### Strategy A — LLM event router (part of the existing event scanner)

This is an *extension* of `src/strategies/event_scanner.py`, not a new scanner. When the LLM analyzes a news catalyst, the prompt now asks it to evaluate venue:

> Given this catalyst, is the cleanest expression: (a) a directional perps trade on Hyperliquid, (b) a binary outcome bet on Polymarket, or (c) both as a hedge?

The LLM returns a venue field in its structured output:

```json
{
  "symbol": "BTC" | "ETH" | "<polymarket-market-slug>",
  "venue": "hyperliquid" | "polymarket" | "hedge",
  "side": "long" | "short" | "yes" | "no",
  "thesis": "...",
  "confidence": 0.0-1.0,
  ...
}
```

Decision heuristics the LLM is prompted with:

- **Binary discrete event with a clean resolution date** (Fed June meeting, ETF decision by Friday) → Polymarket if the market exists.
- **Directional price reaction expected** (post-CPI BTC move, headline-driven momentum) → Hyperliquid perps.
- **Asymmetric setup where you want both upside and downside protection** → hedge (long Polymarket "YES rate cut" + short HL BTC perp, or similar).
- **No suitable Polymarket market exists** → default to Hyperliquid.

Operator approval flow on Telegram is unchanged. The approval message just shows the venue clearly.

### Strategy B — Polymarket structural arbitrage scanner

A new file: `src/strategies/polymarket_arb_scanner.py`. Runs every 60 seconds. No LLM involved — pure math.

What it looks for:

1. **Negative-spread arbitrage**: YES ask + NO ask < $0.98 (giving 2% buffer for fees). Buy both → guaranteed $1.00 payout at resolution → profit = $1.00 minus combined cost minus fees.
2. **Stale-price arbitrage post-news**: market hasn't repriced for 60+ seconds after a high-relevance catalyst that affects it.
3. **Cross-market consistency arbitrage**: when Polymarket has multiple markets on the same underlying with inconsistent implied probabilities. E.g., "BTC > $100k by July" at 60% and "BTC > $95k by July" at 55% is incoherent — the lower threshold must be ≥ the higher.

Acceptance criteria for executing:

- Combined edge ≥ 1.5% after fees.
- Both legs must have sufficient liquidity for our intended size.
- Resolution date within acceptable range (>1h, <6mo).
- No more than 2 concurrent arb positions (capital locked up).

This strategy goes through the risk manager but skips the Telegram approval flow — these are deterministic math trades, not judgment calls.

### Strategy C (deferred to Phase 9+) — Cross-venue arb with Kalshi

Kalshi is US-regulated, US-only. Not available from Sri Lanka. Skip for now. Revisit if the geographic situation changes.

---

## Risk rules specific to Polymarket

> **⚠️ Canonical source: `docs/03-risk-rules.md → Part B`.** The table
> that previously sat here held **pre-pivot** numbers ($30 / 30% / 5
> concurrent, sized off a $500 book). Those were superseded by the
> 2026-05 venture-book revision and are **not** authoritative. Do not
> code against them. Reconciled per the `docs/00-foundation.md`
> single-source decision (charter §). This section now *points*, it does
> not duplicate.

These **supplement** (don't replace) the rules in
`docs/03-risk-rules.md`. The current canonical Polymarket limits are:

| Rule | Canonical default (`docs/03 → Part B`) | Hard cap |
|---|---|---|
| Max USD per position | **$100** | $200 |
| Max total Polymarket exposure | **40%** of active capital | 50% |
| Max concurrent Polymarket positions | **7** | 10 |
| Minimum market 24h volume | **$50,000** | — |
| Min / max time to resolution | **1 hour / 180 days** | — |
| Min / max entry price per share | **$0.05 / $0.95** | — |
| Pre-trade liquidity check | our size ≤ **5%** of last-hour volume | — |
| No averaging into a losing position | enforced in code (same as crypto) | — |

Any number used in code or analysis comes from `docs/03-risk-rules.md`;
if this list and `docs/03` ever differ, **`docs/03` wins** and this
block is the bug.

**Auto-redemption**: After a market resolves, winning shares need to be on-chain redeemed (the protocol doesn't auto-pay). The bot must run a redemption check daily at a fixed UTC time and process any resolved positions.

**No leverage**: Polymarket has no leverage. Skip leverage logic for Polymarket positions entirely.

**No stop loss**: There's no exchange-native stop. We can implement *behavioral* stops:

- If mark-to-market value falls more than 50% from entry **and** time to resolution > 24h, sell back into the book.
- If the catalyst that drove our entry has clearly failed to materialize (LLM re-evaluates daily on open positions), sell back.

Behavioral stops are softer than exchange stops. Size positions accordingly — assume worst case is full loss.

---

## Position data model

Polymarket positions don't fit the same shape as perps positions. Either extend the `positions` table with nullable fields, or add a `polymarket_positions` table (cleaner).

Recommended: `polymarket_positions` table.

| Column | Type | Notes |
|---|---|---|
| `id` | TEXT | UUID |
| `signal_id` | TEXT | FK |
| `market_slug` | TEXT | Polymarket's market identifier |
| `market_question` | TEXT | Human-readable, for display |
| `outcome` | TEXT | `yes` \| `no` |
| `condition_id` | TEXT | On-chain identifier for resolution |
| `token_id` | TEXT | ERC-1155 token ID for the share |
| `entry_time` | TIMESTAMP | |
| `entry_price` | REAL | per-share, $0–$1 |
| `quantity` | INTEGER | number of shares |
| `usdc_in` | REAL | total USDC spent |
| `resolution_time` | TIMESTAMP | expected market close |
| `current_mark_price` | REAL | updated from order book every 5 min |
| `status` | TEXT | `open` \| `closed_sold` \| `closed_resolved` \| `closed_redeemed` |
| `realized_pnl` | REAL | nullable until closed |

A separate `polymarket_market_cache` table for market metadata reduces API calls during scanning.

---

## Geographic considerations

Polymarket geofences certain jurisdictions. **As of the current build date, the US and UK are blocked**. Other regions vary — verify before funding.

For Sri Lanka specifically: status uncertain. Before committing capital, **the operator should verify access by attempting to fund the account from the operator's actual location**. If geofenced, this entire sleeve is a non-starter — fall back to a higher allocation in the Hyperliquid event layer.

If geofenced and you still want to participate: do not use a VPN. Polymarket's terms prohibit it, and there have been precedents of accounts being frozen and positions seized. The legal and operational risk is not worth $200 of expected upside.

---

## Reference implementations

Legitimate open-source Polymarket projects worth studying:

- **`Polymarket/agents`** — official MIT-licensed AI agents framework. Uses LLMs + Chroma vector DB for news ingestion. Best starting reference for the LLM event router.
- **`aulekator/Polymarket-BTC-15-Minute-Trading-Bot`** — well-architected single-strategy bot on NautilusTrader. Good reference for signal fusion and execution patterns. Not directly applicable to our broader use case.
- **`Drakkar-Software/OctoBot-Prediction-Market`** — GPL, by a serious trading-bot company (Drakkar Software, the OctoBot people). Self-custody model. Good reference for the operator UX pattern.
- **`ent0n29/polybot`** — Java/Spring Boot, more enterprise-style. Useful if we need to extend in that direction later.

What to **avoid** in the Polymarket ecosystem (pattern recognition from the dev-protocol scam wave):

- Repos with descriptions that repeat the phrase "polymarket trading bot" dozens of times (SEO spam, often hides malicious dependencies).
- Repos with typosquatted org names (e.g., "Bolymarket", "Polymarcet").
- Repos promising profitability with no public author identity, but offering "premium versions" via Telegram/Discord.
- Repos that pin to a specific "successful trader" wallet — that's a recruitment funnel, not a feature.

Always audit dependencies (especially npm packages) before installing. Typosquatted dependency packages are the most common attack vector.

---

## Implementation order

Polymarket integration happens in **Phase 7.5** (between Phase 7 and Phase 8 in `docs/07-build-phases.md`):

1. Polymarket account setup, fund with $50 USDC.e for testing.
2. `src/execution/polymarket_client.py` — wraps `py-clob-client`, implements the `ExchangeClient` protocol (with venue-specific extensions for non-perps semantics).
3. Extend `src/risk/manager.py` to handle Polymarket position types (no leverage, no stop, capped loss = entry cost).
4. Extend `src/strategies/event_scanner.py` LLM prompt to include venue selection.
5. Add `src/strategies/polymarket_arb_scanner.py` for structural arbitrage.
6. Paper trade for 14 days. Confirm market metadata, order placement (against testnet if available, otherwise tiny live), redemption flow.
7. Tiny live with $30 in two test positions. Verify end-to-end.
8. Scale Polymarket sleeve to its allocation target (30% of active capital) as live results validate.

Never let Polymarket integration delay the Hyperliquid bot's main timeline. The crypto perps engine is the workhorse; Polymarket is the diversifier sleeve.

# Costing & capital — two separate projects

> **Operator doctrine (2026-05-22): Hyperliquid and Polymarket are two
> separate projects.** Different strategies, different capital, different
> cost budgets, tracked and reported separately. Neither book's spend may
> silently cannibalise the other's. This document is the canonical record of
> that separation; settings, the dashboard, and the strategy docs follow it.

---

## 1. The two books

| | **Hyperliquid (HL)** | **Polymarket (PM)** |
|---|---|---|
| **Strategy** | Directional crypto perps (leveraged, stop-protected) | Convex event/prediction bets (no leverage, capped-loss) |
| **Capital** | Live ~$68 tranche (real) | Separate fund — **not yet allocated** (operator funds later) |
| **Status** | 🟢 LIVE on mainnet | ⏸️ dormant until wallet funded + `POLYMARKET_*` creds set |
| **P&L** | Tracked on its own | Tracked on its own (separate equity/journal) |

The capital is **never pooled**: the HL tranche funds HL; the PM fund (when
allocated) funds PM. Risk rails are per-venue (docs/03 Part A = perps, Part B
= Polymarket).

---

## 2. Cost budgets (per project)

| Cost line | HL budget | PM budget | Setting |
|---|---|---|---|
| **Anthropic (AI analysis)** | **$5 / day** | **$5 / day** (provisioned) | `anthropic_daily_budget_usd` / `anthropic_daily_budget_usd_polymarket` |
| **X API (catalyst feed)** | — (not an HL cost) | **$5 / day soft · $10 / day hard** | `x_daily_budget_usd` / `x_daily_hard_cap_usd` |

- **X is a Polymarket-project cost.** X breaks event news (politics / macro /
  sports / crypto-events) — the catalyst layer that feeds the prediction book.
  It runs on the operator's X-API pay-per-use credit, billed per post read
  (`x_cost_per_post_usd`, ~$0.005). The feed estimates daily spend, **warns at
  the $5 soft cap and hard-stops polling at the $10 ceiling**, resetting at UTC
  midnight. (Built + enforced today — `data/feeds/x_catalyst.py`.)
- **Anthropic is split $5 HL + $5 PM** (total envelope $10/day once PM is live).

---

## 3. The one honest nuance — shared AI brain (read this)

The LLM event router is **a single shared brain today**: it analyses each
catalyst and *decides the venue* (HL vs PM) as part of that analysis. So a
single analysis can't be pre-attributed to a book before it runs.

Consequences, stated plainly:
- **Right now PM's AI spend is $0** — PM is dormant (unfunded), so the router
  only produces HL proposals. The $5 PM Anthropic budget is **provisioned in
  config + shown separately**, but there is nothing to enforce yet.
- **True independent per-venue Anthropic enforcement lands at PM activation.**
  When the PM book is funded, the catalyst pipeline splits by book — crypto-coin
  catalysts → HL budget; event catalysts → PM budget — each gated by its own
  $5/day. (Until then, building live enforcement would be untested against real
  PM flow.)
- **The X API budget is already fully separate + enforced** (it's a distinct
  API with its own credit), so the PM-side X cost is real and capped today.

---

## 4. Where this is reflected
- **Config:** `src/thabrew/config/settings.py` (the budget fields above) +
  `.env.example`.
- **Dashboard:** the **Hyperliquid ⟷ Polymarket venue toggle** scopes every
  tab to one book; the Usage tab shows each book's costs. Per-venue Anthropic
  cost attribution + the PM X-spend line fill in as PM activates.
- **Docs:** this file; `docs/POLYMARKET-STRATEGY.md` (§3 X feed, §2C sizing);
  `CLAUDE.md` (status).

---

## 5. Activation checklist (PM, when funded)
1. Fund the Polymarket wallet (USDC on Polygon) + set `POLYMARKET_*` creds.
2. Flip the catalyst pipeline to per-book AI budgets ($5 HL / $5 PM enforced).
3. Confirm the dashboard shows the two books' costs side by side.

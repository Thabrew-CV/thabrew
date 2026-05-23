# Polymarket — Strategy (Full & Final)

> **Author:** Claude Code · **Date:** 2026-05-22 · **Status:** FINAL + VERIFIED.
> Strategy + philosophy **locked**; the build is shipped (dormant, credential-
> gated) and the live-source verification pass is **done** (§8).
> **Objective:** Grow a *small* fund **short-term** on Polymarket to **complement**
> the live Hyperliquid perps book (uncorrelated, event-driven exposure).
> **Audience:** Operator (Dumidu) — plain English, decisions marked.

---

## ✅ Research status (read first)

The **strategy and philosophy are final and locked**, and the **external facts
have now been verified against live sources (2026-05-22)** — see **§8** for the
confirmed figures and what changed (the biggest: real **taker fees** now exist,
the **whale made ~$85M not $48M**, and **Grok's $175/mo free credit makes the X
pilot ~$0 net**). A couple of items remain "confirm at wiring" (the exact
subgraph URL), called out inline. Nothing here is provisional any more.

---

## 0. Governing philosophy (load-bearing — read before the rest)

> The Polymarket book runs on the **same doctrine as the whole system**
> (`docs/00-foundation.md §2a`): a **venture-style, asymmetric, convex** book
> that **leaves the door wide open for $50 to become $5,000 — or more — over
> multiple trades**, while refusing to be reckless about it.

**We keep the reward. We mitigate the risk with intelligence.** Concretely:

1. **Asymmetric upside is retained, never capped.** We swing hard on
   high-conviction, AI-verified, asymmetric setups. The large right-tail
   ($50 → $5,000) stays on the table — *as the realised tail of a proven edge
   sized with conviction*, not as a target we trust into existence, and not
   because we're arrogant.
2. **Polymarket is structurally built for this.** Binary shares bought cheap
   ($0.02–0.12) pay **10–50× on a single correct longshot**, and **downside is
   capped at the stake** (no leverage, no liquidation). That is the *purest*
   form of convexity we have — cleaner than perps. $50 → $5,000 is reachable
   two ways, both legitimate: one extreme longshot resolving YES, **or**
   compounding a string of 2–10× convex wins.
3. **Two risks, handled differently** (the charter's core distinction):
   - **Decision risk** (incomplete analysis, slow synthesis, behavioural
     error) — **this is what the AI intelligence layer genuinely compresses,
     and it is our real edge.** Deeper multi-angle true-probability estimation,
     real-time catalyst detection, and the calibration scoreboard all attack it.
   - **Market risk** (the event's irreducible randomness in an adversarial
     market) — **no analysis removes it.** We *size around* it; a true edge
     still loses a large fraction of bets.
4. **How we mitigate risk WITHOUT touching reward:**
   - *Compress decision error* with AI → higher hit-rate on convex bets.
   - *Guarantee fund survival* via small bounded stakes + total-exposure cap +
     diversification across many uncorrelated bets → **no single loss hurts**,
     yet **every winner still pays its full convex multiple.**
   - *Never cap the upside* — we do **not** trim a cheap winner early to lock a
     small gain; the entire point is to let the convex payoff resolve.
5. **Belief comes from our own record, not survivorship.** Case studies
   *inform the design* (they show the playbook is real); they are **not** the
   proof we'll succeed. The conviction to size up is *earned* by our own
   calibration record — "do our 30%-implied bets actually hit ≥30%?" The
   Playbook scoreboard is the gate.

**Operating summary:** the AI's job is to find markets where **true probability
diverges from the price** (cheap YES when true ≫ implied, cheap NO when true ≪
implied), enter **fast on catalysts before the crowd re-prices**, size by
conviction with a **capped per-bet stake**, diversify, and **let the right tail
run.** That is how we keep the door to outsized, overnight-style gains open while
the intelligence layer and sizing discipline keep us alive to take the next shot.

---

## TL;DR — my recommendations (marked)

> **⚠️ REVISED 2026-05-23 by live evidence.** The original ordering below put
> asymmetric/directional bets first. Hyperliquid then **falsified the
> predictive premise** they share (LLM forecasts from public info: 0/7,
> −$8.32 — see `CLAUDE.md` PIVOT box). So the verdicts are reordered: the
> **structural arb is now first** (it's the only *validated*, non-predictive
> edge), and **asymmetric/directional bets are PAPER-FIRST** — they earn real
> money only after the calibration scoreboard proves the AI's probability
> calls actually hit. Convexity + capped downside are real advantages, but
> they only pay if the probability edge is real; that is exactly what's
> unproven.

| Avenue | Verdict (revised 2026-05-23) | Why |
|---|---|---|
| **Structural arb** (scanner already built) | ✅ **DO FIRST, realistic expectations** | The *only validated, non-predictive* edge (Track A). Wins on math, not forecasting. Caveat: it's *rare/slow* — the floor, not the rocket. Run live-small once funded. |
| Asymmetric / news-driven **directional** in niches | 🧪 **PAPER-PROVE FIRST** (was "DO FIRST") | Convex + capped downside, *but* shares the predictive premise HL just falsified. Run in paper/shadow vs live prices; fund only after the scoreboard validates the hit-rate. |
| **X (Twitter) as a catalyst/sentiment feed** into the router | ✅ **PILOT LEAN** | X is *more* valuable for event markets than for crypto; use credits/Grok, not a paid firehose |
| **Copytrading / smart-money** | ⏸️ **SHELVED (operator, 2026-05-22)** | Secondary avenue, not our edge; ranking engine kept built for later. Was gated on Track B (disproportionate rigor for a small fund) — dependency dropped |
| **Market-making for liquidity rewards** | ⚠️ **PHASE 2** | The most *consistent* income, but a separate bot build + inventory risk + capital |
| **Resolution / oracle-edge sniping** | ⚠️ **WATCH** | Small edges, capital-heavy, tail risk |
| **Replicate the "election whale"** | ❌ **NO** | Needs millions + a singular mega-market edge — not a small-fund template |

**One-line plan:** lead with **small, convex, news-driven directional bets** on
liquid event markets using the engine we already built, **pilot X as a catalyst
feed**, keep the **arb scanner** running opportunistically, and treat
**market-making** as the phase-2 "consistent grind."

---

## 1. How Polymarket actually pays you

Every market is a binary share priced **$0.00–$1.00 that *is* the implied
probability** (YES at $0.32 = 32% chance, pays $1.00 if it happens). USDC-settled
on Polygon, resolved by the **UMA optimistic oracle**. Four structural ways to earn:

1. **Buy mispriced probability** and be right (directional).
2. **Capture the spread** as a market maker.
3. **Harvest guaranteed math** (arbitrage).
4. **Earn platform rewards** for providing liquidity.

Two facts shape *everything*:
- **Total transparency** — every wallet's positions/trades are public on-chain
  (this is what makes copytrading even possible).
- **Resolution rules are king** — the exact wording of how a market resolves (and
  UMA's dispute process) is where hidden edge *and* hidden risk live.

---

## 2. The full avenue map

### A. Directional / fundamental betting  ✅ (core)
Bet a side because the crowd misprices the true probability. **Short-term** =
fast-resolving markets (sports, daily crypto, a specific data print, breaking
news); **long-term** = elections, year-end, macro. Edge = better
information/analysis/speed than the crowd.
- **Capital:** any. **Infra:** a real edge (data, speed, or judgment).
- **Small-fund fit:** ✅ — this is our lane, *if* the edge is real.
- **What we built:** the LLM event router already emits these as proposals.

### B. Asymmetric / convex longshots  ✅✅ (best small-capital play)
Buy cheap shares ($0.03–0.15) where you believe the true odds are higher → small
stake, big multiple if right. High variance, **capped downside = the stake**.
- **Small-fund fit:** ✅✅ — convexity is exactly how small capital compounds.
- **What we built:** explicitly the "asymmetric bets" sub-strategy in our router.
- **Risk:** most expire worthless; you need *enough* shots and a *real* edge, or
  it's just buying lottery tickets.

### C. Structural arbitrage (sum-of-legs < $1)  ⚠️ (rare but real)
In a multi-outcome market, if all mutually-exclusive outcomes sum to **< $1.00
minus fees/gas**, buy them all → locked profit regardless of result.
- **Capital:** medium. **Infra:** a fast scanner + execution.
- **Reality check:** **our own Research Track A validated this is RARE** — the
  first live slice found **0 opportunities**. Bots compete it away in seconds.
- **What we built:** the arb scanner exists and is dormant.
- **Verdict:** keep it running for the occasional free hit; don't build a plan
  around its volume.

### D. Cross-market / cross-venue arb  ⚠️
Same event mispriced across two Polymarket markets (e.g. "Candidate wins" vs
"Party wins" inconsistencies) or **Polymarket vs Kalshi / sportsbooks**.
- Needs multi-venue plumbing; rarer for a small operator. Note opportunity, low priority.

### E. Market making + **liquidity rewards**  ⚠️ (Phase 2 — the consistent grind)
Post tight two-sided quotes near the midpoint, capture the bid/ask spread, **and
earn Polymarket's liquidity-rewards program** (verified: **>$5M paid in April
2026**, daily USDC to makers, quadratic-spread weighting, currently
sports/esports-focused). Makers also pay **$0 taker fee + a 20-25% rebate** (§8).
This is where the *boring, repeatable* money is — operators grind spread + rewards
rather than betting.
- **Capital:** medium–high (you hold inventory on both sides).
- **Infra:** a quoting bot + serious **inventory / adverse-selection risk
  management** (you get run over when news hits and you're the last to cancel).
- **Small-fund fit:** ⚠️ real income but a genuine engineering build; do it once
  the directional engine is proven and capital is larger.

### F. Copytrading / smart-money following  ⏸️ SHELVED (signal, not autopilot)
> **Shelved 2026-05-22 (operator).** A *secondary* avenue, not our edge, and the
> one most prone to fooling us (survivorship bias). The survivorship-aware
> **ranking engine is built + tested** (`strategies/wallet_intelligence.py`) and
> kept on the shelf; the live wiring + the Track B research gate are **dropped
> for now** as disproportionate effort for a small fund focused on convex
> directional bets. Revisit if/when the core proves out. The rest of this
> section is retained as the design of record for that future.
Because every wallet is public, you can follow provably profitable ones
(Polymarket leaderboard, **forkable Dune dashboards**, and trackers like **Wallet
Master Radar** — 7M+ wallets, 80+ metrics, explicitly built to surface
*consistent* performers not hot streaks — and **PolymarketDash**; verified
2026-05-22).
- **The trap:** **survivorship bias** — leaderboards are full of people who got
  *one* election right; "are top wallets *persistently* profitable?" is unproven
  (this is exactly what our Research **Track B** was built to test, skeptically).
- **Also:** you copy *late* (worse price) and can't see their hedges elsewhere.
- **Verdict:** use smart-money *flow* as **one input** to the router, never a
  blind mirror.

### G. Resolution / oracle edge  ⚠️
Two flavors: (1) exploit **ambiguous market rules** the crowd misreads; (2) buy
**near-certain winners still trading <$1** right before close (others are lazy /
value time). Small edges, capital-heavy, and **tail risk** if a "sure thing"
surprises or a dispute flips it.

### H. News-latency edge  ✅ (our wheelhouse + the X angle)
Re-price faster than the crowd on breaking news. Polymarket markets are about
**real-world events**, so the primary information source is **X / news**, *not*
price charts. This is the strongest fit for what we've already built — see §3.

### I. Niche concentration — broad intake, edge-gated, record-proven  ✅
**Operating rule (operator-locked 2026-05-22): broad universe, disciplined bet,
niches earned by our own record.** "Go broad" widens *what we look at*, never
*when we bet*.
- **Look wide.** Don't pre-fence the bot to crypto. Consider politics, sports,
  macro/CPI/Fed, culture — anywhere a catalyst creates a mispricing.
- **Bet narrow.** A market only gets money when the AI forms a genuine
  true-probability view, the **edge gate** clears (target beats entry by a
  margin), confidence clears the floor, and the Part-B liquidity/resolution
  rails hold. **No edge → no bet**, however interesting the market — breadth must
  never decay into "buying lottery tickets" (§B).
- **Let the record pick the niches.** Per the charter's *capital-follows-proven-
  edge* doctrine we do **not** pre-declare niches. We **tag every bet with a
  category** and let the calibration scoreboard show *where our confidence is
  actually honest* (e.g. "sharp on macro, mediocre on sports"). Capital tilts
  toward the categories that prove out and eases off the ones that don't — a
  self-correcting loop that *discovers* our edge instead of assuming it.
- **Illiquid-niche caveat unchanged:** the `min volume $50k` rail keeps us out of
  markets we can't exit, however juicy the mispricing.

### J. Private-company prediction markets  ✅ (NEW — watchlist, 2026-05-19)
Polymarket + **Nasdaq Private Market** just launched markets on **private-company
milestones** — valuations, IPO timing, secondary activity for OpenAI, Anthropic,
SpaceX, Stripe, Anduril, Kraken, Databricks (e.g. *"OpenAI > $1T by EOY 2026"*).
Resolution uses Nasdaq Private Market data; you can't create markets, only
suggest. **Fit:** strong — these are **scheduled, analyzable, convex** events
(cheap longshots on a milestone), exactly the §0 shape, and a *fresh* arena where
the crowd is still finding the price. **Caveat:** brand-new → check liquidity
against the `$50k` rail before betting; resolution wording (what counts as "IPO"/
"valuation") is where the edge *and* the trap live (§G). Treat as a router input
under the same Part-B rails; no special handling needed.

---

## 2A. Wallet intelligence — copytrading done right (signal, not autopilot)

> **⏸️ SHELVED 2026-05-22 (operator).** Kept as the design of record. The
> ranking engine below is built + tested but **not wired live**; the Track B
> dependency is dropped (see §F). Don't spend on this until the convex core
> proves out.

Polymarket is **fully on-chain and public**, so we can scan every wallet and
mine the *smart money* — but only if we dodge the survivorship trap.

**Where the data lives (all public, free-ish; sources confirmed live 2026-05-22,
exact subgraph URL to confirm at wiring):**
- **Polymarket Data API** (`data-api.polymarket.com`) — per-wallet positions,
  activity, holders.
- **Polymarket subgraph** (The Graph / Goldsky) — GraphQL for *aggregate*
  per-wallet metrics (total volume, trade count, realised PnL) across all users.
- **Dune Analytics** — community dashboards crunch wallet stats; API-queryable.
- **Public leaderboard** on polymarket.com — a ready-made high-volume universe.
- **Raw Polygon chain** (CTF + CLOB contracts) via RPC — most robust, most work.

**Metrics that actually matter (volume ≠ skill):**
- **Trade count** → sample size. 400 trades up 30% is signal; 5 trades up 10× is
  noise.
- **ROI / return on capital** — not absolute PnL (that just finds big bankrolls).
- **Recency / persistence** — still winning *lately*, not one 2024-election score.
- **PnL concentration** — is profit from *many* bets or *one* whale bet? (The
  single best luck-filter.)
- **Category fit** — weight toward arenas where *we* also have an edge.

**The trap → our existing framework.** Ranking by leaderboard PnL surfaces lucky
whales and market-makers, not edge — in a fat-tailed population *someone always
wins by variance alone* (the §2a fallacy, and exactly what **Research Track B**
was pre-registered to test). So the method is:
1. Pull candidate universe (subgraph: ≥ N trades, ≥ $V volume).
2. Score **survivorship-aware** (sample size + ROI + recency + low concentration).
3. **Out-of-sample test (Track B):** would following their *recent* picks have
   been +EV?
4. Shortlist only the wallets that *survive* that test.

**How we use it — signal, never autopilot.** Smart-money *flow* becomes one input
to the AI router; the AI still runs its own true-probability check before we bet.
This sidesteps the three copytrading killers: you copy **late** (worse price after
they moved it), you can't see their **off-platform hedges**, and many "top
traders" are **market-makers** whose trades are inventory, not views.

**Build sketch (when greenlit):** subgraph pull → survivorship-aware ranking →
Track-B out-of-sample filter → shortlist feeds the router as a confirmation
signal. Reuses our existing Polymarket data layer + Track B harness.

---

## 2B. Trading horizon — how long is a bet? (plain-English)

**What a bet is:** a **ticket that pays $1 if a thing happens, $0 if it doesn't.**
The price *is* the chance ($0.20 = 20%). Every market has a **resolution date** —
the day the thing is decided and your ticket becomes $1 or $0.

**Two ways to end a trade:**
1. **Wait for resolution** → ticket → $1 (win) or $0 (lose).
2. **Sell early** at today's price → e.g. buy at $0.10, catalyst hits, price → $0.40,
   **sell for 4× without waiting.** A *long-term market* does **not** force a
   *long-term trade* — we can flip on a move.

| Horizon | Resolves in | Pros / cons | Our use |
|---|---|---|---|
| **Short-term** | hours → weeks | 👍 money recycles fast → compounds quickly | ✅ **main lane** for growing a small fund |
| **Long-term** | months | 👎 capital sleeps; 👍 cheapest big-multiple longshots | ⚠️ only for cheap longshots we plan to **flip** on a catalyst |

**Rule of thumb:** lean short-term (fast recycling = the $50→$5,000 compounding
ladder); touch long-term only as cheap, flippable lottery tickets — never lock the
small pot away for months.

### Super-short-term (minutes–hours): the honest steer
- **Minute-scale "price noise" markets** ("BTC up in 5 min?") are **coin flips** at
  ~$0.50: ❌ no analytical edge (HFT/latency turf), ❌ no convexity, ❌ fee-bleed.
  **We do NOT play these** — they're the opposite of our philosophy.
- **The short window we CAN win = scheduled, analyzable CATALYSTS** (CPI/Fed,
  token listing/unlock, ruling, sports result). We *know it's coming*, the AI forms
  a true-probability view, and we react to the result **faster than the crowd
  re-prices** — and these can still be **cheap + convex** (e.g. a $0.08 "surprise
  cut" → ~12× in an hour). ✅ **This is our super-short-term play.**
- **Recommended one-liner:** *convex catalyst bets — a cheap longshot on an
  imminent, scheduled, analyzable event, held through the catalyst (minutes→hours),
  exit on the re-price or resolution.*
- **Rail note:** Part-B currently floors resolution at **1 hour**. Going sub-hour
  for catalyst windows is a **deliberate rail change to discuss first** — and only
  ever for catalyst markets, never noise.

---

## 2C. Sizing & capital utilisation — confidence tiers, with a twist

**Yes — Polymarket reuses the same confidence-graded tiers as Hyperliquid**
(8 / 20 / 25 / 30% by confidence band). It's already wired: the executor sizes a
bet as `confidence → tier % × active capital`, converts to shares at the entry
price, then the Part-B caps bind on top.

**The critical difference — no stops.**
- On **Hyperliquid**, the tier % is "equity *at risk*" and is **stop-protected** —
  the stop caps the loss; you rarely lose the full tier %.
- On **Polymarket there are no stops.** The tier % is **real money staked that can
  be lost in full** if the event resolves against you. The *same number is more
  dangerous here* — a 30% tier bet = 30% of the fund gone on one wrong binary.

**So the risk-mitigation that stops provide on HL is provided here by four things
— and none of them cap the upside:**
1. **Total-exposure cap = the real ruin-control.** ≤ **40% of active capital**
   across *all* Polymarket positions at once. On a no-stop venue this is what stops
   a bad run of resolutions from wiping the fund. Keep it firm.
2. **Per-position cap.** $100 max per bet (hard cap $200).
3. **Convexity-aware sizing (the key upgrade).** Confidence says *how sure*; the
   **entry price says the payoff shape.** Size **up on cheap convex entries**
   ($0.05–0.20 — a full-stake loss is small in absolute terms, the upside is
   10–50×) and **down/skip expensive non-convex bets** (paying $0.70 to make ~12%
   with full-loss risk is bad asymmetry, even at high confidence). Both confidence
   *and* price drive size.
4. **Diversification.** Many small convex bets beat one big high-confidence bet —
   each is a full-loss binary, so spread the shots.

**v2 — fractional Kelly.** The most principled Polymarket sizing is **¼-Kelly on
`(our probability vs market price)`**: it automatically bets bigger when the
*edge* is larger **and** the entry is *cheaper* (convex), with the fraction taming
variance. Confidence tiers are a sound v1; Kelly is the natural upgrade **once the
calibration scoreboard proves our probabilities are honest** (never before).

**Net (ties to §0):** same tiers, but here the tier is *real capital at full
risk*, so **total-exposure cap + convexity-aware sizing + diversification** do the
job stops do on Hyperliquid — **ruin stays bounded, reward stays uncapped** (we
let convex winners run to resolution).

---

## 3. The X (Twitter) angle — does it help?  ✅ but use it LEAN

**Short answer: X is a genuinely strong edge for Polymarket — *more* than for
Hyperliquid** — because prediction markets price real-world events that *break on
X first* (politics, sports, crypto announcements, officials' statements).

**How X complements each book:**
- **Hyperliquid (crypto perps):** X adds crypto sentiment/influencer signal on
  top of our existing RSS news feeds — incremental.
- **Polymarket (events):** X is often the *primary* catalyst source — a politician's
  post, an exchange announcement, a breaking headline — and the Polymarket crowd
  can be slower to re-price than crypto traders. **This is where X earns its keep.**

**The honest cost reality** (verified 2026-05-22):
- X API direct is **worse than before for us**: new developers can no longer get
  Basic ($200/mo) or Pro ($5k/mo) — those are **legacy-only** — and the **free
  tier is gone**. The new default is **pay-per-use** (~$0.005/read, 2M-read/mo
  cap). Workable but a metered bill to babysit.
- **Grok (xAI) is the unlock:** it gives **~$175/mo in free API credits**
  (data-sharing program) with **native real-time X access** (X Search tool
  ~$5/1k calls) and a cheap fast model (**Grok 4.1 Fast ~$0.20/$0.50 per M
  tokens**). For a lean, curated-watchlist pull that is **~$0 net** — no
  firehose to manage, no raw X-API metering.

**My recommended X usage (lean pilot — on Grok):**
1. **Curate a small high-signal watchlist** (officials, breaking-news desks, key
   crypto/politics accounts) + a few keyword streams — *not* the firehose.
2. **Feed catalysts into the LLM router we already run** — X becomes a faster
   trigger for the news-latency + directional avenues (A, B, H).
3. **Use Grok's free $175/mo credit** to run it at ~$0 net; measure whether
   X-sourced leads convert to better proposals than RSS before paying anything.
4. **Don't** build a sentiment-aggregation product — catalyst *detection* > crowd
   *sentiment* for our size.

**Verdict:** ✅ **GREENLIT · verified · BUILT end-to-end (2026-05-22).** Pilot X
as a catalyst feed into the existing router, capital-light, measure the lift on
the leads→proposal funnel. **Shipped:** the catalyst source
(`data/feeds/x_catalyst.py`) **and** the live Grok backend
(`data/feeds/grok_x_fetcher.py`, xAI Responses API + `x_search`), plugged into
the scanner like the RSS feeds. **To switch on (operator):** `X_FEED_ENABLED=true`
+ `GROK_API_KEY` (console.x.ai) + `X_WATCHLIST`/`X_KEYWORDS` — runs ~$0 net on
the $175/mo free credit. Only consider a paid X tier if it demonstrably beats
RSS **and** the fund grows.

---

## 4. Who's "made it big" — case studies (figures verified 2026-05-22)

- **The 2024 US-election whale ("Théo," a French trader):** Chainalysis now puts
  the profit at **~$85M** (the widely-cited $48M was an early estimate), across
  **~11 linked accounts**. His edge was a **contrarian analytical thesis** —
  public polls had a "shy-Trump-voter" bias — which he corrected by
  **commissioning his own YouGov "neighbor polls"** (asking who your *neighbours*
  will vote for) in PA/MI/WI, deployed with **huge capital on the most liquid
  market in Polymarket history.** → **Lesson: irreplicable for us.** Needs
  millions + a singular edge. Inspiration, not template.
- **The pattern, not the person:** splashy winners cluster around **election /
  political directional bets** in peak-volume cycles. Off-cycle the size shrinks.
- **Arb & market-making operators:** real and *steadier*, but never headline
  material — they grind spread + rewards. This is the repeatable money, and it's
  an **engineering business**, not a bet.
- **Copytrading "winners":** mostly anecdotal; verified *persistent* copy-profit
  is scarce once you strip survivorship bias.

**The meta-lesson for a small fund:** chase the **quiet, repeatable** edges
(convex directional + arb + eventually MM), not the **loud, one-off** whale story.

---

## 5. Why Polymarket complements Hyperliquid

- **Uncorrelated exposure:** HL = crypto price direction; Polymarket = politics,
  sports, culture, crypto *events*. Different risk drivers → smoother combined
  equity curve.
- **Capped, known downside:** a Polymarket bet can only lose its stake (no
  liquidation, no leverage) — a calmer risk profile alongside leveraged perps.
- **Shared engine:** the same LLM news router + X catalyst feed serves *both*
  books — one research pipeline, two venues.
- **Different time horizons:** event markets give defined resolution dates, useful
  for short-term capital recycling.

---

## 6. Recommended rollout (short-term, small-capital)

**Day one (when the wallet is funded + `POLYMARKET_*` creds set):**
- Turn on the **asymmetric + news-driven directional** path through the existing
  router, governed by **Part-B risk rails** ($100/position cap, ≥$50k 24h volume,
  1h–180d resolution, $0.05–$0.95 entry band, behavioral stops).
- Keep the **arb scanner** running opportunistically.
- Start **small**: a handful of convex bets, prove the loop end-to-end with real
  fills + redemptions before scaling.

**Week one–two:**
- **Pilot X** as a catalyst feed (lean, credits/Grok); measure conversion lift.
- Watch the **calibration scoreboard** for Polymarket bets just like the HL book —
  do our confidence estimates hold up on events?
- Map a **niche** where we're sharpest (crypto-event markets are the natural
  overlap with HL knowledge).

**Phase 2 (only after the above shows edge + capital grows):**
- Build the **market-making / liquidity-rewards** bot for consistent income.
- Consider **cross-venue arb** (Polymarket vs Kalshi/sportsbooks).

---

## 7. Risks & guardrails
- **Liquidity / exit risk** on small markets → the `min volume $50k` rail.
- **Resolution risk** (ambiguous rules, UMA disputes) → favor clear,
  well-defined markets; size per the $100 cap.
- **No stops exist** on Polymarket → downside is the full stake; that's why
  sizing + the asymmetric (cheap-entry) approach matters.
- **Survivorship bias** in copytrading → signal-only.
- **Trading fees now exist** (Fee V2, Mar 2026 — crypto ~1.8% down to sports
  ~0.75%, geopolitics free) → our **edge gate (≥0.08) already clears them**, and
  we **bias toward maker (resting-limit) fills** ($0 fee + rebate). Don't chase
  thin-edge bets in the expensive (crypto) categories. (§8)
- **Cost discipline** → X stays lean (Grok free credit) until it proves lift.

---

## 8. VERIFIED with live research (2026-05-22) ✅

The `[VERIFY]` items are now confirmed against live sources. Headline
corrections + their strategy impact:

1. **Théo / election whale — bigger than reported.** Chainalysis now puts the
   profit at **~$85M** (not $48M — that was the early estimate), across **~11
   accounts**. Method confirmed: **commissioned YouGov "neighbor polls"**
   (asking who your *neighbours* will vote for) to correct the shy-Trump-voter
   bias in swing states. → Lesson unchanged: needs millions + a singular edge;
   irreplicable for us. Inspiration, not template.
2. **Liquidity rewards are real and large.** Polymarket ran **>$5M** of
   liquidity incentives in **April 2026**, paid **daily in USDC** to maker
   addresses, weighted by a **quadratic spread function** (tighter, two-sided
   quotes near the adjusted midpoint earn most), currently **focused on
   sports/esports**. → Confirms §E market-making is a genuine Phase-2 income
   line, *once* we have a quoting bot + inventory risk management + more capital.
3. **Fees now EXIST (Fee Structure V2, 30 Mar 2026) — materially affects us.**
   Polymarket added **taker fees by category**: crypto **~1.8%**, economics
   ~1.5%, culture/weather ~1.25%, finance/politics/tech ~1.0%, **sports
   ~0.75%**; **geopolitics is fee-free**. **Makers pay $0** and earn a **20-25%
   rebate** of the counterparty's fee. Gas on Polygon is **<$0.01, often fully
   subsidised**. → **Three real consequences:** (a) our **edge gate (≥0.08)
   comfortably clears even crypto's 1.8%**, so the rule already protects us; (b)
   **prefer maker (resting limit) fills** — being the maker means $0 fee + a
   rebate, a free edge boost we should bias toward; (c) **"go broad" is now also
   cheaper** — sports/geopolitics cost far less than crypto, reinforcing the
   broad-but-edge-gated rule (§2I).
4. **X API pricing changed — the lean pilot just got essentially free via
   Grok.** New X devs no longer get Basic ($200)/Pro ($5k) — those are
   **legacy-only**; the new default is **pay-per-use** (~$0.005/read, 2M
   reads/mo cap) and the **free tier is gone**. BUT **Grok (xAI) gives ~$175/mo
   in free API credits** (data-sharing program), with **native real-time X
   access** (X Search tool ~$5/1k calls) and a cheap fast model (**Grok 4.1
   Fast ~$0.20/$0.50 per M tokens**). → **Decision: build the X pilot on Grok**
   — $175/mo free credit covers a lean curated-watchlist pull at ~$0 net.
   Updated in §3.
5. **Wallet-tracking tooling exists and is survivorship-aware-friendly.**
   *Wallet Master Radar* (7M+ wallets, 80+ metrics, explicitly markets itself
   on finding "consistent performers, not a hot streak"), *PolymarketDash*, and
   **forkable Dune dashboards** (whale trackers, leaderboards) — a personalised
   wallet feed via Dune alerts costs ~$0 vs $100+/mo commercial. → Feeds the
   §2A engine; still **signal-only, through Track B**.
6. **"Private markets" — yes, brand new (19 May 2026).** Polymarket + **Nasdaq
   Private Market** launched **private-*company* prediction markets**: bet on
   **valuation/IPO/secondary milestones** for OpenAI, Anthropic, SpaceX,
   Stripe, Anduril, Kraken, Databricks (e.g. "OpenAI > $1T by EOY 2026"). Not
   user-created private markets, but a **new event-driven, convex-friendly
   asset class** that fits §0 perfectly (cheap longshots on scheduled
   milestones). You can't create markets yourself, only suggest them. → **New
   avenue, watchlist it** (see §2 note).

---

## 9. Open questions for the operator

> **Operator decisions — 2026-05-22:**
> 1. **Niche → BROAD INTAKE, EDGE-GATED, RECORD-PROVEN (refined 2026-05-22).**
>    *Not* "infinitely broad." Widen the *universe* beyond crypto (politics /
>    sports / macro / culture), but **every bet still clears the edge gate +
>    confidence floor + liquidity/resolution rails — no edge, no bet.** Niches
>    are not pre-declared: we **tag each bet by category** and let the
>    calibration scoreboard promote the arenas our own record proves we're sharp
>    in (capital-follows-proven-edge). Full operating rule in **§2I**.
> 2. **X pilot → GREENLIT (lean).** Build the lean, credit/Grok-based X
>    catalyst feed into the existing router (§3). Capital-light; measure
>    leads→proposal lift before any paid tier.

Still open:
3. **Approval vs auto** — should Polymarket bets auto-execute (like HL at 0.60) or
   surface for your approval at first while we build trust?
4. Confirm the **fund size** when ready (you said not yet) — it sets how many
   concurrent convex bets are realistic under the $100/position cap.

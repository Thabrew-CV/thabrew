# Research Track A — Polymarket Structural Arbitrage: Math & Falsification Study

> Charter: `docs/00-foundation.md` (§3a tournament, §4 capital reality).
> Specs grounded in: `docs/02-strategies.md → Strategy 3`,
> `docs/08-polymarket-integration.md → Strategy B`,
> `docs/03-risk-rules.md → Part B`.
> Status: **plan frozen — zero capital, no keys.** Implementation
> status (does NOT alter any frozen §3/§5/§6 parameter — recorded for
> traceability, not an amendment): the read-only data-collection
> harness is **built and live-validated** end-to-end vs Polymarket
> (`scripts/record_polymarket_arb.py` + `data/polymarket_gamma.py` +
> `data/polymarket_clob.py`; first slice `opportunities=0`, consistent
> with §0). **Next:** run the sustained §6 window as a VPS systemd
> service, then build the §6 verdict (replay/analysis) harness. Nothing
> here trades real money.

---

## 0. Purpose & honest prior

Decide — by measurement, not narrative — whether Polymarket structural
arbitrage is a **real, friction-net-positive, capacity-bearing** edge
worth a tournament arm. Per the §2 doctrine this is a hypothesis to
falsify, not a thesis to defend.

**Stated prior (so we cannot fool ourselves later):** clean
negative-spread arbitrage on *liquid* markets is heavily bot-competed
and therefore expected to be **rare and small**; the apparent edge
concentrates in *thin* markets, which then fail our own liquidity
floors (`$50k` 24h volume, size ≤ 5% of last-hour volume). The most
likely outcome of this study is **"edge exists but capacity ≈ ~0 under
our risk rules."** The study's job is to *measure that*, precisely, and
either kill the candidate cleanly (Strategy-1 style) or prove it wrong.

## 1. Falsifiable hypothesis

> Over a fixed forward observation window, Polymarket exhibits
> structural mispricings whose **simulated execution, net of all
> frictions in §3 and the resolution-risk haircut in §3.6**, yields
> aggregate EV > 0 with a confidence interval excluding 0, at a
> **frequency and per-event capacity** sufficient to clear the §6
> pre-registered gate.

If it fails any clause, the structural-arb candidate is **KILLED or
returned to redesign** and the negative result is documented (anti-tweet
discipline — we publish failures).

## 2. The three edge classes — exact construction

### 2.1 Negative-spread (complementary-pair) arbitrage

For a binary market with YES and NO order books:

```
cost_pair      = yes_ask + no_ask          # USDC to own 1 YES + 1 NO
gross_edge     = 1.00 - cost_pair          # each pair pays exactly $1 at resolution
```

Risk-free **iff** both legs fill and the market resolves
unambiguously. Net edge in §3. Capital is **locked until resolution**;
the true return is `gross_edge / cost_pair` over the resolution horizon
— must be **annualised** to compare against opportunity cost (§3.5).

### 2.2 Cross-market logical-inconsistency arbitrage

For nested threshold markets on the same underlying, coherence requires
the implied probability be **monotone** in the threshold:

```
T1 < T2  ⇒  P(X > T1) ≥ P(X > T2)
```

A violation `P(X>T2)_mkt > P(X>T1)_mkt` is incoherent. Lock a bounded
payoff by taking **YES on the cheap-but-should-be-dearer** leg and
**NO on the dear-but-should-be-cheaper** leg, sized so the combined
position pays a non-negative amount in *every* resolution state of the
underlying. The locked lower bound = the coherence gap minus frictions.
Requires a maintained map of logically-related markets (LLM-tagged at
discovery, cached) — a correctness dependency, itself a failure surface.

### 2.3 Stale-price post-news (NOT a true arbitrage)

A high-relevance catalyst lands; a related market has not repriced
within ~60s. This is a **latency race against other bots**, not a
locked payoff. Treat as a *separate, lower-confidence* statistical
edge; do **not** let it borrow the "risk-free" framing of 2.1/2.2.
Adversarial decay (§3.7) hits this hardest. Studied here only to scope
it; primary focus is 2.1 and 2.2.

## 3. Friction model (where most "arbitrage" actually dies)

Every clause below is subtracted *before* an opportunity counts.

| # | Friction | Model | Notes |
|---|---|---|---|
| 3.1 | Taker fee | `f` per leg on notional | `docs/08` cites historically 0% maker / **2% taker**; **fee schedule has changed before — must verify live before any deployment.** Two legs ⇒ ~`2f` drag. |
| 3.2 | Spread/depth | edge is computed at *ask*, but fill needs depth at that ask | Quote-edge ≠ realised edge; model fill against L2 book depth, not top-of-book size. |
| 3.3 | Min order | 5 shares/leg (`$0.25`–`$4.75`) | At sub-floor capital this forces awkward sizing and rounding loss. |
| 3.4 | Gas | order placement gasless; **merge + redeem cost a few ¢ each on-chain** | Fixed ¢ cost is a *large %* of a small pair edge. |
| 3.5 | Capital-lock / opportunity cost | annualise: `r_ann = (gross_edge/cost_pair) × (365 / days_to_resolution)` | A +1.5% edge locked 120 days ≈ ~4.6%/yr — compare to doing nothing; a +1.5% edge locked 3 days is excellent. **Horizon is decisive.** |
| 3.6 | Resolution risk | haircut `h` on the "+$1 guaranteed" assumption | UMA-oracle disputes / ambiguous resolution are real. The pair is *not* truly risk-free; model `h` as a probability-weighted loss and **subtract it**. Pre-register `h` (start 1–3%, refine from data). |
| 3.7 | Adversarial decay | realised opportunity rate << observed-quote rate | These are hunted; assume a fill-probability `< 1` on the favourable quote and measure it empirically (§6). |

**Net edge (negative-spread):**
```
net_edge = 1 - (yes_ask + no_ask) - fees(3.1) - gas_amortised(3.4)
           - resolution_haircut(3.6)
must clear ≥ 1.5% (per docs/02 Strategy 3) AND annualise (3.5) above
the opportunity-cost floor AND survive the fill-probability discount (3.7).
```

## 4. Capacity at the current $100 tranche (ties to foundation §4)

Polymarket sleeve = 40% of capital = **$40** working (`03-risk-rules.md`
Part B). On a 1.5% gross pair edge, dollar profit on a single
risk-rule-compliant position ≈ **single-digit cents**, then `3.1`+`3.4`
turn it **negative**. Conclusion, consistent with `00-foundation.md §4`:
the edge — *if real* — is **sub-detectable in dollars at $100**.
Therefore **validation runs in the §3a paper tournament at unconstrained
virtual size**; live deployment is gated to post-proof *and*
above-friction-floor capital. $100 never tests this edge directly.

## 5. Deterministic detection design (the tournament arm)

No LLM. Per `docs/02 → Strategy 3` acceptance, the scanner emits an
opportunity only when **all** hold:
- `net_edge ≥ 1.5%` after the full §3 model (not just `<0.98`).
- Both legs have L2 depth for intended size (≤ 5% of last-hour volume).
- Resolution window within `[1h, 180d]` (canonical: `03-risk-rules.md`;
  see §9 stale-doc flag).
- Annualised edge (3.5) above a pre-registered opportunity-cost floor.
- Cross-market (2.2): a validated related-market map exists.

Confidence is **derived deterministically from net edge size**
(`03-risk-rules.md → Confidence-graded sizing`, e.g. ~5pp → 0.85 tier)
— it feeds the same risk manager; no approval step (Hard floor 4
applies only to Strategy 2).

## 6. Pre-registered falsification (LOCK BEFORE DATA)

Collect, over a **fixed forward window W** (pre-register length, e.g.
30 days; do not extend post-hoc to chase a result), every detected
opportunity with a **simulated** execution priced against the recorded
L2 book minus the full §3 friction model.

Pre-committed thresholds (set **now**, before any data is seen):

| Metric | PASS requires |
|---|---|
| Sample size | ≥ `N_min` independent opportunities (pre-register, e.g. 30) across ≥ `M` distinct markets. Below ⇒ **inconclusive, not pass**. |
| Aggregate net EV | > 0 with bootstrap 95% CI **excluding 0**, after §3.6 haircut. |
| Per-event capacity | median risk-rule-compliant deployable size × net_edge ≥ a pre-registered $ floor (proves it's not just cents). |
| Fill realism | empirically-measured favourable-quote fill probability ≥ pre-registered floor (§3.7). |
| Robustness | result holds with fee `f` stressed +1pp and haircut `h` stressed +2pp. |

- **PASS** → design the live scanner; it enters the §3a tournament.
- **INCONCLUSIVE** (sample short) → extend W *once*, pre-registered cap.
- **FAIL** → candidate **KILLED / redesign**, negative result written
  to this doc and `00-foundation.md` (Strategy-1 precedent).

No metric, threshold, or window may change after data collection begins
except via a dated amendment in §10 written *before* unblinding.

## 7. Threats to validity (enumerated up front)

- Quote ≠ fill (latency, adversarial bots) — §3.7, measured not assumed.
- Resolution disputes break the "+$1" — §3.6, haircut not ignored.
- Thin-market capacity trap — the §0 prior; capacity metric in §6 is the
  specific guard.
- Related-market mapping errors (2.2) — a correctness failure surface;
  require validated map + manual spot-check of first 5.
- Fee-schedule drift — §3.1; re-verify before deployment, not once.
- Selection: only count opportunities detectable *in real time* from the
  live feed — no hindsight scanning of resolved markets.

## 8. Data requirements & next step (honest scope)

- **Gamma API** (`gamma-api.polymarket.com`, **no auth**) — market
  universe, resolution dates, token IDs. Pullable now, zero cost.
- **CLOB order books** (`clob.polymarket.com` / WS) — L2 depth
  snapshots for the friction-real simulation. Read side is feasible
  without trading credentials.
- **No private keys, no capital, no Polygon write ops** for the study.

This document is the **frozen plan**. The next engineering task is a
read-only **data-collection + replay harness** that records Gamma +
CLOB snapshots over window W and runs the §6 simulation. Per the
anti-overfitting principle the *plan is fixed before the harness runs*.

## 9. Stale-doc flag (for operator decision — not auto-fixed)

`docs/08-polymarket-integration.md` still lists **pre-pivot** caps
(`$30` / `30%` / `5` concurrent) and a `<6mo` window; the **canonical**
values are `docs/03-risk-rules.md → Part B` (`$100` / `40%` / `7` /
`180d`). This study uses the canonical `03` numbers. Recommend a
dedicated reconciliation of `docs/08` — flagged, not silently edited
(scope discipline).

## 10. Amendment log

- *(none — plan frozen 2026-05 at creation. Any change requires a dated
  entry here written before data unblinding.)*

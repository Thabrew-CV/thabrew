# Research Track B — Smart-Money-Copy: Pre-Registered Whale-Persistence Study

> Charter: `docs/00-foundation.md` (§2 doctrine, §2a philosophy, §3a
> tournament). This document is a **pre-registration**: the methodology,
> cohorts, metrics, and pass/fail rules are **frozen before any data is
> pulled**. That ordering is the entire point — it is the structural
> antidote to the failure mode in §0.
> Status: **plan frozen 2026-05. Zero capital, no keys.** Implementation
> status (does NOT alter any frozen Sec.2/4/5 parameter — recorded for
> traceability, not a §9 amendment): the read-only **trade ingester is
> built** (`scripts/ingest_polymarket_trades.py` +
> `data/polymarket_data_api.py`, no-key public Data API). It performs
> **acquisition only — zero analysis** by design, so the frozen
> methodology cannot be contaminated before it runs. **Next (still
> unbuilt on purpose):** the locked-plan analysis harness, which must
> not deviate from this plan except via a dated §9 amendment written
> *before* unblinding.

---

## 0. The exact fallacy this study exists to defeat

The motivating tweet's method: *"find every wallet with 100+ trades and
win-rate > 70%, rank by profit, copy the top 50."* This is
**selection on the dependent variable**. In a large population with
fat-tailed payoffs, a set of spectacular-looking wallets is **produced
by variance alone** — "top 20 made more than the bottom 13,000" is the
*signature of luck in a heavy-tailed game*, not proof of skill. Copying
them is also subject to latency, the whale's own price impact, and
reflexive edge-decay — none of which the tweet models.

Pre-registration + strict out-of-sample + an explicit luck/null model +
a copyability test is the disciplined way to ask whether there is
*anything real* underneath. We commit to **publishing the negative
result** if there isn't (Strategy-1 precedent).

## 1. Research question

> Do Polymarket wallets profitable in a formation period **P1** continue
> to outperform — **net of friction, base-rate-adjusted, and beyond a
> luck null** — in a strictly disjoint evaluation period **P2**; and if
> so, is that outperformance **copyable** by us in real time under our
> risk rules?

Two gates, both required: **persistence** *and* **copyability**. The
tweet implicitly assumes both; we test both.

## 2. Hypotheses (frozen)

- **H0 (null):** the P1-winner cohort's P2 net-of-friction per-trade EV
  is statistically indistinguishable from (a) the population base rate
  and (b) a luck simulation with matched trade counts. No persistence.
- **H1:** the P1-winner cohort shows positive, statistically
  significant P2 net-of-friction outperformance exceeding the luck
  null's 99th percentile.
- **H1-copy (only evaluated if H1 holds):** a *copyable subset* of that
  edge — after on-chain visibility latency, the whale's own price
  impact, and our risk-rule filters — retains positive EV with adequate
  sample.

## 3. Data (public, on-chain, zero-cost)

Polymarket trades settle on Polygon and are public. Required fields per
fill: wallet, market/condition id, outcome side, price, size,
timestamp, eventual resolution outcome, resolution timestamp. Sources:
Polygon subgraph / public indexers (e.g. Goldsky/Dune-class) or direct
chain reads — **no private key, no capital, no trading**. The data pull
is an engineering task; **this plan is locked before it runs.**

## 4. Frozen methodology

### 4.1 Time split
- Pick a fixed historical span; split into **P1 (formation)** and
  **P2 (evaluation)**, strictly disjoint, **no look-ahead** (a trade is
  P1 only if both entry *and* resolution occur before the P1/P2 cut, so
  P1 metrics never peek at P2-resolved outcomes).
- Pre-register the exact dates before extraction.

### 4.2 Wallet inclusion (fixed in advance)
- ≥ **100** resolved trades in P1 — deliberately matches the tweet's
  own filter so we test *its* claim directly.
- Active in P2 (≥ `k` trades; pre-register `k`).
- **No conditioning on P2 survival or P2 profit** (survivorship control:
  wallets that blew up or went silent stay in the sample).

### 4.3 Cohort definitions (fixed; small, pre-declared set)
1. **C-ROI:** P1 net-of-fee ROI in top quantile (pre-register quantile).
2. **C-winrate70:** P1 win-rate > 70% (the tweet's exact screen) — named
   sub-hypothesis, tested explicitly.
3. **C-control:** random wallets meeting only the ≥100-trade + P2-active
   criteria (the base-rate comparison).
No other cohorts. No post-hoc cohort mining (§7 multiple-testing).

### 4.4 Performance metric (P2)
- Primary: **net-of-friction per-trade EV** with bootstrap CI. Frictions
  per Track A §3 (taker fee, gas, resolution-risk haircut).
- **Not raw profit** — raw profit conflates position size and luck and
  is exactly the tweet's misleading "top 20 > bottom 13,000" framing.
- Secondary: risk-adjusted (EV / dispersion), and hit-rate vs implied
  price (calibration).

### 4.5 Luck / null model (the core control)
- Monte Carlo: repeatedly re-run the *entire cohort-selection pipeline*
  on **permuted/resampled resolution outcomes**, producing the
  distribution of "apparent P2 persistence" under pure chance.
- **H1 is supported only if observed P2 outperformance exceeds the 99th
  percentile of this null** (not merely p<0.05 vs a naive baseline).

### 4.6 Copyability test (only if H1 holds — the tweet's blind spot)
- **Latency:** re-time every copied entry to the earliest moment the
  whale's trade is observable on-chain to us; re-price at the book then.
- **Impact:** model the whale as part of the price; our copy fills
  *after* their impact, at worse prices.
- **Risk-rule filter:** keep only trades in markets passing our floors
  (`$50k` 24h vol, resolution window, depth ≤ 5% last-hour volume —
  `03-risk-rules.md` Part B).
- **Reflexivity note:** flag (cannot fully measure offline) that broadly
  copied edges decay; treat surviving EV as an upper bound.
- A persistent-but-**not**-copyable edge ⇒ **FAIL for our purposes.**

## 5. Pre-registered decision rule (LOCK)

- **PASS** ⇒ proceed to design a copy strategy for the §3a tournament,
  **iff all hold:** C-ROI (and/or C-winrate70) P2 net-of-friction EV CI
  excludes 0 **and** exceeds the §4.5 null 99th pct **and** the §4.6
  copyable subset retains positive EV at sample ≥ pre-registered `N_c`.
- **INCONCLUSIVE** (sample short / unstable) ⇒ documented as such; *not*
  a pass. Pre-registered single extension allowed, then stop.
- **FAIL** ⇒ smart-money-copy candidate **KILLED / redesign**; negative
  result written here and into `00-foundation.md` (we publish failures).

The "win-rate > 70%" screen (C-winrate70) is expected, on priors, to be
a **negative-EV** signature on binary markets (systematically buying
near-certain favourites: many small wins, rare large losses). Testing it
explicitly lets us *demonstrate* that to ourselves rather than assert it.

## 6. Threats to validity (enumerated, pre-data)

- **Wash/Sybil wallets** inflating win-rate/volume → pre-register a
  wash-trade filter (self-trading, circular flow heuristics).
- **Insiders** — real private information, *not* a copyable repeatable
  edge; latency test partially controls, flag explicitly.
- **Market makers** — high win-rate via spread capture; copying their
  *directional* fills is adverse selection. Flag; the copyability test
  is the guard.
- **Survivorship** — controlled by §4.2 (no P2-survival conditioning).
- **Look-ahead** — controlled by §4.1 (resolution-before-cut rule).
- **Multiple testing** — only 3 pre-declared cohorts; Holm–Bonferroni
  across them; no exploratory cohort search.
- **Reflexive decay** — §4.6; surviving EV treated as upper bound.

## 7. Anti-p-hacking commitments

Frozen before data: dates, inclusion thresholds, the 3 cohorts, the
metric, the null model, the 99th-pct bar, the copyability filters, and
the §5 decision rule. Any change is a **dated §9 amendment written
before unblinding**, with rationale. No silent tuning. No outcome-driven
window extension beyond the single pre-registered allowance.

## 8. Deliverables & next step

This plan is **frozen**. Next engineering task: a read-only on-chain
**ingestion + analysis harness** implementing §4 exactly, emitting the
§5 verdict. No capital, no keys. Result (pass *or* fail) is documented
and fed back to `00-foundation.md §6/§8`.

## 9. Amendment log

- *(none — frozen 2026-05 at creation. Entries here must predate data
  unblinding and state rationale.)*

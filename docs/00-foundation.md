# 00 — Foundation & Trading Charter

> The constitution above the constitution. `CLAUDE.md` says *how* to build;
> `docs/03-risk-rules.md` says *what the rails are*; this file says *why we
> trade at all, what counts as edge, and what must be true before a single
> real dollar moves*. Read this before any strategy discussion.
>
> Authored 2026-05 from a foundational operator/Claude working session.
> Status: **ACCEPTED 2026-05** by the operator. The §4 reconciliation
> ($100 = exam, not engine) and the §2a upgraded philosophy are
> operator-confirmed. This file is canonical; `CLAUDE.md`,
> `docs/02-strategies.md`, `docs/03-risk-rules.md`,
> `docs/07-build-phases.md`, and `docs/STATE.md` cross-reference it
> rather than duplicating it (operator decision: single source +
> pointers).

---

## 1. Operator profile (stated, on record)

Dumidu is business/financial/analytical, **not** a coder or trader by
craft, and explicitly relies on Claude as the analytical anchor and
truth-teller. Decisions captured this session:

| Dimension | Decision |
|---|---|
| Objective | **Max absolute return.** Aggressive growth, high variance accepted. |
| Risk of ruin | Total loss of the deployed stake is **painful but survivable** — does not affect financial stability. |
| Operating model | **Fully autonomous** within hard rails. Minimal babysitting. |
| Edge conviction | **All three candidates** pursued — but as a *pipeline*, not a basket (see §2). |
| Global drawdown halt | **Kept at 60%** — operator's explicit call, overriding Claude's 40% recommendation (see §3). |
| Trading capital | **$100, one-shot, fully disposable.** "All the money I can completely forget." |
| Operating budget | Separate: **~$40 Anthropic API credits**, **~$40 X (Twitter) API credits** already held. |

**Capital reconciliation.** `CLAUDE.md` Mission states a **$500–1000**
range — that is retained as the *aspirational* target and the design
basis for `docs/03-risk-rules.md`'s venture sizing. **$100 is the
actual current tranche** and is one-shot/disposable. The two do not
conflict: $500–1000 is the book the system is *built for*; $100 is what
is *funded today*, and per §4 its job is the final live exam, not the
compounding engine. No mission rewrite was made (operator decision).

## 2. The Doctrine (non-negotiable)

**Capital follows proven edge. Nothing trades real money autonomously
until it has survived falsification.**

- The three strategy candidates — LLM event-router, Polymarket
  structural arbitrage, on-chain smart-money copy — enter as **equal
  hypotheses**, not as an allocation basket.
- Each must survive the **same brutal falsification** that already
  killed Strategy 1 (the trend bot — no edge over BTC buy-and-hold;
  see `docs/02-strategies.md`). Strategy 1's documented death is the
  proof this project tells itself the truth. That culture is the moat.
- "Fully autonomous" is **earned per-strategy, not granted globally**.
  Until a candidate clears the bar (§3) it runs research/paper only,
  regardless of how compelling its narrative is.
- Capital is allocated **proportional to demonstrated, out-of-sample
  edge**, and recycled away from decay. Pipeline with a kill valve —
  never a static basket.

This doctrine is the explicit antithesis of narrative-driven trading
(the "coffee-shop tweet" pattern: select-on-the-dependent-variable
wallet copying, no falsification, survivorship as proof). Any future
proposal that asks to skip the bar "because the story is good" is
rejected by this section.

## 2a. Operator philosophy — the upgraded doctrine

The operator's stated philosophy, sharpened in session and accepted in
this form:

- **"High risk = high reward" is false as stated.** Risk is the *price
  paid for a shot at* reward. The only thing that converts risk into
  positive *expected* return is **edge**. High risk reliably buys high
  *variance*; it buys high *reward* only when a proven edge sits under
  it. Finding and verifying that edge is the system's job.
- **Two different risks live inside the word "risk".**
  - *Decision risk* — error from incomplete analysis, slow synthesis,
    behavioural mistakes, inconsistency. **AI/this infrastructure
    genuinely compresses this. This is the real edge thesis.**
  - *Market risk* — irreducible randomness of an adversarial system
    full of other intelligent agents (many also AI-driven). **No
    amount of analysis removes this.** We size around it; we never
    abolish it. A true edge still loses a large fraction of trades.
- **Asymmetric upside is retained, not capped.** The venture book in
  `docs/03-risk-rules.md` exists precisely to swing hard when a
  high-conviction, AI-verified, asymmetric setup appears. The large
  right-tail outcome stays on the table — **as the realised tail of a
  proven edge sized with conviction**, never as a target trusted into
  existence.
- **Survivorship reasoning is banned as a belief mechanism.** "Someone
  somewhere turned $100 into $5000, therefore we can" is the exact
  fallacy §2 forbids — in a fat-tailed population *someone always
  wins by variance alone* while the silent majority is wiped out.
  Belief comes from **our own falsification record**, not from
  another party's realised tail.

This section is load-bearing. Future strategy or sizing proposals are
checked against it, not just against the numeric rails.

## 2b. Autonomy vs the approval hard-floor (honest reconciliation)

The operator chose **fully autonomous** operation. This collides with a
**hard floor** in `docs/03-risk-rules.md` (and `CLAUDE.md`): *operator
Telegram approval gates every LLM-router (Strategy 2) signal* — a floor
that "never relaxes; a code change + Telegram confirmation at boot is
required". That floor is **not silently relaxed here.** Truthful
resolution:

- **The paper tournament (§3, §7) is fully autonomous** — no real
  money, so no approval gate applies. The operator's autonomy
  preference is fully satisfied during the entire validation era.
- **Strategy 3 (structural arbitrage) is deterministic and its spec
  already carries "no operator approval"** — it can run autonomously
  *live* once it clears the bar.
- **Live Strategy 2 (LLM-router) retains the approval hard-floor**
  until the operator deliberately changes it via the documented
  friction process (`docs/03-risk-rules.md → Tightening vs loosening`).
  Until then, "autonomous" for Strategy 2 means autonomous *proposal
  generation*, operator-gated *execution*.

No hard floor was modified by this charter.

## 3. Falsification bar (the master safety valve)

A candidate may only progress one stage at a time. Failure at any
stage kills the candidate (or sends it back for redesign) — no
narrative appeals.

1. **Backtest** — clean multi-year data, realistic friction model
   (fees, funding, gas, slippage). Infra already exists (Phase 2).
2. **Paper-trade live** — judged on a **minimum decision/trade count**,
   not a calendar window. An event-driven book cannot be validated on
   a fixed time window.
3. **Statistical gate** — positive walk-forward; out-of-sample
   expectancy must clear modelled costs by a defined margin; minimum
   sample size met. Fail → die.
4. **Tiny-live tranche** — only now does real money move. Pre-written
   kill criteria. This is the *plumbing + slippage reality check*
   (see §4), not a profit phase.
5. **Autonomous scale** — only a strategy that cleared 1–4.

Stages 1–3 are **size-independent and cost $0**. This is where ~90% of
the work and all of the protection lives.

### 3a. The paper tournament + bandit allocation (operator-designed)

The operator's instinct — *"split capital across the candidates and
feed whatever is working"* — is the correct **capital-allocation**
model (a multi-armed-bandit / reinforcement scheme). It was retimed,
not rejected: applied to *real* money before proof it would spray
sub-floor capital at unproven edges (see §4) and destroy value via
friction. Resolution:

- **All 3 candidates run a parallel paper-trading tournament now.**
  Each gets a *virtual* bankroll; they trade real signals on real
  market data at **$0 risk**.
- A **bandit allocation rule** reallocates the virtual bankroll toward
  whichever candidate is winning on **risk-adjusted, out-of-sample**
  performance — the operator's "feed what works", fully realised, in
  paper, at full statistical power (paper size is not friction-bound).
- "Winning the tournament" = clearing the §3 statistical gate. The
  winner earns the **one-shot $100 live exam** (§4 stage 4).
- The bandit rule then governs **real** allocation only **post-proof
  and once capital is above the friction floor** — a future capital
  decision, never a now-decision.

Net: the operator gets the competition + reinforcement model in full;
it just runs in paper currency until an edge is proven. This is the
concrete mechanism behind the §2 doctrine.

## 4. Capital & opex model — the binding reality

`docs/03-risk-rules.md` re-tuned the book in 2026-05 to venture-style
sizing that assumes 5–25% equity swings are *dollar-meaningful*. At
**$100** that apparatus produces sub-minimum or fee-dominated orders:

- **Perps:** lowest tier 5% = $5 risk → trips `BELOW_MIN_NOTIONAL`
  (Hyperliquid order floor) or fees/funding dominate P&L.
- **Polymarket:** total exposure capped at 40% of capital = **$40**,
  ≤7 positions ≈ ~$6 each → arb edge of a few % = cents/trade,
  swamped by gas + CLOB fees.

**Therefore: $100 is below the floor at which the risk framework can
generate statistically valid evidence of edge.** Reconciliation that
preserves the operator's ambition without self-deception:

- **Falsification is size-independent and free** (§3 stages 1–3).
  Whether a mispricing exists / wallets persist / Claude's calls are
  calibrated does not depend on stake size.
- **The $100 is the final exam, not the classroom.** Its only job is
  one-shot stage-4: does an already-paper-proven edge survive contact
  with real fills, gas, and slippage. It is **not** a compounding
  engine — that expectation is the tweet fantasy and is rejected here.
- **Real compounding requires more capital.** That is a *future*
  operator decision, never a blocker to the research program now.

**Opex discipline.** Claude's default $5/day inference budget = ~$150/mo
> the entire trading stake. Therefore the LLM-router runs under a
**hard daily inference cap in cents, on the cheap model**, treating the
~$40 Anthropic credit as a finite multi-month research resource. The
~$40 X API credit is likewise spent deliberately as a metered research
input, not a live always-on feed.

## 5. Risk posture decisions

- **Global drawdown halt stays 60%** (`risk.drawdown_halt`). Operator's
  explicit, conscious decision. **Claude's dissent is on record:** a
  60% halt on an *unsupervised* autonomous book means no human observes
  the descent and requires +150% to recover vs +67% at 40%; for a
  max-return mandate this is mathematically self-defeating. Operator
  accepts this trade-off. The 70% hard cap and 25% daily-loss halt
  remain firm beneath it. No code/rule change made — 60% is already
  the documented default.
- **All other rails** per `docs/03-risk-rules.md` stand unchanged. This
  charter does not relax any hard floor or hard cap.

## 6. The three candidates & sequencing reality

| Candidate | Research now ($0)? | Live-test gated on | Opex |
|---|---|---|---|
| LLM event-router | Yes (paper, signal-calibration) | Current build (Phase 7.6e) + capped inference | Anthropic credit, hard-capped |
| Structural arbitrage | Yes (offline math + data study) | **Phase 7.5 (Polymarket — unbuilt)** | $0 (deterministic) |
| Smart-money copy | Yes (on-chain data study) | **Phase 7.5** + diversification capital | $0 to research |

Honest implication: only the LLM-router can approach live-test on the
current build, and only under a tight inference cap. Structural-arb and
whale-copy are **research-now, deploy-later** (both blocked on the
unbuilt Polymarket integration). The research itself is unblocked today.

## 7. Research plan (active)

- **Track A — Structural-arb math study** → **DELIVERED + HARNESS
  BUILT + LIVE-VALIDATED:** plan `docs/research/track-a-structural-arbitrage.md`;
  harness `scripts/record_polymarket_arb.py` + read-only
  `data/polymarket_gamma.py` / `data/polymarket_clob.py`. Run live
  end-to-end against Polymarket (2000 markets paged; eligibility + the
  full §3 friction model applied; first slice `opportunities=0`,
  confirming the §0 skeptical prior). 15 fixture tests. **Next: the
  sustained §6 observation window as a VPS systemd service** (an
  interrupted window = contaminated dataset; reliability is a §6
  research-integrity requirement).
- **Track B — Whale-persistence pre-registration** → **DELIVERED +
  INGESTER BUILT:** frozen plan
  `docs/research/track-b-whale-persistence-prereg.md`; ingester
  `scripts/ingest_polymarket_trades.py` + read-only
  `data/polymarket_data_api.py` (no-key public Data API — no operator
  to-do). **Acquisition only — no analysis implemented** (pre-
  registration discipline). 3 fixture tests. The structural antidote to
  the tweet's select-on-the-winner fallacy; negatives will be published.
- **Track C — LLM-router** held pending: (a) inference hard-cap wired,
  (b) operator sign-off of Phase 7.6e dashboard. Then paper-only
  signal-calibration study.

## 8. Open items / next step

1. ~~Operator ack of the §4 reconciliation~~ — **DONE** (ACCEPTED).
2. ~~Build Track A + Track B harnesses~~ — **DONE.** Track A
   live-validated; Track B ingester built (acquisition only).
3. **ACTIVE (operator-run):** deploy the two read-only, secret-free
   collectors to a Hetzner CX22 VPS (`docs/06`) so the sustained Track A
   §6 window collects uninterrupted. SSH key `~/.ssh/thabrew_vps`
   generated; operator provisioning the server. This is the safe-first
   deployment (zero keys, zero capital, read-only) and doubles as the
   eventual live-bot host foundation.
4. Build the Track A/B **analysis harnesses** (pure compute, no
   network/keys) that turn collected data into the pre-registered
   pass/fail verdicts — needed before any collected data means anything.
5. Stand up the §3a paper tournament harness once ≥1 candidate has a
   research-validated signal to trade in paper.
6. Phase 7.6e dashboard sign-off remains an **independent** prerequisite
   for anything LLM-router live (tracked in `docs/07-build-phases.md`).
7. Wire the LLM inference hard-cap (cents/day, cheap model) before the
   LLM-router tournament arm consumes the ~$40 Anthropic credit.

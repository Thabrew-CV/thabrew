# 09 — Control Center (Operator Learning Instrument)

> **Status:** SHIPPED & LIVE (2026-05). This file remains the *charter*
> (why it exists, who it's for); the implementation has since evolved past
> the original tab names below.
>
> **Current shipped structure (`/cc`, 2026-05):** five plain-English tabs —
> **Overview** (money hero + glance KPIs + interactive equity chart),
> **Trades** (open positions + closed journal), **Guardrails** (risk
> rails), **Usage** (AI activity + leads→trade cost funnel + spend
> breakdown + rejection reasons), **Playbook** (strategy + sizing ladder +
> "is the AI's confidence honest?" calibration scoreboard). A
> **Hyperliquid ⟷ Polymarket venue toggle** re-skins every tab. Desktop
> wears v2's look (`v2.html` untouched); mobile is a bottom-tab app.
> Templates: `control_center_desktop.html` / `control_center.html`; data
> in `dashboard/cc_queries.py`; route `/cc/{tab}` in `dashboard/app.py`.
>
> This document is **above** the dashboard's technical docs in intent: it
> defines *why* the control center exists and *who* it is for, which
> dictates every layout and copy decision. When a build choice conflicts
> with a "conventional dashboard" instinct, **this charter wins.**

---

## 0. Purpose (the charter)

The control center is **not a trader's terminal. It is the operator's
learning instrument.**

The operator (Dumidu) is a sharp businessperson but **not a trader**. The
control center's job is to make him **understand what is happening, why it
is happening, and what to learn from it** — a little more every day. As his
understanding compounds, his instructions to the system get sharper.
"Everybody wins."

**The test every element must pass:** does it answer —
1. *What is this?* (plain language)
2. *Why does it matter to my money?*
3. *What should I take away?*

If an element can't answer all three, it does not belong on the screen.

This explicitly overrides "conventional dashboard" standards. We are not
copying Bloomberg, TradingView, or any exchange UI. We are building for
**one specific learner.**

---

## 1. Design principles

1. **Plain language first; jargon never stands naked.** Every trading term
   carries a plain-English shadow. "Long" → "betting it goes UP." "Stop"
   → "auto-exit that caps your loss." "Drawdown" → "how far down from your
   best."
2. **Every metric answers "so what?"** A number alone teaches nothing.
   Pair it with meaning: `−$0.55` → "down 55 cents — less than a stop
   would cost."
3. **Progressive depth.** Simple headline by default; the mechanics expand
   only when the operator chooses. Never overwhelming, never dumbed-down.
4. **Narrate the AI's decisions — especially the "no"s.** A skip/rejection
   must read as the system *working*, never as a failure. (Lesson from the
   live Telegram "failed" scare — calm, plain narration.)
5. **Mobile-first.** This is the operator's pocket lens and primary
   surface. Desktop is the bigger window onto the same structure.

---

## 2. Decisions locked in brainstorm (2026-05-21)

| Decision | Choice |
|---|---|
| **Navigation** | **5 clear tabs** — Playbook · Book · Brain · Safety Net · Learn. Same structure on phone and desktop. Replaces the single immersive scroll. |
| **Primary learning vehicle** | **Per-trade story** — each trade is told as a short narrative (why we entered → what we're risking → what happened → what it taught). The story IS the teacher; we are *not* leading with glossaries, tooltips, or a daily digest (can revisit later). |
| **Look & feel** | **Keep the immersive aesthetic** (space / glass / animation) and layer the new clarity on top of it. It should still feel special — just never at the cost of understanding. |

---

## 3. The per-trade story (the spine of learning)

Because the operator chose *per-trade story* as the learning vehicle, this
is the most important pattern in the whole product. Every trade — open or
closed — is rendered as a 4-beat narrative in plain language:

**Beat 1 — WHY (entry):**
> "The AI spotted **[catalyst]**. It bet **SOL would go UP** because
> *[thesis, plain]*. It was **72% confident**, so it risked **$X**."

**Beat 2 — THE BET (while open):**
> "**If it wins** (SOL reaches $89.55) → you make **+$Y**.
> **Most you can lose** (if it falls to $85.73) → **−$Z**, and the bot
> exits automatically. **Right now:** up/down $W, closer to the [win/loss]
> line."

**Beat 3 — WHAT HAPPENED (closed):**
> "SOL hit its target — **the thesis was right.** You made **+$Y**." or
> "SOL hit the stop — **the thesis didn't play out.** You lost **−$Z**,
> capped exactly as planned. The safety net did its job."

**Beat 4 — THE TAKEAWAY (one line):**
> "Lesson: momentum continuation played out within the day." /
> "Lesson: near all-time-highs, reversals are common — the stop saved you."

The same story object surfaces in **The Book** (Beats 1–3 live) and feeds
**The Brain** (Beat 1's reasoning, the AI's bull/bear/verifier thinking).

---

## 4. Information architecture — the 5 tabs

For each: **what the operator sees · what it teaches · data status**
(✅ have / ⚠️ build / 🔜 fills in once trades close).

### 📖 Tab 1 — THE PLAYBOOK ("what we're doing & why")
- **See:** our philosophy in 3 plain sentences · which strategies are ON
  now (Event Router + Market Sweep on; Polymarket parked) · the bet-sizing
  ladder (60% confidence → small … 90%+ → big) shown simply · today's AI
  cost vs. the daily budget · honest **activity** projections (≈ trades/day,
  ≈ cost/day) — explicitly **not** profit promises.
- **Teaches:** the edge we're betting on, and what it costs to run.
- **Data:** ✅ settings (strategies/floors/budget), llm_calls (cost) ·
  ⚠️ projections are computed estimates.

### 💼 Tab 2 — THE BOOK ("my trades, as stories")
- **See:** each open position as Beats 1–3 above — betting UP/DOWN, win
  amount, max loss, distance to each, age, and the AI's original reason.
  Then closed trades as Beats 3–4 (outcome + lesson). A running
  plain-English equity line ("started $71 → now $67.35").
- **Teaches:** risk vs reward in real dollars; how to read a position;
  pattern recognition over time.
- **Data:** ✅ positions, stops, TPs, equity · ⚠️ compute $-at-TP /
  $-max-loss; join position → originating signal for the "why".

### 🧠 Tab 3 — THE BRAIN ("how the AI thinks")
- **See:** a live decision feed — "considered AVAX → **skipped: too many
  up-bets** (normal)" / "took SOL → 72%" · expand any trade to see the
  **bull vs bear vs verifier** reasoning · success rate & **calibration**
  (do 80%-confident bets win ~80%?) · cost per decision.
- **Teaches:** how it decides, that "skipped" ≠ broken, what confidence
  means, whether the AI is honest with itself.
- **Data:** ✅ signals (outcome/reason), system_events (friendly decision
  text), llm_calls, CalibrationAuditor · 🔜 success/calibration populate
  once trades close (design the empty state to teach what's coming).

### 🛡️ Tab 4 — THE SAFETY NET ("the rules that protect me")
- **See:** every guardrail as a gauge — "drawdown: −5.7% now, halt at
  −60%" · "positions: 3 of 5" · "per-trade margin cap," "leverage cap,"
  "liquidity floor," "stop-at-entry," "isolated margin" — each with a
  one-line "this protects you from ___." Plus halt status/history.
- **Teaches:** the safety system end-to-end → trust + understanding of why
  trades get refused.
- **Data:** ✅ risk config + live account state + bot_state.

### 🎓 Tab 5 — LEARN ("get better by the day")
- **See (v1, story-led per the operator's choice):** a chronological
  **story journal** — every trade's 4-beat narrative archived as a
  readable history the operator can scroll like a diary, newest first,
  with the one-line lessons pulled to the top. ("Your trading journal,
  written for you.")
- **Teaches:** compounding understanding through repetition of real,
  personal examples.
- **Data:** ⚠️ built from the same per-trade story objects; net-new view.
- *Deferred (revisit later):* tap-to-explain glossary, daily digest —
  not in v1 since the operator chose story-first.

---

## 5. Visual direction

Keep the established identity: space backdrop, glass panes, the hero,
tasteful motion. **Layer clarity on top:**
- Content surfaces inside the glass get calmer, higher-contrast, and more
  legible (bigger type, more whitespace, fewer competing glows on text).
- Motion stays on chrome/background, off the numbers the operator is
  trying to read.
- The 5 tabs use the existing accent system; each tab gets a clear icon +
  label (mobile bottom-tab bar already exists and maps cleanly).

---

## 6. Honest gaps to close (build list)

1. **Position → thesis link** — confirm `signal_id` is captured on live
   positions and surface the signal's thesis/catalyst on the trade card.
2. **$-at-TP / $-max-loss** computed per position.
3. **Per-trade story object** — a single backend shape that assembles the
   4 beats from signal + position/trade + outcome, reused by Book, Brain,
   and Learn.
4. **Success rate / calibration views** — wire the CalibrationAuditor
   output to The Brain; teach-first empty states until trades close.
5. **Honest activity projections** — trades/day + cost/day estimates.
6. **Plain-language copy layer** — the shadow text for every term/metric.

---

## 7. Build sequence (after sign-off)

1. Backend: the **per-trade story object** + $-at-TP/$-max-loss + the
   position→thesis join (the data spine everything else reuses).
2. Restructure navigation into the **5 tabs** (desktop + mobile), keeping
   the immersive shell.
3. Tab content in priority order: **Book** (stories) → **Safety Net**
   (we already have the data) → **Brain** → **Playbook** → **Learn**.
4. Plain-language copy pass across all five.
5. Browser-verify each on mobile + desktop against the 3-question test.

> Nothing here changes a risk rail, a strategy, or any money path — this
> is purely how the operator *sees and understands* the system.

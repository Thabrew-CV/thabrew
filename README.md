# Thabrew

A personal multi-strategy automated trading system spanning crypto perps (Hyperliquid, Bybit) and prediction markets (Polymarket). Combines a fully-automated momentum bot, a venue-flexible LLM event router with Telegram approval, and a deterministic Polymarket arbitrage scanner.

**Status:** Phase 0 (bootstrap). See `docs/07-build-phases.md`.

---

## What Thabrew is

Three strategies, two engines, three venues:

1. **Trend-following bot (50% of active capital, fully automated)** — Hyperliquid + Bybit perps. Scans liquid pairs for momentum breakouts with funding-rate alignment.
2. **LLM event router (40% of active capital, semi-automated)** — Claude analyzes news, social, and on-chain data, decides best venue per catalyst (Hyperliquid perps or Polymarket binary outcomes or hedge), surfaces structured proposals to the operator on Telegram. Operator approves; Thabrew executes.
3. **Polymarket structural arbitrage scanner (10% of active capital, fully automated)** — Pure-math hunt for negative-spread mispricings, stale-price arb, cross-market inconsistencies. No LLM, no approval.

All three share the same risk manager (venue-aware), execution layer (multi-venue), and monitoring stack.

---

## Quick start (dev)

```bash
# Prereqs: Python 3.11+, uv (or pip), Git

git clone <repo-url>
cd thabrew

# Set up env
uv venv && source .venv/bin/activate
uv pip install -e ".[dev]"

# Configure
cp .env.example .env
# Fill in: HYPERLIQUID, BYBIT, POLYMARKET, POLYGON_RPC, ANTHROPIC, TELEGRAM,
# and news feed keys. See .env.example for the full list.

# Initialize DB
alembic upgrade head

# Run paper-trade mode (no real orders on any venue)
python -m thabrew.main --mode paper

# Run live (only after paper reconciliation passes — see build phases)
python -m thabrew.main --mode live
```

---

## Documentation

All design docs are in `/docs/`. Start with `CLAUDE.md` for context, then `docs/07-build-phases.md` for the roadmap. Polymarket-specific reading: `docs/08-polymarket-integration.md`.

---

## Repo layout

See `CLAUDE.md` → "Repo structure".

---

## License

Private. Not for redistribution.

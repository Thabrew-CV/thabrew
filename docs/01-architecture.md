# 01 — Architecture

System architecture, components, and data flow for the trading bot.

---

## High-level diagram

```
┌──────────────────────────────────────────────────────────────────────────┐
│                          DATA LAYER                                       │
│  ┌────────────────┐    ┌────────────────┐    ┌────────────────┐         │
│  │ Hyperliquid WS │    │  Bybit WS      │    │  News/Social   │         │
│  │ OHLCV + funding│    │ OHLCV + funding│    │  feeds (HTTP)  │         │
│  └────────┬───────┘    └────────┬───────┘    └────────┬───────┘         │
└───────────┼─────────────────────┼─────────────────────┼──────────────────┘
            │                     │                     │
            ▼                     ▼                     ▼
┌──────────────────────────────────────────────────────────────────────────┐
│                         SIGNAL LAYER                                      │
│  ┌────────────────────────┐         ┌──────────────────────────────┐    │
│  │ Trend Scanner          │         │ Event Analyzer (Claude API)  │    │
│  │ - EMA/RSI/ATR          │         │ - News/social/on-chain ingest│    │
│  │ - Funding alignment    │         │ - Structured JSON signals    │    │
│  │ - Volume filter        │         │ - Confidence scoring         │    │
│  └────────────┬───────────┘         └──────────────┬───────────────┘    │
└───────────────┼─────────────────────────────────────┼─────────────────────┘
                │                                     │
                ▼                                     ▼
┌──────────────────────────────────────────────────────────────────────────┐
│                       DECISION LAYER                                      │
│  ┌────────────────────────┐         ┌──────────────────────────────┐    │
│  │ Auto-decide (trend)    │         │ Telegram Approval Flow       │    │
│  │ → straight to risk mgr │         │ Operator taps Approve/Reject │    │
│  └────────────┬───────────┘         └──────────────┬───────────────┘    │
└───────────────┼─────────────────────────────────────┼─────────────────────┘
                │                                     │
                ▼                                     ▼
┌──────────────────────────────────────────────────────────────────────────┐
│                         RISK LAYER                                        │
│  ┌────────────────────────────────────────────────────────────────────┐ │
│  │ Pre-trade checks:                                                   │ │
│  │ - Position count limit          - Daily loss limit                  │ │
│  │ - Per-trade risk % limit        - Drawdown kill-switch              │ │
│  │ - Leverage cap                  - Correlation/exposure check        │ │
│  │ - No-averaging-down enforcement                                     │ │
│  │                                                                     │ │
│  │ Returns: APPROVED with sized order, or REJECTED with reason         │ │
│  └─────────────────────────┬──────────────────────────────────────────┘ │
└────────────────────────────┼─────────────────────────────────────────────┘
                             │
                             ▼
┌──────────────────────────────────────────────────────────────────────────┐
│                       EXECUTION LAYER                                     │
│  ┌────────────────────────────────────────────────────────────────────┐ │
│  │ - Place order with stop attached (bracket/OCO)                      │ │
│  │ - Track fill, slippage, fees                                        │ │
│  │ - Position state machine (PENDING → OPEN → CLOSED/STOPPED)          │ │
│  │ - Reconciliation loop (exchange truth vs local state, every 60s)    │ │
│  └─────────────────────────┬──────────────────────────────────────────┘ │
└────────────────────────────┼─────────────────────────────────────────────┘
                             │
                             ▼
┌──────────────────────────────────────────────────────────────────────────┐
│              STORAGE + MONITORING                                         │
│  SQLite (signals, trades, positions, equity)  →  Telegram + logs/        │
└──────────────────────────────────────────────────────────────────────────┘
```

---

## Component breakdown

### Data layer (`src/data/`)

- Maintains websocket connections to Hyperliquid (primary) and Bybit (backup).
- Streams OHLCV, funding rates, order book top-of-book.
- Caches recent candles in memory (last 500 per symbol per timeframe).
- Persists historical OHLCV to SQLite for backtests.
- Exposes async `get_ohlcv(symbol, timeframe, n)` and `get_funding(symbol)` interfaces.
- News/social feeds: pulled on a 5-minute timer, not streamed. Sources defined in `docs/05-api-integrations.md`.

### Signal layer (`src/strategies/`)

Two independent scanners:

- **`trend_scanner.py`** — runs every 15 minutes. For each symbol in the universe, computes indicators, evaluates entry/exit rules from `docs/02-strategies.md`, emits `TrendSignal` Pydantic objects.
- **`event_scanner.py`** — runs every 5 minutes. Pulls recent news/social/on-chain items, batches them, calls Claude API with a structured prompt, parses the JSON response into `EventSignal` objects.

Both write signals to the `signals` table regardless of whether they're acted on, for later analysis.

### Decision layer (`src/strategies/dispatcher.py`)

Routes signals based on source:

- Trend signals → straight to the risk manager.
- Event signals → push to Telegram with an approval prompt. On operator approval, push to the risk manager. On rejection or timeout, log and discard.

### Risk layer (`src/risk/`)

See `docs/03-risk-rules.md`. Pure function: takes a proposed order, returns approved-with-sizing or rejected-with-reason. No side effects except logging.

### Execution layer (`src/execution/`)

- Exchange clients: one per venue (`hyperliquid_client.py`, `bybit_client.py`). Both implement the same `ExchangeClient` protocol so strategies are venue-agnostic.
- Order manager: takes risk-approved orders, places them with stops attached, tracks lifecycle. The HL client rejects margin-starved partial fills below `HYPERLIQUID_MIN_ORDER_NOTIONAL_USD` (closes the dust, raises `entry_rejected`) so a near-empty wallet never leaves a pointless dust position.
- Reconciliation loop (`src/thabrew/execution/reconciliation.py`): every cycle it fetches exchange positions and compares to local DB. **Self-healing (2026-05-22):** beyond logging + Telegram, when `auto_close_stale=True` (live runtime) it CLOSES stale local rows after the row is seen stale for `close_after_misses` (=2) consecutive passes — a debounce so a single transient exchange read can never delete a real position. Two stale cases: **phantoms** (exchange flat on a symbol the DB still holds) and **duplicate fragments** (exchange holds one net position but the DB has several rows for the symbol — it keeps the row best matching exchange truth and retires the rest). Closing is **DB-only** (never touches the exchange; the venue-side stop/TP still protects the real position; a wrong close is re-detected next pass as `missing_in_db`). It writes a `reconciliation_close` audit event + alert and deliberately does NOT write a fabricated-PnL `Trade` row (that would pollute calibration).

### Monitoring (`src/monitoring/`)

- Telegram bot: handles `/status`, `/positions`, `/pnl`, `/trades`, `/halt`, `/resume`, `/close <symbol>`, `/close_all`, `/budget`, `/redemptions`. Also receives event-play approval taps. The `/close` family flattens via `OrderManager.force_close`; the bot is given the per-venue OrderManagers at composition time through `register_order_managers` (without that wiring the commands fail with "no order manager registered").
- Structured logs to `logs/<component>.jsonl`, rotated daily.
- Simple text-based dashboard via `python -m src.monitoring.dashboard` (uses `rich` library).

### Storage (`src/storage/`)

SQLAlchemy 2.0 models, Alembic migrations. See `docs/04-data-schema.md`.

---

## Data flow — happy path

1. WS push: new 15-min candle for `BTC-PERP` arrives.
2. `trend_scanner.py` is scheduled; reads candles from cache, computes indicators, emits `TrendSignal(symbol="BTC-PERP", side="long", confidence=0.82, suggested_stop=..., suggested_tp=...)`.
3. Dispatcher routes to risk manager.
4. Risk manager: checks position count (1 of 3 used), daily loss (within limit), leverage (5x OK), correlation (no other BTC exposure), sizes the position to 1% account risk. Returns `RiskApproved(order_qty=0.05, leverage=5, stop=..., tp=...)`.
5. Order manager: places a market order on Hyperliquid with stop and TP attached. Listens for fill.
6. Fill received: `position` row created, `trade` row created, Telegram notification sent.
7. Position monitored until stop/TP hits or trailing-stop logic moves the stop up.
8. Close: `position` updated, P&L logged, daily equity snapshot updated.

---

## Design principles

- **Strategies are signal producers, not traders.** They never call execution directly. Risk manager is always in the path.
- **Execution is venue-agnostic at the strategy level.** Switching venue per symbol is a config decision, not a code change.
- **Local DB is the source of truth for *intent*. Exchange is the source of truth for *reality*.** Reconciliation loop bridges them.
- **Fail loud.** Any unexpected state pushes a Telegram alert and writes to ERROR log. Silent failures are the enemy.
- **Reversible defaults.** Every config knob has a sane default that errs safe.

---

## What this architecture explicitly does NOT do

- High-frequency or latency-sensitive trading. The loop is seconds-to-minutes, not microseconds.
- Cross-exchange market-making. Not the goal.
- Margin/spot lending. Perps only initially.
- Discretionary trade entry by the operator outside the event-play flow. (Manual trades happen in the exchange UI directly and don't pass through this system.)

# 04 — Data Schema

Database schema and Pydantic data models. SQLite in Phase 1, Postgres from Phase 4.

All timestamps are UTC, stored as ISO 8601 strings in SQLite, `TIMESTAMPTZ` in Postgres.

---

## Tables

### `candles`

Historical OHLCV data. One row per (symbol, timeframe, timestamp).

| Column | Type | Notes |
|---|---|---|
| `symbol` | TEXT | venue-native (e.g. `BTC`, `BTCUSDT`) |
| `venue` | TEXT | `hyperliquid` \| `bybit` \| `binance` |
| `timeframe` | TEXT | `15m`, `1h`, `4h`, `1d` |
| `timestamp` | TIMESTAMP | candle open time |
| `open` | REAL | |
| `high` | REAL | |
| `low` | REAL | |
| `close` | REAL | |
| `volume` | REAL | base-asset volume |

**Primary key:** `(symbol, venue, timeframe, timestamp)`
**Indexes:** `(symbol, timeframe, timestamp DESC)`

### `funding_rates`

| Column | Type | Notes |
|---|---|---|
| `symbol` | TEXT | |
| `venue` | TEXT | |
| `timestamp` | TIMESTAMP | funding period start |
| `rate` | REAL | per-period rate, not annualized |

**Primary key:** `(symbol, venue, timestamp)`

### `signals`

Every signal emitted by either scanner, regardless of whether it became a trade.

| Column | Type | Notes |
|---|---|---|
| `id` | TEXT | UUID |
| `created_at` | TIMESTAMP | |
| `source` | TEXT | `trend` \| `event` |
| `symbol` | TEXT | venue-native (see "Symbol naming" below) |
| `venue` | TEXT | `hyperliquid` \| `bybit` \| `polymarket` |
| `side` | TEXT | `long` \| `short` |
| `confidence` | REAL | 0-1 |
| `suggested_stop_pct` | REAL | |
| `suggested_tp_pct` | REAL | |
| `payload` | JSON | full signal payload, source-specific. Named `payload` (not `metadata`) because SQLAlchemy's Declarative base reserves the `metadata` attribute. |
| `outcome` | TEXT | `executed` \| `rejected_risk` \| `rejected_operator` \| `expired` |
| `outcome_reason` | TEXT | nullable; risk reject reason, or operator reject |
| `trade_id` | TEXT | nullable; FK to `trades.id` if executed |

### `trades`

A trade = one round trip (entry → exit). One row per closed trade.

| Column | Type | Notes |
|---|---|---|
| `id` | TEXT | UUID |
| `signal_id` | TEXT | FK to `signals.id` |
| `symbol` | TEXT | |
| `venue` | TEXT | |
| `side` | TEXT | |
| `entry_time` | TIMESTAMP | |
| `entry_price` | REAL | average fill price |
| `exit_time` | TIMESTAMP | |
| `exit_price` | REAL | |
| `quantity` | REAL | base units |
| `leverage` | REAL | |
| `notional_at_entry` | REAL | |
| `realized_pnl` | REAL | quote currency (USD) |
| `realized_pnl_pct` | REAL | of equity at entry |
| `fees_paid` | REAL | |
| `exit_reason` | TEXT | `tp` \| `stop` \| `trailing_stop` \| `time_stop` \| `regime_stop` \| `manual` \| `drawdown_halt` |
| `metadata` | JSON | |

### `positions`

Currently-open positions. One row per open position, deleted when closed (data moves to `trades`).

| Column | Type | Notes |
|---|---|---|
| `id` | TEXT | UUID |
| `signal_id` | TEXT | FK |
| `symbol` | TEXT | |
| `venue` | TEXT | |
| `side` | TEXT | |
| `entry_time` | TIMESTAMP | |
| `entry_price` | REAL | |
| `quantity` | REAL | |
| `leverage` | REAL | |
| `current_stop_price` | REAL | updated by trailing logic |
| `current_tp_price` | REAL | |
| `exchange_order_id` | TEXT | for reconciliation |
| `exchange_stop_order_id` | TEXT | |
| `exchange_tp_order_id` | TEXT | |
| `last_synced_at` | TIMESTAMP | last reconciliation check |

### `equity_snapshots`

Sampled every 1 minute, plus on every trade close.

| Column | Type | Notes |
|---|---|---|
| `timestamp` | TIMESTAMP | |
| `equity` | REAL | total account equity in USD |
| `available_balance` | REAL | |
| `unrealized_pnl` | REAL | |
| `open_position_count` | INTEGER | |
| `high_water_mark` | REAL | running max of equity since last reset |

**Primary key:** `timestamp`

### `bot_state`

Single-row table holding the bot's operational state.

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER | always 1 |
| `status` | TEXT | `running` \| `halted_drawdown` \| `halted_daily_loss` \| `halted_manual` |
| `halt_reason` | TEXT | nullable |
| `halted_at` | TIMESTAMP | nullable |
| `paper_mode` | BOOLEAN | true = no real orders sent |
| `updated_at` | TIMESTAMP | |

### `universe_snapshots`

Tradable universe snapshot — top symbols per venue by 24h USD volume. Refreshed
monthly by the backfill / universe-refresh script. Historical snapshots are
retained so that backtests can use the universe that was tradable at the time
of the signal, not the current one.

| Column | Type | Notes |
|---|---|---|
| `snapshot_at` | TIMESTAMP | when the snapshot was taken |
| `venue` | TEXT | `hyperliquid` \| `bybit` |
| `symbol` | TEXT | venue-native |
| `rank` | INTEGER | 1..N within `(snapshot_at, venue)` |
| `volume_24h_usd` | REAL | 24h notional in USD at snapshot time |

**Primary key:** `(snapshot_at, venue, symbol)`

For Hyperliquid, ranking is by `dayNtlVlm` from the `metaAndAssetCtxs` info
endpoint. For Bybit, ranking is by `quoteVolume` (USDT) from `fetchTickers`,
filtered to USDT-linear perps only.

### Symbol naming

Symbols are stored venue-native. There is no synthetic `-PERP` suffix; the
`(venue, symbol, timeframe, timestamp)` tuple on `candles` is the canonical
key, and `venue` disambiguates.

- Hyperliquid: `BTC`, `ETH`, `SOL`, ...
- Bybit (USDT linear): `BTCUSDT`, `ETHUSDT`, ...
- Polymarket: market slug (e.g. `will-bitcoin-hit-100k`).

The helper `thabrew.data.symbols.canonical_symbol(venue, symbol)` returns a
human-facing display form like `BTC (Hyperliquid)` for logs and Telegram
messages. Storage keys never use it.

### `llm_calls`

Audit trail of every Claude API call. Useful for cost tracking and debugging signal quality.

| Column | Type | Notes |
|---|---|---|
| `id` | TEXT | |
| `timestamp` | TIMESTAMP | |
| `model` | TEXT | |
| `purpose` | TEXT | `event_analysis` \| `daily_summary` \| `other` |
| `input_tokens` | INTEGER | |
| `output_tokens` | INTEGER | |
| `cost_usd` | REAL | computed |
| `latency_ms` | INTEGER | |
| `request_hash` | TEXT | for dedup |
| `response` | JSON | full structured response |

---

## Data sources & integrity

Thabrew uses different data sources for different purposes. The same `candles` table holds rows from all of them, disambiguated by the `venue` column.

### Which venue for what

| Purpose | Venue(s) | Why |
|---|---|---|
| **Live trading — crypto perps** | `hyperliquid` (primary), `bybit` (backup) | Per CLAUDE.md deployment plan. |
| **Live trading — prediction markets** | `polymarket` | Per Phase 7.5. |
| **Backtest historical OHLCV** | `binance` | Cleanest multi-year perp history (2020+). USDT-margined perps via `ccxt.binanceusdm` public endpoints. **NOT a deployment venue** — no credentials, no live orders, ever. |
| **Live market data (for signal generation)** | `hyperliquid` / `bybit` | Whatever venue the live order will route to — we want signal data to come from the same venue we trade on, to avoid cross-venue divergence at execution time. |

### Integrity checks at backfill time

Bybit USDT-perp candle history contains intermittent flash-spike bad ticks (we observed AAVE 4h high recorded as $199,999.98 against a real price ~$330, with the corrupted value bleeding into the bar's *close* and the next bar's *open*). Hyperliquid history has thin-liquidity zero-volume artefacts on newer listings. Binance history is the cleanest of the three but still occasionally has gaps around maintenance windows.

The backfill script applies these checks on every bar before insert:

1. **Close-jump gate.** Reject the bar if `|close - prev_close| / prev_close > 0.5`. Real bar-over-bar moves above 50% are rare enough that any such bar warrants manual investigation; corrupted ticks are the dominant case.
2. **High/low sanity.** Reject the bar if `high > 1.5 × max(open, close)` or `low < min(open, close) / 1.5`. A bar with a wick that far beyond the body is almost certainly a bad tick.
3. **Zero-volume gate.** Reject bars with `volume <= 0` for liquid symbols (defined as: any symbol that appears in the most recent `universe_snapshots` for that venue). Real flat trading on a top-30 perp is virtually unheard of within a 4h window.
4. **OHLC self-consistency.** Reject bars where `high < max(open, close)` or `low > min(open, close)` — these are sign of misordered fields and should never occur from a healthy exchange.

Rejected bars are not inserted. Counts of rejections per (venue, symbol, timeframe) are logged at WARNING level for each backfill run.

### Gap handling

Gaps in 4h or 15m series are tolerated by the indicator code (NaN-aware). If a backtest window contains a symbol with > 5% missing bars within the window, the backtest engine logs a warning and continues — the symbol's effective sample is just smaller. For the universe snapshot, a symbol whose backfill window has > 25% missing bars is excluded from the top-N rankings to avoid feeding a half-populated symbol into the strategy.

### Re-backfilling and reproducibility

The backfill script is idempotent (`ON CONFLICT DO NOTHING`). To recover from a bad backfill run, delete the affected rows manually (`DELETE FROM candles WHERE venue=? AND ...`) and re-run. To force a complete re-fetch with the latest integrity rules, drop the table contents for that venue and re-run.

---

## Pydantic models (inter-module contracts)

Pydantic v2 models for inter-module data flow. ORM (SQLAlchemy) models live
in `src/thabrew/storage/models.py`; runtime contracts (`TrendSignal`,
`EventSignal`, `ProposedOrder`, `ApprovedOrder`, `RejectedOrder`) will land
in `src/thabrew/storage/schemas.py` when the consuming modules are built
(Phase 2 for the signal types, Phase 3 for the order types). They are not
needed in Phase 1 because the data layer returns ORM instances directly.

Key models:

```python
class TrendSignal(BaseModel):
    id: UUID
    created_at: datetime
    symbol: str
    side: Literal["long", "short"]
    confidence: float = Field(ge=0, le=1)
    suggested_stop_pct: float = Field(gt=0, le=0.10)
    suggested_tp_pct: float = Field(gt=0, le=0.30)
    indicators: dict  # snapshot of indicators at signal time

class EventSignal(BaseModel):
    id: UUID
    created_at: datetime
    symbol: str
    side: Literal["long", "short"]
    confidence: float = Field(ge=0.6, le=1)  # LLM minimum is 0.6
    suggested_stop_pct: float
    suggested_tp_pct: float
    thesis: str
    catalyst: str
    item_ids: list[str]
    time_horizon_hours: int
    risk_flags: list[str] = []

class ProposedOrder(BaseModel):
    signal_id: UUID
    symbol: str
    side: Literal["long", "short"]
    suggested_stop_pct: float
    suggested_tp_pct: float
    source_strategy: Literal["trend", "event"]

class ApprovedOrder(BaseModel):
    proposed: ProposedOrder
    quantity: float
    leverage: float
    entry_price_ref: float  # market reference at time of approval
    stop_price: float
    tp_price: float
    risk_dollars: float

class RejectedOrder(BaseModel):
    proposed: ProposedOrder
    reason: str  # one of the documented reason codes
    detail: str | None = None
```

---

## Migrations

Alembic from day one. `src/storage/migrations/` holds migration scripts. Even for SQLite. Reason: when we switch to Postgres later, the migration path is already laid out.

To create a new migration:

```bash
alembic revision --autogenerate -m "description"
alembic upgrade head
```

Migrations must be **idempotent and reversible** (have a working `downgrade()`).

---

## Backups

- SQLite file is copied hourly to `backups/db_YYYYMMDD_HH.db`. Keep last 168 hours (1 week).
- Equity snapshots are also exported as CSV daily to `backups/equity_YYYYMMDD.csv` for off-system analysis.
- On Postgres: `pg_dump` daily, retained 30 days.

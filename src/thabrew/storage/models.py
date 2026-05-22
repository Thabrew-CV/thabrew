"""SQLAlchemy 2.0 ORM models.

Mirrors docs/04-data-schema.md. All timestamps are stored timezone-aware
(SQLite stores as ISO-8601 strings with offset; Postgres uses TIMESTAMPTZ
when we migrate in Phase 4+).

Polymarket-specific tables (Phase 7.5) — ``polymarket_positions`` and
``polymarket_trades`` — live in the Polymarket section below; binary
YES/NO shares with no leverage/stop, so they are deliberately separate
from the perp ``positions`` / ``trades`` tables.
"""

from __future__ import annotations

import enum
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    TypeDecorator,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class UTCDateTime(TypeDecorator):
    """Datetime column that enforces UTC on write and re-applies UTC tzinfo
    on read.

    Why: SQLite has no native timezone type. `DateTime(timezone=True)` writes
    ISO with offset but reads come back as naive datetimes, which silently
    breaks tz-arithmetic across the codebase. This wrapper makes the
    contract explicit: in == out, both tz-aware UTC, or we raise.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Any) -> Any:
        if value is None:
            return None
        if not isinstance(value, datetime):
            raise TypeError(f"UTCDateTime expects datetime, got {type(value).__name__}")
        if value.tzinfo is None:
            raise ValueError(
                "UTCDateTime received a naive datetime; all timestamps must be "
                "tz-aware UTC (use datetime.now(timezone.utc))."
            )
        return value.astimezone(UTC)

    def process_result_value(self, value: Any, dialect: Any) -> Any:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class Base(DeclarativeBase):
    """Common declarative base. Holds shared metadata for Alembic."""


# ────────────────────────────────────────────────────────────────────────────
# Market data
# ────────────────────────────────────────────────────────────────────────────


class Candle(Base):
    """OHLCV row. PK is (venue, symbol, timeframe, timestamp)."""

    __tablename__ = "candles"
    __table_args__ = (
        PrimaryKeyConstraint("venue", "symbol", "timeframe", "timestamp"),
        Index("ix_candles_symbol_tf_ts_desc", "symbol", "timeframe", "timestamp"),
    )

    venue: Mapped[str] = mapped_column(String(32))
    symbol: Mapped[str] = mapped_column(String(64))
    timeframe: Mapped[str] = mapped_column(String(8))  # 15m | 1h | 4h | 1d
    timestamp: Mapped[datetime] = mapped_column(UTCDateTime())
    open: Mapped[float] = mapped_column(Float)
    high: Mapped[float] = mapped_column(Float)
    low: Mapped[float] = mapped_column(Float)
    close: Mapped[float] = mapped_column(Float)
    volume: Mapped[float] = mapped_column(Float)  # base-asset volume

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<Candle {self.venue}/{self.symbol}/{self.timeframe} "
            f"@ {self.timestamp.isoformat()} close={self.close}>"
        )


class FundingRate(Base):
    """Per-period funding rate (not annualised). PK is (venue, symbol, timestamp)."""

    __tablename__ = "funding_rates"
    __table_args__ = (
        PrimaryKeyConstraint("venue", "symbol", "timestamp"),
    )

    venue: Mapped[str] = mapped_column(String(32))
    symbol: Mapped[str] = mapped_column(String(64))
    timestamp: Mapped[datetime] = mapped_column(UTCDateTime())
    rate: Mapped[float] = mapped_column(Float)


# ────────────────────────────────────────────────────────────────────────────
# Universe (per operator decision: top-30 by HL 24h USD volume, snapshot monthly)
# ────────────────────────────────────────────────────────────────────────────


class UniverseSnapshot(Base):
    """Snapshot of the tradable universe at a point in time.

    Refreshed monthly. The `rank` column is 1..N within (snapshot_at, venue).
    """

    __tablename__ = "universe_snapshots"
    __table_args__ = (
        PrimaryKeyConstraint("snapshot_at", "venue", "symbol"),
    )

    snapshot_at: Mapped[datetime] = mapped_column(UTCDateTime())
    venue: Mapped[str] = mapped_column(String(32))
    symbol: Mapped[str] = mapped_column(String(64))
    rank: Mapped[int] = mapped_column(Integer)
    volume_24h_usd: Mapped[float] = mapped_column(Float)


# ────────────────────────────────────────────────────────────────────────────
# Signals, trades, positions
# ────────────────────────────────────────────────────────────────────────────


class Signal(Base):
    """Every signal emitted, executed or not."""

    __tablename__ = "signals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    source: Mapped[str] = mapped_column(String(16))  # trend | event
    symbol: Mapped[str] = mapped_column(String(64))
    venue: Mapped[str] = mapped_column(String(32))
    side: Mapped[str] = mapped_column(String(8))  # long | short
    confidence: Mapped[float] = mapped_column(Float)
    suggested_stop_pct: Mapped[float] = mapped_column(Float)
    suggested_tp_pct: Mapped[float] = mapped_column(Float)
    payload: Mapped[dict] = mapped_column(JSON)  # full signal payload (renamed
    # from `metadata` since SQLAlchemy reserves that name on Declarative bases)
    outcome: Mapped[str | None] = mapped_column(String(32), nullable=True)
    outcome_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    trade_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("trades.id"), nullable=True
    )


class Trade(Base):
    """Closed round trip: one row per closed trade."""

    __tablename__ = "trades"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    signal_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    symbol: Mapped[str] = mapped_column(String(64))
    venue: Mapped[str] = mapped_column(String(32))
    side: Mapped[str] = mapped_column(String(8))
    entry_time: Mapped[datetime] = mapped_column(UTCDateTime())
    entry_price: Mapped[float] = mapped_column(Float)
    exit_time: Mapped[datetime] = mapped_column(UTCDateTime())
    exit_price: Mapped[float] = mapped_column(Float)
    quantity: Mapped[float] = mapped_column(Float)
    leverage: Mapped[float] = mapped_column(Float)
    notional_at_entry: Mapped[float] = mapped_column(Float)
    realized_pnl: Mapped[float] = mapped_column(Float)
    realized_pnl_pct: Mapped[float] = mapped_column(Float)
    fees_paid: Mapped[float] = mapped_column(Float)
    exit_reason: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Phase 5: distinguishes paper-mode trades from live. Defaults to False so
    # legacy rows (pre-Phase 5) are treated as live.
    paper: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class Position(Base):
    """Currently-open position. Row is deleted when closed (moves to trades)."""

    __tablename__ = "positions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    signal_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    symbol: Mapped[str] = mapped_column(String(64))
    venue: Mapped[str] = mapped_column(String(32))
    side: Mapped[str] = mapped_column(String(8))
    entry_time: Mapped[datetime] = mapped_column(UTCDateTime())
    entry_price: Mapped[float] = mapped_column(Float)
    quantity: Mapped[float] = mapped_column(Float)
    leverage: Mapped[float] = mapped_column(Float)
    current_stop_price: Mapped[float] = mapped_column(Float)
    current_tp_price: Mapped[float] = mapped_column(Float)
    exchange_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    exchange_stop_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    exchange_tp_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    # Phase 5: distinguishes paper-mode positions from live. Defaults to False
    # so legacy rows (pre-Phase 5) are treated as live.
    paper: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


# ────────────────────────────────────────────────────────────────────────────
# Polymarket (Phase 7.5) — prediction-market positions + closed trades.
# Separate tables from perps: binary YES/NO shares, no leverage, no stop/tp,
# on-chain identifiers, capped loss = entry cost. See docs/08 + docs/04.
# ────────────────────────────────────────────────────────────────────────────


class PolymarketPosition(Base):
    """Currently-open Polymarket position. Row moves to ``polymarket_trades``
    on close (sell, resolution, or redemption)."""

    __tablename__ = "polymarket_positions"
    __table_args__ = (
        Index("ix_pm_positions_status", "status"),
        Index("ix_pm_positions_market", "market_slug"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    signal_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    market_slug: Mapped[str] = mapped_column(String(128))
    market_question: Mapped[str | None] = mapped_column(String(512), nullable=True)
    outcome: Mapped[str] = mapped_column(String(8))   # yes | no
    condition_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    token_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    entry_time: Mapped[datetime] = mapped_column(UTCDateTime())
    entry_price: Mapped[float] = mapped_column(Float)   # per-share, $0..$1
    quantity: Mapped[int] = mapped_column(Integer)      # number of shares
    usdc_in: Mapped[float] = mapped_column(Float)       # total USDC spent
    target_exit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    resolution_time: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True
    )
    current_mark_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    # open | closed_sold | closed_resolved | closed_redeemed
    status: Mapped[str] = mapped_column(String(32), default="open")
    realized_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    exchange_order_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True
    )
    # LLM-emitted confidence the bet was entered at — carried into the trade
    # row + the calibration scoreboard so per-niche honesty can be graded
    # (POLYMARKET-STRATEGY §2I). Nullable: pre-existing rows have none.
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    paper: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class PolymarketTrade(Base):
    """Closed Polymarket round trip: one row per closed position."""

    __tablename__ = "polymarket_trades"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    signal_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    market_slug: Mapped[str] = mapped_column(String(128))
    market_question: Mapped[str | None] = mapped_column(String(512), nullable=True)
    outcome: Mapped[str] = mapped_column(String(8))
    condition_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    token_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    entry_time: Mapped[datetime] = mapped_column(UTCDateTime())
    entry_price: Mapped[float] = mapped_column(Float)
    exit_time: Mapped[datetime] = mapped_column(UTCDateTime())
    exit_price: Mapped[float] = mapped_column(Float)   # per-share; 1.0/0.0 if resolved
    quantity: Mapped[int] = mapped_column(Integer)
    usdc_in: Mapped[float] = mapped_column(Float)
    usdc_out: Mapped[float] = mapped_column(Float)
    realized_pnl: Mapped[float] = mapped_column(Float)
    realized_pnl_pct: Mapped[float] = mapped_column(Float)
    fees_paid: Mapped[float] = mapped_column(Float)
    # sold | resolved_win | resolved_loss | redeemed | behavioral_stop
    exit_reason: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Entry confidence, carried from the position (POLYMARKET-STRATEGY §2I).
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    paper: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


# ────────────────────────────────────────────────────────────────────────────
# Equity / bot state
# ────────────────────────────────────────────────────────────────────────────


class EquitySnapshot(Base):
    """1-min sampled equity + on every trade close.

    The ``paper`` column (Phase 7.6e v2) separates simulator equity from
    live-money equity so the dashboard can render two parallel curves.
    Python default = True matches the current paper-only reality; the
    live-mode runtime must explicitly pass ``paper=False`` when it
    starts writing real-money snapshots (Phase 9).
    """

    __tablename__ = "equity_snapshots"

    timestamp: Mapped[datetime] = mapped_column(UTCDateTime(), primary_key=True)
    equity: Mapped[float] = mapped_column(Float)
    available_balance: Mapped[float] = mapped_column(Float)
    unrealized_pnl: Mapped[float] = mapped_column(Float)
    open_position_count: Mapped[int] = mapped_column(Integer)
    high_water_mark: Mapped[float] = mapped_column(Float)
    paper: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class BotStatus(enum.StrEnum):
    RUNNING = "running"
    HALTED_DRAWDOWN = "halted_drawdown"
    HALTED_DAILY_LOSS = "halted_daily_loss"
    HALTED_MANUAL = "halted_manual"


class BotState(Base):
    """Single-row operational state. id is always 1."""

    __tablename__ = "bot_state"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_bot_state_singleton"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    status: Mapped[str] = mapped_column(String(32), default=BotStatus.RUNNING.value)
    halt_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    halted_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    paper_mode: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


# ────────────────────────────────────────────────────────────────────────────
# LLM audit trail
# ────────────────────────────────────────────────────────────────────────────


class LLMCall(Base):
    """Audit trail of every Claude API call."""

    __tablename__ = "llm_calls"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    timestamp: Mapped[datetime] = mapped_column(UTCDateTime())
    model: Mapped[str] = mapped_column(String(64))
    purpose: Mapped[str] = mapped_column(String(32))
    input_tokens: Mapped[int] = mapped_column(Integer)
    output_tokens: Mapped[int] = mapped_column(Integer)
    cost_usd: Mapped[float] = mapped_column(Float)
    latency_ms: Mapped[int] = mapped_column(Integer)
    request_hash: Mapped[str] = mapped_column(String(64))
    response: Mapped[dict] = mapped_column(JSON)


# ────────────────────────────────────────────────────────────────────────────
# System events (Phase 7.6d)
# ────────────────────────────────────────────────────────────────────────────


class SystemEvent(Base):
    """Append-only audit row for runtime subsystems.

    Phase 7.6d: ReconciliationLoop, AlertRouter, and EventScanner write
    here so the dashboard's "Bot status detail" panel can render real
    operational state instead of placeholders.

    Kinds:
      - "reconciliation": one row per reconciliation tick.
          payload = {n_db, n_exchange, n_matched, discrepancies: [...]}
      - "alert": AlertRouter.notify() with a non-budget key.
          payload = {message, key}
      - "budget": AlertRouter.notify() with a key starting "llm_budget".
          payload = {message, key, band?}
      - "scanner": one row per EventScanner.scan_once tick.
          payload = {items_polled, proposals_emitted, llm_batches}

    `source` is a short subsystem tag (e.g. "reconciliation_loop",
    "alert_router", "event_scanner") so the dashboard can group rows by
    producer if needed.
    """

    __tablename__ = "system_events"
    __table_args__ = (
        Index("ix_system_events_ts", "ts"),
        Index("ix_system_events_kind_ts", "kind", "ts"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(UTCDateTime())
    kind: Mapped[str] = mapped_column(String(32))
    severity: Mapped[str] = mapped_column(String(16))  # info | warning | error
    source: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSON)

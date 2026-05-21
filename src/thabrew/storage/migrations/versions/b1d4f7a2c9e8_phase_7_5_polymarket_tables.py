"""phase_7_5_polymarket_tables

Phase 7.5: prediction-market venue. Adds polymarket_positions (open) and
polymarket_trades (closed round-trips). Binary YES/NO outcome shares —
no leverage, no exchange stop/tp — so these are separate from the perp
positions / trades tables. Mirrors thabrew.storage.models.

Revision ID: b1d4f7a2c9e8
Revises: a4f8e1c9d702
Create Date: 2026-05-21 09:30:00.000000+00:00

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'b1d4f7a2c9e8'
down_revision: str | Sequence[str] | None = 'a4f8e1c9d702'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'polymarket_positions',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('signal_id', sa.String(length=36), nullable=True),
        sa.Column('market_slug', sa.String(length=128), nullable=False),
        sa.Column('market_question', sa.String(length=512), nullable=True),
        sa.Column('outcome', sa.String(length=8), nullable=False),
        sa.Column('condition_id', sa.String(length=80), nullable=True),
        sa.Column('token_id', sa.String(length=80), nullable=True),
        sa.Column('entry_time', sa.DateTime(timezone=True), nullable=False),
        sa.Column('entry_price', sa.Float(), nullable=False),
        sa.Column('quantity', sa.Integer(), nullable=False),
        sa.Column('usdc_in', sa.Float(), nullable=False),
        sa.Column('target_exit_price', sa.Float(), nullable=True),
        sa.Column('resolution_time', sa.DateTime(timezone=True), nullable=True),
        sa.Column('current_mark_price', sa.Float(), nullable=True),
        sa.Column('status', sa.String(length=32), nullable=False),
        sa.Column('realized_pnl', sa.Float(), nullable=True),
        sa.Column('exchange_order_id', sa.String(length=80), nullable=True),
        sa.Column('last_synced_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('paper', sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('polymarket_positions', schema=None) as batch_op:
        batch_op.create_index(
            'ix_pm_positions_market', ['market_slug'], unique=False
        )
        batch_op.create_index(
            'ix_pm_positions_status', ['status'], unique=False
        )

    op.create_table(
        'polymarket_trades',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('signal_id', sa.String(length=36), nullable=True),
        sa.Column('market_slug', sa.String(length=128), nullable=False),
        sa.Column('market_question', sa.String(length=512), nullable=True),
        sa.Column('outcome', sa.String(length=8), nullable=False),
        sa.Column('condition_id', sa.String(length=80), nullable=True),
        sa.Column('token_id', sa.String(length=80), nullable=True),
        sa.Column('entry_time', sa.DateTime(timezone=True), nullable=False),
        sa.Column('entry_price', sa.Float(), nullable=False),
        sa.Column('exit_time', sa.DateTime(timezone=True), nullable=False),
        sa.Column('exit_price', sa.Float(), nullable=False),
        sa.Column('quantity', sa.Integer(), nullable=False),
        sa.Column('usdc_in', sa.Float(), nullable=False),
        sa.Column('usdc_out', sa.Float(), nullable=False),
        sa.Column('realized_pnl', sa.Float(), nullable=False),
        sa.Column('realized_pnl_pct', sa.Float(), nullable=False),
        sa.Column('fees_paid', sa.Float(), nullable=False),
        sa.Column('exit_reason', sa.String(length=32), nullable=False),
        sa.Column('payload', sa.JSON(), nullable=True),
        sa.Column('paper', sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )


def downgrade() -> None:
    op.drop_table('polymarket_trades')
    with op.batch_alter_table('polymarket_positions', schema=None) as batch_op:
        batch_op.drop_index('ix_pm_positions_status')
        batch_op.drop_index('ix_pm_positions_market')
    op.drop_table('polymarket_positions')

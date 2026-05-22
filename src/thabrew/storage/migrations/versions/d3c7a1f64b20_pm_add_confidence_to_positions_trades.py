"""pm_add_confidence_to_polymarket_positions_and_trades

Adds the entry `confidence` column to ``polymarket_positions`` and
``polymarket_trades`` so a settled bet remembers the confidence it was made
at — the input the calibration scoreboard needs to grade per-niche honesty
(POLYMARKET-STRATEGY §2I). Nullable: pre-existing rows simply have no
confidence and are skipped by the scoreboard.

Revision ID: d3c7a1f64b20
Revises: b1d4f7a2c9e8
Create Date: 2026-05-22 00:00:00.000000+00:00

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'd3c7a1f64b20'
down_revision: str | Sequence[str] | None = 'b1d4f7a2c9e8'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table('polymarket_positions', schema=None) as batch_op:
        batch_op.add_column(sa.Column('confidence', sa.Float(), nullable=True))
    with op.batch_alter_table('polymarket_trades', schema=None) as batch_op:
        batch_op.add_column(sa.Column('confidence', sa.Float(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('polymarket_trades', schema=None) as batch_op:
        batch_op.drop_column('confidence')
    with op.batch_alter_table('polymarket_positions', schema=None) as batch_op:
        batch_op.drop_column('confidence')

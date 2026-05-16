"""phase_7_6d_add_system_events

Phase 7.6d: append-only audit table for ReconciliationLoop,
AlertRouter, and EventScanner. Read by the dashboard's
"Bot status detail" panel.

Revision ID: c2e733b2adfb
Revises: e86361a69d05
Create Date: 2026-05-15 05:01:51.967454+00:00

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'c2e733b2adfb'
down_revision: str | Sequence[str] | None = 'e86361a69d05'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'system_events',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('ts', sa.DateTime(timezone=True), nullable=False),
        sa.Column('kind', sa.String(length=32), nullable=False),
        sa.Column('severity', sa.String(length=16), nullable=False),
        sa.Column('source', sa.String(length=64), nullable=False),
        sa.Column('payload', sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('system_events', schema=None) as batch_op:
        batch_op.create_index(
            'ix_system_events_kind_ts', ['kind', 'ts'], unique=False
        )
        batch_op.create_index(
            'ix_system_events_ts', ['ts'], unique=False
        )


def downgrade() -> None:
    with op.batch_alter_table('system_events', schema=None) as batch_op:
        batch_op.drop_index('ix_system_events_ts')
        batch_op.drop_index('ix_system_events_kind_ts')
    op.drop_table('system_events')

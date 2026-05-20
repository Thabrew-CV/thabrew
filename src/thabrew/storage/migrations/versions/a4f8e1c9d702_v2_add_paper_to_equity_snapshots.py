"""v2_add_paper_to_equity_snapshots

Phase 7.6e v2 dashboard: enables paper/live separation on equity_snapshots,
mirroring the existing positions.paper / trades.paper columns added in the
Phase-5 migration. All historical rows are backfilled to paper=True because
the system has been paper-only up to this point (per the foundation charter
§4: $100 paper tranche is the current actual state; live trading is gated on
Phase 9). When live trading lands, the live-mode runtime will explicitly pass
paper=False at write time; the model retains a Python-side default of True
to minimise disruption to existing test fixtures and demo seeds.

Revision ID: a4f8e1c9d702
Revises: c2e733b2adfb
Create Date: 2026-05-20 09:30:00.000000+00:00

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'a4f8e1c9d702'
down_revision: str | Sequence[str] | None = 'c2e733b2adfb'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # NOT NULL + server_default=true so every existing row backfills to
    # paper=True. The current reality is the whole equity history is
    # paper; this matches operator-accepted ground truth in the v2
    # dashboard design (see docs/research/dashboard-v2-mockup.html).
    with op.batch_alter_table('equity_snapshots', schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                'paper',
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
            )
        )


def downgrade() -> None:
    with op.batch_alter_table('equity_snapshots', schema=None) as batch_op:
        batch_op.drop_column('paper')

"""HYL-74 tier 2: per-day travel modes — nullable trips.day_modes JSON

Revision ID: f8c2d4a6b1e9
Revises: f8a2c6e1d4b9
Create Date: 2026-07-12 00:00:00.000000

One profile per day (["car", "transit", …], aligned with day_windows). NULL means the
scalar `profile` column applies to every day — which is exactly what every pre-feature
trip should do, so the column is nullable with no backfill and no server default.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f8c2d4a6b1e9'
down_revision: Union[str, Sequence[str], None] = 'f8a2c6e1d4b9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('trips', sa.Column('day_modes', sa.JSON(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('trips', 'day_modes')

"""HYL-93 trip companion: trip_stops.status (planned | done | skipped)

Revision ID: f8a2c6e1d4b9
Revises: e5b1d9c3a2f7
Create Date: 2026-07-07 00:00:00.000000

Per-stop day-of progress so the app can accompany the trip, not just plan it: a stop
starts "planned" and the traveler marks it "done" or "skipped". Existing rows migrate
cleanly via the server_default.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f8a2c6e1d4b9'
down_revision: Union[str, Sequence[str], None] = 'e5b1d9c3a2f7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('trip_stops', sa.Column('status', sa.String(),
                                          nullable=False, server_default='planned'))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('trip_stops', 'status')

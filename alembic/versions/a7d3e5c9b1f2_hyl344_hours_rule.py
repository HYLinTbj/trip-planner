"""HYL-344 opening hours: one rule per place, with its source and OSM id

Revision ID: a7d3e5c9b1f2
Revises: f8c2d4a6b1e9
Create Date: 2026-12-30 00:00:00.000000

Adds pois.hours_rule, hours_source, hours_checked_at and osm_ref, and converts the old
`hours` JSON into rules. Converted hours count as typed ("manual"), because nothing recorded
where they came from, so a refresh from OSM never replaces them on its own.

The old column stays, unread, as the way back until the Denver sign-off (HYL-348). A
downgrade returns to it, so it loses hours added or changed after this upgrade.
"""
import json
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a7d3e5c9b1f2'
down_revision: Union[str, Sequence[str], None] = 'f8c2d4a6b1e9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    from app.hours import rule_from_weekly_hours    # env.py puts backend/ on the path

    op.add_column('pois', sa.Column('hours_rule', sa.String(), nullable=True))
    op.add_column('pois', sa.Column('hours_source', sa.String(), nullable=True))
    op.add_column('pois', sa.Column('hours_checked_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('pois', sa.Column('osm_ref', sa.String(), nullable=True))

    pois = sa.table('pois', *(sa.column(c) for c in ('city_slug', 'id', 'hours', 'hours_rule',
                                                     'hours_source')))
    db = op.get_bind()
    for city, poi_id, hours in db.execute(sa.select(pois.c.city_slug, pois.c.id, pois.c.hours)).all():
        if isinstance(hours, str):          # SQLite hands JSON back as text
            hours = json.loads(hours)
        # Hours that can't be read stay unknown, which is how they were planned before.
        rule = rule_from_weekly_hours(hours) if isinstance(hours, dict) else None
        if rule is not None:
            db.execute(pois.update()
                       .where(pois.c.city_slug == city, pois.c.id == poi_id)
                       .values(hours_rule=rule, hours_source='manual'))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('pois', 'osm_ref')
    op.drop_column('pois', 'hours_checked_at')
    op.drop_column('pois', 'hours_source')
    op.drop_column('pois', 'hours_rule')

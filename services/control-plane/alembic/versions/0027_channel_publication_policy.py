"""Add delegated YouTube publication policy to channel schedules."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0027_channel_publication_policy"
down_revision = "0026_channel_production_schedule"


def upgrade():
    op.add_column("channel_production_schedules", sa.Column("publication_policy", postgresql.JSONB()))


def downgrade():
    if op.get_bind().execute(sa.text(
        "SELECT EXISTS (SELECT 1 FROM channel_production_schedules WHERE publication_policy IS NOT NULL)"
    )).scalar():
        raise RuntimeError("Retain publication policy history before downgrading")
    op.drop_column("channel_production_schedules", "publication_policy")

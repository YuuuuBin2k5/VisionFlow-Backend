"""Store daily editorial schedules for durable Production."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0026_channel_production_schedule"
down_revision = "0025_provider_spend_guards"


def upgrade():
    op.create_table(
        "channel_production_schedules",
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("profile_id", sa.String(128), primary_key=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("timezone", sa.String(64), nullable=False),
        sa.Column("local_time", sa.String(5), nullable=False),
        sa.Column("editorial_direction", sa.Text(), nullable=False),
        sa.Column("profile_snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("updated_by", sa.String(512), nullable=False),
        sa.Column("next_run_at", sa.DateTime(timezone=True)),
        sa.Column("last_slot_date", sa.String(10)),
        sa.Column("last_workflow_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("workflow_runs.id", ondelete="SET NULL")),
        sa.Column("attention_code", sa.String(64)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_channel_production_schedule_due", "channel_production_schedules", ["next_run_at"],
                    postgresql_where=sa.text("next_run_at IS NOT NULL"))


def downgrade():
    from sqlalchemy.sql import text

    if op.get_bind().execute(text("SELECT EXISTS (SELECT 1 FROM channel_production_schedules)")).scalar():
        raise RuntimeError("Export and retire configured channel schedules before downgrading")
    op.drop_table("channel_production_schedules")

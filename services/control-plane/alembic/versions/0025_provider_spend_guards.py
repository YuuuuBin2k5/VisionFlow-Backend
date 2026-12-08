"""Add scoped provider spend policies, holds and append-only operator audit.

Revision ID: 0025_provider_spend_guards
Revises: 0024_thumbnails_scheduling
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision = '0025_provider_spend_guards'
down_revision = '0024_thumbnails_scheduling'
branch_labels = None
depends_on = None


def timestamps():
    return [sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())]


def upgrade():
    op.create_table('provider_spend_policies',
        sa.Column('organization_id', pg.UUID(as_uuid=True), sa.ForeignKey('organizations.id'), primary_key=True),
        sa.Column('provider', sa.String(32), primary_key=True),
        sa.Column('version', sa.Integer(), nullable=False), sa.Column('enabled', sa.Boolean(), nullable=False),
        sa.Column('limit_micro_usd', sa.BigInteger(), nullable=False),
        sa.Column('held_micro_usd', sa.BigInteger(), nullable=False, server_default='0'),
        sa.Column('estimated_spend_micro_usd', sa.BigInteger(), nullable=False, server_default='0'),
        sa.Column('active_reservations', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('max_inflight', sa.Integer(), nullable=False),
        sa.Column('model_allowances', pg.JSONB(), nullable=False),
        sa.Column('updated_by', sa.String(512), nullable=False), *timestamps(),
        sa.CheckConstraint('limit_micro_usd >= 0 AND held_micro_usd >= 0 AND estimated_spend_micro_usd >= 0 AND active_reservations >= 0', name='ck_provider_spend_nonnegative'))
    op.create_table('provider_spend_reservations',
        sa.Column('id', pg.UUID(as_uuid=True), primary_key=True),
        sa.Column('organization_id', pg.UUID(as_uuid=True), nullable=False),
        sa.Column('provider', sa.String(32), nullable=False), sa.Column('call_key', sa.String(128), nullable=False),
        sa.Column('model_requested', sa.String(160), nullable=False), sa.Column('operation', sa.String(32), nullable=False),
        sa.Column('policy_version', sa.Integer(), nullable=False), sa.Column('allowance_snapshot', pg.JSONB(), nullable=False),
        sa.Column('reserved_micro_usd', sa.BigInteger(), nullable=False), sa.Column('estimated_micro_usd', sa.BigInteger()),
        sa.Column('state', sa.String(40), nullable=False), sa.Column('reason', sa.String(80)),
        sa.Column('execution', pg.JSONB(), nullable=False), sa.Column('usage_json', pg.JSONB()),
        sa.Column('reconciled_by', sa.String(512)), sa.Column('reconciliation_note', sa.Text()), *timestamps(),
        sa.ForeignKeyConstraint(['organization_id', 'provider'], ['provider_spend_policies.organization_id', 'provider_spend_policies.provider']),
        sa.UniqueConstraint('organization_id', 'call_key', name='uq_provider_spend_call'),
        sa.CheckConstraint('reserved_micro_usd > 0', name='ck_provider_reservation_positive'))
    op.create_index('ix_provider_spend_org_state', 'provider_spend_reservations', ['organization_id', 'state'])
    op.create_table('provider_spend_audit',
        sa.Column('id', pg.UUID(as_uuid=True), primary_key=True),
        sa.Column('organization_id', pg.UUID(as_uuid=True), sa.ForeignKey('organizations.id'), nullable=False),
        sa.Column('actor', sa.String(512), nullable=False), sa.Column('action', sa.String(48), nullable=False),
        sa.Column('snapshot', pg.JSONB(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()))
    op.create_index('ix_provider_spend_audit_organization_id', 'provider_spend_audit', ['organization_id'])


def downgrade():
    # Holds and audit are financial evidence. A schema rollback is only safe
    # before any budget data exists; use an application rollback afterwards.
    # Keep the locks through DROP/version update so a writer cannot insert
    # between the emptiness check and removal. SQL also guards --sql output.
    op.execute(sa.text('LOCK TABLE provider_spend_policies, provider_spend_reservations, provider_spend_audit IN ACCESS EXCLUSIVE MODE'))
    op.execute(sa.text("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM provider_spend_policies)
                OR EXISTS (SELECT 1 FROM provider_spend_reservations)
                OR EXISTS (SELECT 1 FROM provider_spend_audit) THEN
                RAISE EXCEPTION 'BUDGET_DOWNGRADE_REQUIRES_EMPTY_TABLES: retain ledger and roll back application code';
            END IF;
        END $$;
    """))
    op.drop_table('provider_spend_audit')
    op.drop_table('provider_spend_reservations')
    op.drop_table('provider_spend_policies')

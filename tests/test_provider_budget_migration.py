"""Real Alembic + backup drill, explicitly selected localhost and UUID schema only.

Does not import legacy migration tests, dotenv or live provider clients.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy import null
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

BACKEND = Path(__file__).resolve().parents[1]
CONTROL_PLANE = BACKEND / 'services/control-plane'
sys.path.insert(0, str(CONTROL_PLANE))
from app.infrastructure.models import Organization, ProviderSpendAudit
from app.infrastructure.spend_repository import PostgresSpendRepository
from production.spend_policy import BudgetGateError, ModelSpendAllowance

RENDER_BASELINE = '0021_remote_render_workers'
PREVIOUS = '0024_thumbnails_scheduling'
TARGET = '0025_provider_spend_guards'
CHANNEL_SCHEDULE = '0026_channel_production_schedule'
PUBLICATION_POLICY = '0027_channel_publication_policy'
TABLES = ('provider_spend_policies', 'provider_spend_reservations', 'provider_spend_audit')
ORG = uuid.UUID('b03e5172-7401-4a4b-a9d2-d30432f3a786')
MODEL = 'gemini-3.8-flash'


@pytest.fixture
def migration_database():
    value = os.getenv('VISIONFLOW_TEST_POSTGRES_URL')
    if not value:
        pytest.skip('Select a localhost test URL explicitly')
    parsed = make_url(value)
    if (parsed.get_backend_name() != 'postgresql' or parsed.host not in {'localhost', '127.0.0.1', '::1'}
            or set(parsed.query).difference({'sslmode'})):
        pytest.fail('Only an explicitly selected localhost test URL without routing overrides is allowed')
    schema = 'vf_budget_migration_' + uuid.uuid4().hex
    raw = create_engine(value, connect_args={'connect_timeout': 5})
    with raw.begin() as db:
        db.execute(text(f'CREATE SCHEMA "{schema}"'))
    options = f'-csearch_path={schema} -clock_timeout=2000 -cstatement_timeout=15000'
    engine = create_engine(value, connect_args={'connect_timeout': 5, 'options': options})
    env = {**os.environ, 'DATABASE_URL': value, 'MIGRATION_DATABASE_URL': value,
           'VISIONFLOW_ALLOW_INSECURE_DB': 'true', 'VISIONFLOW_ENABLE_LIVE_GEMINI': '0', 'PGOPTIONS': options}
    for name in ('DIRECT_DATABASE_URL', 'PGSERVICE', 'PGSERVICEFILE'):
        env.pop(name, None)
    def migrate(action, revision, *, success=True):
        result = subprocess.run([sys.executable, '-m', 'alembic', action, revision], cwd=CONTROL_PLANE,
                                env=env, capture_output=True, text=True, timeout=90)
        if success:
            assert result.returncode == 0, result.stderr
        return result
    try:
        migrate('upgrade', PREVIOUS)
        with Session(engine) as db:
            db.add(Organization(id=ORG, slug='migration-fixture', name='Local fixture only'))
            db.commit()
        yield engine, migrate, schema, parsed, env
    finally:
        engine.dispose()
        with raw.begin() as db:
            db.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        raw.dispose()


def revision(engine):
    with engine.connect() as db:
        return db.execute(text('SELECT version_num FROM alembic_version')).scalar_one()


def snapshot(engine):
    with engine.connect() as db:
        return {table: db.execute(text(f'SELECT to_jsonb(t)::text FROM {table} AS t ORDER BY 1')).scalars().all()
                for table in TABLES}


def seed_hold(engine):
    # Synthetic rates/usage, never a live allowance or a price claim.
    card = ModelSpendAllowance.model_validate_json(json.dumps({
        'operation': 'generate_content', 'input_rate_micro_usd_per_million': 750000,
        'output_rate_micro_usd_per_million': 3750000, 'max_input_tokens': 8192,
        'max_output_tokens': 8192, 'max_request_bytes': 16384,
        'valid_until': '2099-01-01T00:00:00Z', 'pricing_source': 'https://fixture.invalid/pricing'}))
    with Session(engine) as db:
        repo = PostgresSpendRepository(db)
        repo.configure(ORG, expected_version=0, limit_micro_usd=50000, max_inflight=1,
                       enabled=True, actor='offline-fixture', allowances={MODEL: card})
        record = repo.reserve(ORG, MODEL, 'generate_content', 'migration-held-once',
                              {'run_id': 'offline-migration', 'revision': 1, 'stage': 'visual_planning'})
        repo.transition(ORG, record.id, 'dispatch')
        repo.transition(ORG, record.id, 'unknown', reason='OFFLINE_SIMULATED_AMBIGUITY')


def test_upgrade_render_baseline_to_release_head_preserves_waiting_job(migration_database, monkeypatch):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.domain.authorization import OrganizationRole
    from app.infrastructure.database import get_session
    from app.infrastructure.models import RenderJob, RenderWorker
    from app.routers import system

    engine, migrate, *_ = migration_database
    migrate('downgrade', RENDER_BASELINE)
    app = FastAPI()
    app.include_router(system.router)
    can_manage = {"enabled": False}
    app.dependency_overrides[system.require_identity] = lambda: SimpleNamespace(subject="fixture", email=None)
    monkeypatch.setattr(system, "SqlAlchemyOrganizationMembershipRepository", lambda _: SimpleNamespace(
        find_role=lambda subject, org: OrganizationRole.ADMINISTRATOR if can_manage["enabled"] and org == ORG else None,
    ))

    def sessions():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_session] = sessions
    client = TestClient(app)
    readiness = f"/organizations/{ORG}/release-readiness"
    assert client.get(readiness).status_code == 403
    can_manage["enabled"] = True
    old = client.get(readiness)
    assert old.status_code == 503
    assert old.json() == {"status": "schema_mismatch", "release_revisions": [PUBLICATION_POLICY],
                          "database_revisions": [RENDER_BASELINE]}
    worker_id = 'release-migration-fixture'
    job_id = uuid.uuid4()
    snapshot = {"run_snapshot": {"organization_id": str(ORG), "review_revision": 2}, "manifest": {"fixture": True}}
    with Session(engine) as db:
        db.add(RenderWorker(worker_id=worker_id, worker_type="PERSONAL_PC", status="OFFLINE", platform="windows",
                            renderer_version="fixture", ffmpeg_version="fixture", capabilities={}, max_concurrent_jobs=1))
        db.add(RenderJob(id=job_id, run_id="migration-render-fixture", status="WAITING_FOR_WORKER", priority=100,
                         render_spec_version="fixture", render_spec_json=snapshot, render_input_hash="a" * 64,
                         attempt=0, max_attempts=3, idempotency_key="release-migration-fixture", retryable=True))
        db.commit()

    migrate('upgrade', 'head')
    assert revision(engine) == PUBLICATION_POLICY
    current = client.get(readiness)
    assert current.status_code == 200
    assert current.json() == {"status": "ready", "release_revisions": [PUBLICATION_POLICY],
                              "database_revisions": [PUBLICATION_POLICY]}
    schema = inspect(engine)
    assert {*TABLES, 'render_jobs', 'render_workers', 'publication_attempts', 'channel_production_schedules'}.issubset(
        schema.get_table_names(),
    )
    assert 'publication_policy' in {column['name'] for column in schema.get_columns('channel_production_schedules')}
    with Session(engine) as db:
        job = db.get(RenderJob, job_id)
        assert (job.status, job.attempt, job.render_spec_json) == ("WAITING_FOR_WORKER", 0, snapshot)
        assert db.get(RenderWorker, worker_id).status == "OFFLINE"
        assert db.get(Organization, ORG).slug == 'migration-fixture'


def test_channel_schedule_upgrade_and_populated_downgrade_preserve_data(migration_database):
    from app.infrastructure.models import ChannelProductionSchedule

    engine, migrate, *_ = migration_database
    migrate('upgrade', PUBLICATION_POLICY)
    migrate('downgrade', TARGET)
    migrate('upgrade', PUBLICATION_POLICY)
    with Session(engine) as db:
        db.add(ChannelProductionSchedule(
            organization_id=ORG, profile_id='fixture', version=1, timezone='UTC', local_time='09:00',
            editorial_direction='Migration fixture', profile_snapshot={}, updated_by='migration-fixture',
            publication_policy={"version": 1, "enabled": False},
        ))
        db.commit()
    downgrade = migrate('downgrade', CHANNEL_SCHEDULE, success=False)
    assert downgrade.returncode != 0
    assert 'Retain publication policy history' in downgrade.stderr
    with Session(engine) as db:
        schedule = db.get(ChannelProductionSchedule, (ORG, 'fixture'))
        assert schedule.publication_policy == {"version": 1, "enabled": False}
        schedule.publication_policy = null()
        db.commit()
    downgrade = migrate('downgrade', TARGET, success=False)
    assert downgrade.returncode != 0
    assert 'Export and retire configured channel schedules' in downgrade.stderr
    with Session(engine) as db:
        assert db.get(ChannelProductionSchedule, (ORG, 'fixture')).version == 1


def test_empty_upgrade_downgrade_reupgrade_keeps_existing_data(migration_database):
    engine, migrate, _, _, _ = migration_database
    migrate('upgrade', TARGET)
    assert revision(engine) == TARGET
    schema = inspect(engine)
    assert set(TABLES).issubset(schema.get_table_names())
    assert {'ix_provider_spend_org_state'} <= {v['name'] for v in schema.get_indexes(TABLES[1])}
    assert {'uq_provider_spend_call'} <= {v['name'] for v in schema.get_unique_constraints(TABLES[1])}
    assert schema.get_foreign_keys(TABLES[1])[0]['referred_table'] == TABLES[0]
    migrate('downgrade', PREVIOUS)
    assert revision(engine) == PREVIOUS
    assert not set(TABLES).intersection(inspect(engine).get_table_names())
    with Session(engine) as db:
        assert db.get(Organization, ORG).slug == 'migration-fixture'
    migrate('upgrade', TARGET)
    assert revision(engine) == TARGET and snapshot(engine) == {name: [] for name in TABLES}


@pytest.mark.parametrize('populated', ['policy', 'audit', 'unresolved_hold'])
def test_populated_downgrade_refuses_financial_data_loss(migration_database, populated):
    engine, migrate, _, _, _ = migration_database
    migrate('upgrade', TARGET)
    if populated == 'audit':
        with Session(engine) as db:
            db.add(ProviderSpendAudit(organization_id=ORG, actor='offline-fixture', action='fixture', snapshot={}))
            db.commit()
    elif populated == 'policy':
        with engine.begin() as db:
            db.execute(text("INSERT INTO provider_spend_policies (organization_id,provider,version,enabled,limit_micro_usd,max_inflight,model_allowances,updated_by) VALUES (:org,'gemini',1,false,50000,1,'{}','offline-fixture')"), {'org': ORG})
    else:
        seed_hold(engine)
    before = snapshot(engine)
    result = migrate('downgrade', PREVIOUS, success=False)
    assert result.returncode != 0, 'Downgrade destroyed financial data instead of refusing'
    assert 'BUDGET_DOWNGRADE_REQUIRES_EMPTY_TABLES' in result.stderr
    assert revision(engine) == TARGET and snapshot(engine) == before


def test_upgrade_failure_rolls_back_ddl_and_revision(migration_database):
    engine, migrate, _, _, _ = migration_database
    # Force the last create_table to fail, after the first two DDL operations.
    with engine.begin() as db:
        db.execute(text('CREATE TABLE provider_spend_audit (sentinel text PRIMARY KEY)'))
        db.execute(text("INSERT INTO provider_spend_audit VALUES ('keep-existing-drift')"))
    result = migrate('upgrade', TARGET, success=False)
    assert result.returncode != 0
    assert revision(engine) == PREVIOUS
    tables = inspect(engine).get_table_names()
    assert TABLES[0] not in tables and TABLES[1] not in tables
    with engine.connect() as db:
        assert db.execute(text('SELECT sentinel FROM provider_spend_audit')).scalar_one() == 'keep-existing-drift'


def test_downgrade_lock_timeout_keeps_schema_and_revision(migration_database):
    engine, migrate, _, _, _ = migration_database
    migrate('upgrade', TARGET)
    with engine.connect() as reader:
        transaction = reader.begin()
        reader.execute(text('SELECT 1 FROM provider_spend_policies'))
        result = migrate('downgrade', PREVIOUS, success=False)
        assert result.returncode != 0 and 'lock timeout' in result.stderr.lower()
        transaction.rollback()
    assert revision(engine) == TARGET
    assert snapshot(engine) == {name: [] for name in TABLES}


@pytest.mark.parametrize('backup_point', [PREVIOUS, TARGET])
def test_custom_backup_restore_preserves_revision_and_financial_evidence(migration_database, backup_point):
    engine, migrate, schema, parsed, env = migration_database
    started = time.monotonic()
    if backup_point == TARGET:
        migrate('upgrade', TARGET)
        seed_hold(engine)
        before = snapshot(engine)
    else:
        before = {}
    output = BACKEND.parent / '.tools' / ('budget-migration-rehearsal-' + uuid.uuid4().hex)
    output.mkdir()
    archive = output / 'synthetic-budget-snapshot.dump'
    def binary(name):
        value = shutil.which(name) or str(Path('C:/Program Files/PostgreSQL/18/bin') / (name + '.exe'))
        assert Path(value).is_file(), f'{name} must be installed; backup rehearsal cannot be synthetic'
        return value
    client_env = {**env, 'PGHOST': parsed.host, 'PGPORT': str(parsed.port or 5432),
                  'PGDATABASE': parsed.database, 'PGUSER': parsed.username or 'postgres',
                  'PGPASSWORD': parsed.password or '', 'PGCONNECT_TIMEOUT': '5'}
    def native(name, args):
        result = subprocess.run([binary(name), *args], env=client_env, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr
        return result.stdout
    # Each archive and destructive step names only this fixture's UUID schema.
    native('pg_dump', ['--format=custom', '--schema=' + schema, '--no-owner', '--no-acl', '--file=' + str(archive)])
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    listing = native('pg_restore', ['--list', str(archive)])
    expected_tables = (*TABLES, 'alembic_version', 'organizations') if backup_point == TARGET else ('alembic_version', 'organizations')
    assert all(name in listing for name in expected_tables)
    # Simulate loss in this disposable schema only; never restore over a live DB.
    engine.dispose()
    with engine.begin() as db:
        db.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    native('pg_restore', ['--exit-on-error', '--single-transaction', '--no-owner', '--no-acl',
                          '--dbname=' + parsed.database, str(archive)])
    assert revision(engine) == backup_point
    if backup_point == PREVIOUS:
        assert not set(TABLES).intersection(inspect(engine).get_table_names())
        with Session(engine) as db:
            assert db.get(Organization, ORG).slug == 'migration-fixture'
        migrate('upgrade', TARGET)
        assert snapshot(engine) == {name: [] for name in TABLES}
        (output / 'receipt.json').write_text(json.dumps({
            'scope': 'LOCAL_UUID_SCHEMA_SYNTHETIC_DATA_ONLY', 'schema': schema,
            'backup_revision': backup_point, 'archive_sha256': digest,
            'restore_verified': True, 'reupgrade_after_restore_verified': True,
            'elapsed_seconds': round(time.monotonic() - started, 3),
            'production_backup_verified': False, 'gemini_calls': 0,
        }, indent=2) + '\n', encoding='utf-8')
        print('BUDGET_MIGRATION_REHEARSAL=' + str(output))
        return
    assert snapshot(engine) == before
    with Session(engine) as db:
        summary = PostgresSpendRepository(db).summary(ORG)
        assert summary['held_micro_usd'] == 36864 and summary['active_reservations'] == 1
        assert db.get(Organization, ORG).slug == 'migration-fixture'
        with pytest.raises(BudgetGateError, match='BUDGET_ATTEMPT_ALREADY_RECORDED'):
            PostgresSpendRepository(db).reserve(ORG, MODEL, 'generate_content', 'migration-held-once', {})
    # Restored constraints and downgrade gate must still protect the ledger.
    refused = migrate('downgrade', PREVIOUS, success=False)
    assert refused.returncode != 0 and 'BUDGET_DOWNGRADE_REQUIRES_EMPTY_TABLES' in refused.stderr
    assert snapshot(engine) == before
    (output / 'receipt.json').write_text(json.dumps({
        'scope': 'LOCAL_UUID_SCHEMA_SYNTHETIC_DATA_ONLY', 'schema': schema,
        'migration_revision': TARGET, 'archive_sha256': digest,
        'row_counts': {name: len(rows) for name, rows in before.items()},
        'restore_verified': True, 'unknown_hold_preserved_micro_usd': 36864,
        'duplicate_command_refused_after_restore': True, 'populated_downgrade_refused': True,
        'elapsed_seconds': round(time.monotonic() - started, 3),
        'production_backup_verified': False, 'gemini_calls': 0,
    }, indent=2) + '\n', encoding='utf-8')
    print('BUDGET_MIGRATION_REHEARSAL=' + str(output))

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Float, ForeignKey, ForeignKeyConstraint, Index, Integer, String, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Timestamped:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ChannelProductionSchedule(Timestamped, Base):
    """An organization's daily brief schedule for one editorial profile."""

    __tablename__ = "channel_production_schedules"
    __table_args__ = (Index("ix_channel_production_schedule_due", "next_run_at",
                            postgresql_where=text("next_run_at IS NOT NULL")),)

    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True)
    profile_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    local_time: Mapped[str] = mapped_column(String(5), nullable=False)
    editorial_direction: Mapped[str] = mapped_column(Text, nullable=False)
    profile_snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    updated_by: Mapped[str] = mapped_column(String(512), nullable=False)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_slot_date: Mapped[str | None] = mapped_column(String(10))
    last_workflow_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("workflow_runs.id", ondelete="SET NULL"))
    attention_code: Mapped[str | None] = mapped_column(String(64))
    publication_policy: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))


class ProviderSpendPolicy(Timestamped, Base):
    __tablename__ = 'provider_spend_policies'
    __table_args__ = (CheckConstraint('limit_micro_usd >= 0 AND held_micro_usd >= 0 AND estimated_spend_micro_usd >= 0 AND active_reservations >= 0', name='ck_provider_spend_nonnegative'),)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey('organizations.id'), primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    enabled: Mapped[bool] = mapped_column(nullable=False, default=False)
    limit_micro_usd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    held_micro_usd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    estimated_spend_micro_usd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    active_reservations: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_inflight: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    model_allowances: Mapped[dict] = mapped_column(JSONB, nullable=False)
    updated_by: Mapped[str] = mapped_column(String(512), nullable=False)


class ProviderSpendReservation(Timestamped, Base):
    __tablename__ = 'provider_spend_reservations'
    __table_args__ = (
        ForeignKeyConstraint(['organization_id', 'provider'], ['provider_spend_policies.organization_id', 'provider_spend_policies.provider']),
        UniqueConstraint('organization_id', 'call_key', name='uq_provider_spend_call'),
        Index('ix_provider_spend_org_state', 'organization_id', 'state'),
        CheckConstraint('reserved_micro_usd > 0', name='ck_provider_reservation_positive'),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    call_key: Mapped[str] = mapped_column(String(128), nullable=False)
    model_requested: Mapped[str] = mapped_column(String(160), nullable=False)
    operation: Mapped[str] = mapped_column(String(32), nullable=False)
    policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    allowance_snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    reserved_micro_usd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    estimated_micro_usd: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    state: Mapped[str] = mapped_column(String(40), nullable=False, default='RESERVED')
    reason: Mapped[str | None] = mapped_column(String(80), nullable=True)
    execution: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    usage_json: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    reconciled_by: Mapped[str | None] = mapped_column(String(512), nullable=True)
    reconciliation_note: Mapped[str | None] = mapped_column(Text, nullable=True)


class ProviderSpendAudit(Base):
    __tablename__ = 'provider_spend_audit'
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey('organizations.id'), nullable=False, index=True)
    actor: Mapped[str] = mapped_column(String(512), nullable=False)
    action: Mapped[str] = mapped_column(String(48), nullable=False)
    snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class RenderWorker(Timestamped, Base):
    __tablename__ = "render_workers"

    worker_id: Mapped[str] = mapped_column(String(120), primary_key=True)
    worker_type: Mapped[str] = mapped_column(String(48), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="OFFLINE")
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    renderer_version: Mapped[str] = mapped_column(String(80), nullable=False)
    ffmpeg_version: Mapped[str] = mapped_column(String(160), nullable=False)
    capabilities: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    max_concurrent_jobs: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RenderJob(Timestamped, Base):
    __tablename__ = "render_jobs"
    __table_args__ = (UniqueConstraint("idempotency_key", name="uq_render_jobs_idempotency_key"), Index("ix_render_jobs_claimable", "status", "priority", "created_at"))

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="QUEUED")
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    render_spec_version: Mapped[str] = mapped_column(String(48), nullable=False)
    render_spec_json: Mapped[dict] = mapped_column(JSONB, nullable=False)
    render_input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    claimed_by_worker_id: Mapped[str | None] = mapped_column(ForeignKey("render_workers.worker_id"), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    retryable: Mapped[bool] = mapped_column(nullable=False, default=True)
    output_artifact_ref: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)


class AutomationBatch(Timestamped, Base):
    """Durable, organization-scoped request to process multiple VisionFlow JSON documents."""

    __tablename__ = "automation_batches"
    __table_args__ = (
        UniqueConstraint("organization_id", "idempotency_key", name="uq_automation_batches_org_idempotency"),
        Index("ix_automation_batches_org_created", "organization_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="QUEUED")
    approval_policy: Mapped[str] = mapped_column(String(32), nullable=False, default="REVIEW_REQUIRED")
    channel_profile_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    settings: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    requested_by_subject: Mapped[str] = mapped_column(String(512), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)


class AutomationJob(Timestamped, Base):
    """One independently retryable JSON document inside an automation batch."""

    __tablename__ = "automation_jobs"
    __table_args__ = (
        UniqueConstraint("batch_id", "position", name="uq_automation_jobs_batch_position"),
        Index("ix_automation_jobs_batch_state", "batch_id", "state"),
        Index("ix_automation_jobs_run_id", "production_run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    batch_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("automation_batches.id", ondelete="CASCADE"), nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    state: Mapped[str] = mapped_column(String(40), nullable=False, default="QUEUED")
    source_payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    production_run_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    error_code: Mapped[str | None] = mapped_column(String(96), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    thumbnail_urls: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    selected_thumbnail_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    scheduled_publish_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    schedule_platform: Mapped[str | None] = mapped_column(String(64), nullable=True)
    auto_publish_policy: Mapped[str] = mapped_column(String(32), nullable=False, default="MANUAL")


class Organization(Timestamped, Base):
    __tablename__ = "organizations"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(String(80), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)


class VoiceSettings(Timestamped, Base):
    __tablename__ = 'voice_settings'
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey('organizations.id', ondelete='CASCADE'), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    config: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)


class VoiceLabSample(Timestamped, Base):
    __tablename__ = 'voice_lab_samples'
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey('organizations.id', ondelete='CASCADE'), nullable=False, index=True)
    state: Mapped[str] = mapped_column(String(20), nullable=False, default='QUEUED')
    request: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    result: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)


class User(Timestamped, Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    identity_subject: Mapped[str] = mapped_column(String(512), nullable=False, unique=True)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(160), nullable=True)


class AuthUser(Timestamped, Base):
    """Local credential record, deliberately separate from the domain principal."""

    __tablename__ = "auth_users"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    email: Mapped[str] = mapped_column(String(320), nullable=False, unique=True)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    password_changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    is_active: Mapped[bool] = mapped_column(nullable=False, default=True, server_default="true")


class AuthSession(Timestamped, Base):
    __tablename__ = "auth_sessions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    auth_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("auth_users.id", ondelete="CASCADE"), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoke_reason: Mapped[str | None] = mapped_column(String(96), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)


class AuthRefreshToken(Base):
    __tablename__ = "auth_refresh_tokens"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("auth_sessions.id", ondelete="CASCADE"), nullable=False
    )
    token_digest: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    replaced_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("auth_refresh_tokens.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AuthAuditEvent(Base):
    __tablename__ = "auth_audit_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    auth_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("auth_users.id", ondelete="SET NULL"), nullable=True
    )
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    outcome: Mapped[str] = mapped_column(String(24), nullable=False)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    metadata_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class OrganizationMembership(Timestamped, Base):
    __tablename__ = "organization_memberships"
    __table_args__ = (UniqueConstraint("organization_id", "user_id", name="uq_organization_membership"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)


class VideoProject(Timestamped, Base):
    __tablename__ = "video_projects"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=False)
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    brief: Mapped[str] = mapped_column(Text, nullable=False)
    format_profile: Mapped[str] = mapped_column(String(64), nullable=False, default="short_vertical")
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="Asia/Bangkok")


class PublisherConnection(Timestamped, Base):
    """Organization-owned OAuth connection; refresh credentials are encrypted."""

    __tablename__ = "publisher_connections"
    __table_args__ = (UniqueConstraint("organization_id", "provider", "provider_account_id", name="uq_publisher_connection_account"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_account_id: Mapped[str] = mapped_column(String(256), nullable=False)
    display_name: Mapped[str] = mapped_column(String(256), nullable=False)
    encrypted_refresh_token: Mapped[str] = mapped_column(Text, nullable=False)
    scopes: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    connected_by_subject: Mapped[str] = mapped_column(String(512), nullable=False)


class ProviderCredential(Timestamped, Base):
    """Organization-owned encrypted provider key; plaintext never leaves the write boundary."""

    __tablename__ = "provider_credentials"
    __table_args__ = (
        UniqueConstraint("organization_id", "provider", "label", name="uq_provider_credential_label"),
        Index("ix_provider_credentials_resolution", "organization_id", "provider", "status", "priority"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    label: Mapped[str] = mapped_column(String(120), nullable=False)
    secret_ciphertext: Mapped[str] = mapped_column(Text, nullable=False)
    secret_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    priority: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="active")
    capabilities: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_by_subject: Mapped[str] = mapped_column(String(512), nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_failure_code: Mapped[str | None] = mapped_column(String(96), nullable=True)


class ProviderCredentialAuditEvent(Base):
    __tablename__ = "provider_credential_audit_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    credential_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("provider_credentials.id", ondelete="SET NULL"), nullable=True)
    actor_subject: Mapped[str] = mapped_column(String(512), nullable=False)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    outcome: Mapped[str] = mapped_column(String(24), nullable=False)
    metadata_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class PublisherOAuthAttempt(Base):
    __tablename__ = "publisher_oauth_attempts"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    state_digest: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    requested_by_subject: Mapped[str] = mapped_column(String(512), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class PublicationAttempt(Timestamped, Base):
    """Append-only operator retry record; never reopens a failed workflow."""
    __tablename__ = "publication_attempts"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workflow_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workflow_runs.id", ondelete="CASCADE"), nullable=False)
    publisher_connection_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("publisher_connections.id", ondelete="RESTRICT"), nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="requested")
    requested_by_subject: Mapped[str] = mapped_column(String(512), nullable=False)
    failure_code: Mapped[str | None] = mapped_column(String(96), nullable=True)
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    external_video_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    external_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    __table_args__ = (
        UniqueConstraint("workflow_run_id", "attempt_number", name="uq_publication_attempt_number"),
        Index(
            "uq_publication_attempts_one_active",
            "workflow_run_id",
            unique=True,
            postgresql_where=text("state IN ('requested', 'claimed', 'uploading')"),
        ),
    )


class WorkflowRun(Timestamped, Base):
    __tablename__ = "workflow_runs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("video_projects.id", ondelete="CASCADE"), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    prompt_manifest: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    input_payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    failure_code: Mapped[str | None] = mapped_column(String(96), nullable=True)
    failure_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Added by migration 0008. Nullable: existing runs have no mapping yet.
    # Unique constraint enforces 1-to-1 mapping with legacy MySQL job IDs.
    legacy_job_id: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)


class WorkflowStep(Timestamped, Base):
    __tablename__ = "workflow_steps"
    __table_args__ = (UniqueConstraint("workflow_run_id", "step_key", name="uq_workflow_step_key"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workflow_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workflow_runs.id", ondelete="CASCADE"), nullable=False)
    step_key: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    input_payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    output_payload: Mapped[dict | None] = mapped_column(JSONB, nullable=True)


class CreativeDocument(Timestamped, Base):
    """Mutable creative workspace; versions are the auditable render inputs."""

    __tablename__ = "creative_documents"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workflow_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workflow_runs.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    active_version_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)


class CreativeDocumentVersion(Base):
    __tablename__ = "creative_document_versions"
    __table_args__ = (UniqueConstraint("creative_document_id", "version", name="uq_creative_document_version"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    creative_document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("creative_documents.id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False, default="draft")
    script: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(24), nullable=False, default="operator")
    created_by_subject: Mapped[str] = mapped_column(String(512), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CreativeScene(Timestamped, Base):
    __tablename__ = "creative_scenes"
    __table_args__ = (UniqueConstraint("creative_document_version_id", "position", name="uq_creative_scene_position"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    creative_document_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("creative_document_versions.id", ondelete="CASCADE"), nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    narration: Mapped[str] = mapped_column(Text, nullable=False)
    visual_prompt: Mapped[str] = mapped_column(Text, nullable=False)
    duration_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    transition: Mapped[str] = mapped_column(Text, nullable=False, default="cut")
    caption: Mapped[str | None] = mapped_column(Text, nullable=True)


class CompositionDocument(Timestamped, Base):
    """Timeline workspace associated with one workflow run."""

    __tablename__ = "composition_documents"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workflow_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workflow_runs.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    active_version_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)


class CompositionVersion(Base):
    __tablename__ = "composition_versions"
    __table_args__ = (UniqueConstraint("composition_document_id", "revision", name="uq_composition_revision"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    composition_document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("composition_documents.id", ondelete="CASCADE"), nullable=False
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False, default="draft")
    aspect_ratio: Mapped[str] = mapped_column(String(24), nullable=False, default="9:16")
    canvas_config: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_by_subject: Mapped[str] = mapped_column(String(512), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CompositionTrack(Base):
    __tablename__ = "composition_tracks"
    __table_args__ = (UniqueConstraint("composition_version_id", "position", name="uq_composition_track_position"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    composition_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("composition_versions.id", ondelete="CASCADE"), nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    track_type: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    muted: Mapped[bool] = mapped_column(nullable=False, default=False)
    locked: Mapped[bool] = mapped_column(nullable=False, default=False)


class CompositionClip(Base):
    __tablename__ = "composition_clips"
    __table_args__ = (UniqueConstraint("composition_track_id", "position", name="uq_composition_clip_position"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    composition_track_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("composition_tracks.id", ondelete="CASCADE"), nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    source_type: Mapped[str] = mapped_column(String(32), nullable=False)
    source_ref: Mapped[str] = mapped_column(String(1024), nullable=False)
    timeline_start_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    trim_in_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    transform: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)


class CompositionEffectInstance(Base):
    __tablename__ = "composition_effect_instances"
    __table_args__ = (UniqueConstraint("composition_clip_id", "position", name="uq_composition_effect_position"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    composition_clip_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("composition_clips.id", ondelete="CASCADE"), nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    effect_key: Mapped[str] = mapped_column(String(120), nullable=False)
    config: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)


class CompositionKeyframe(Base):
    __tablename__ = "composition_keyframes"
    __table_args__ = (UniqueConstraint("composition_clip_id", "property_key", "time_ms", name="uq_composition_keyframe"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    composition_clip_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("composition_clips.id", ondelete="CASCADE"), nullable=False
    )
    property_key: Mapped[str] = mapped_column(String(96), nullable=False)
    time_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    value: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    easing: Mapped[str] = mapped_column(String(48), nullable=False, default="linear")


class PromptTemplate(Timestamped, Base):
    __tablename__ = "prompt_templates"
    __table_args__ = (UniqueConstraint("organization_id", "prompt_key", name="uq_prompt_template_key"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    prompt_key: Mapped[str] = mapped_column(String(100), nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    production_version: Mapped[int | None] = mapped_column(Integer, nullable=True)


class PromptVersion(Base):
    __tablename__ = "prompt_versions"
    __table_args__ = (UniqueConstraint("prompt_template_id", "version", name="uq_prompt_version"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    prompt_template_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("prompt_templates.id", ondelete="CASCADE"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    config: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    change_note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class PromptAuditEvent(Base):
    __tablename__ = "prompt_audit_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    prompt_template_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("prompt_templates.id", ondelete="CASCADE"), nullable=False
    )
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_subject: Mapped[str] = mapped_column(String(512), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class MediaAsset(Timestamped, Base):
    __tablename__ = "media_assets"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=False)
    workflow_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("workflow_runs.id", ondelete="SET NULL"), nullable=True)
    object_key: Mapped[str] = mapped_column(String(1024), nullable=False, unique=True)
    media_kind: Mapped[str] = mapped_column(String(48), nullable=False)
    content_type: Mapped[str] = mapped_column(String(128), nullable=False)
    byte_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    checksum_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    metadata_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)


class PublishApproval(Timestamped, Base):
    __tablename__ = "publish_approvals"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workflow_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workflow_runs.id", ondelete="CASCADE"), nullable=False, unique=True)
    export_asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("media_assets.id", ondelete="RESTRICT"), nullable=False)
    decision: Mapped[str] = mapped_column(String(24), nullable=False)
    reviewer_subject: Mapped[str] = mapped_column(String(255), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


class OutboxEvent(Base):
    __tablename__ = "outbox_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    aggregate_type: Mapped[str] = mapped_column(String(64), nullable=False)
    aggregate_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    event_type: Mapped[str] = mapped_column(String(160), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CommandReceipt(Base):
    __tablename__ = "command_receipts"
    __table_args__ = (
        Index("ix_command_receipts_org_workflow", "organization_id", "workflow_run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    operation_type: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    workflow_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workflow_runs.id", ondelete="CASCADE"), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    result_payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class WorkflowAuditEvent(Base):
    __tablename__ = "workflow_audit_events"
    __table_args__ = (
        Index("ix_workflow_audit_events_org_workflow_time", "organization_id", "workflow_run_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    workflow_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workflow_runs.id", ondelete="CASCADE"), nullable=False
    )
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_subject: Mapped[str] = mapped_column(String(512), nullable=False)
    target_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("creative_document_versions.id", ondelete="SET NULL"), nullable=True
    )
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CreativeSession(Timestamped, Base):
    __tablename__ = "creative_sessions"
    __table_args__ = (
        UniqueConstraint("workflow_run_id", name="uq_creative_session_workflow_run"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    workflow_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("workflow_runs.id", ondelete="SET NULL"), nullable=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    creation_spec: Mapped[dict] = mapped_column(JSONB, nullable=False)


class CreativeMessage(Base):
    __tablename__ = "creative_messages"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("creative_sessions.id", ondelete="CASCADE"), nullable=False)
    actor: Mapped[str] = mapped_column(String(32), nullable=False)  # "user" | "assistant"
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CreativeProposal(Base):
    __tablename__ = "creative_proposals"
    __table_args__ = (
        UniqueConstraint("session_id", "version", name="uq_creative_proposals_version"),
        Index("uq_accepted_proposal_per_session", "session_id", unique=True, postgresql_where=text("state = 'accepted'")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("creative_sessions.id", ondelete="CASCADE"), nullable=False)
    message_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("creative_messages.id", ondelete="CASCADE"), nullable=False)
    parent_proposal_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("creative_proposals.id", ondelete="SET NULL"), nullable=True)
    state: Mapped[str] = mapped_column(String(24), nullable=False, default="proposed")  # "proposed" | "accepted" | "superseded"
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    brief: Mapped[str] = mapped_column(Text, nullable=False)
    script: Mapped[str] = mapped_column(Text, nullable=False)
    scenes: Mapped[list[dict]] = mapped_column(JSONB, nullable=False, default=list)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    generation_manifest: Mapped[dict] = mapped_column(JSONB, nullable=False)


class CreativeTurn(Timestamped, Base):
    __tablename__ = "creative_turns"
    __table_args__ = (
        UniqueConstraint("session_id", "idempotency_key", name="uq_creative_turns_session_idempotency"),
        Index("uq_active_generating_turn", "session_id", unique=True, postgresql_where=text("status = 'generating'")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("creative_sessions.id", ondelete="CASCADE"), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="generating")  # "generating" | "completed" | "failed"
    lease_token: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    lease_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expected_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    user_message_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("creative_messages.id", ondelete="CASCADE"), nullable=False)
    assistant_message_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("creative_messages.id", ondelete="SET NULL"), nullable=True)
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("creative_proposals.id", ondelete="SET NULL"), nullable=True)
    generation_attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    failure_code: Mapped[str | None] = mapped_column(String(96), nullable=True)


class CreativeCommandReceipt(Base):
    __tablename__ = "creative_command_receipts"
    __table_args__ = (
        UniqueConstraint("organization_id", "operation_type", "idempotency_key", name="uq_creative_command_receipts_key"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    session_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("creative_sessions.id", ondelete="CASCADE"), nullable=True)
    operation_type: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    result_payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class ChannelLearningMetric(Timestamped, Base):
    """Stores performance metrics and AI-deduced winning formula for automated self-improvement."""
    __tablename__ = "channel_learning_metrics"
    __table_args__ = (
        Index("ix_channel_learnings_org_handle", "organization_id", "channel_handle"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    channel_handle: Mapped[str] = mapped_column(String(120), nullable=False)
    publication_attempt_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("publication_attempts.id", ondelete="SET NULL"), nullable=True)
    
    views_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    completion_rate: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default=text("0"))
    likes_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    shares_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    average_watch_time_sec: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default=text("0"))
    
    video_metadata_snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    ai_winning_formula: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))

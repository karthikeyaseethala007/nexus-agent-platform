"""
Nexus Agent Platform: Database Schema Migrations and Role Provisioning.
Phase 3A.3.4 Security Implementation.

Provides:
- Dedicated schema migration execution using migration credentials (nexus_admin) exclusively.
- Role provisioning WITHOUT embedded literal passwords or reusable credentials.
  (Credentials are provisioned out-of-band via role_provisioning.py / secret manager.)
- DDL definitions for all 9 tenant tables and the immutable maintenance audit log.
- Unconditional ENABLE and FORCE Row-Level Security (RLS) enforcement.
- Strict least-privilege DML permissions and explicit DDL/TRUNCATE/credential revocations.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

try:
    import psycopg
except ImportError:
    psycopg = None  # type: ignore

from src.core.db_config import DatabaseMigrationError, redact_db_url

logger = logging.getLogger("nexus.schema_migrations")

MIGRATION_DDL_SQL = """
-- ---------------------------------------------------------------------------
-- 1. Provision Dedicated Roles (Least-Privilege Identities, NO Static Passwords)
-- ---------------------------------------------------------------------------
-- Credentials MUST be bound out-of-band via protected environment injection
-- or secret manager (see src/core/role_provisioning.py).
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'nexus_app') THEN
        CREATE ROLE nexus_app WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
    ELSE
        ALTER ROLE nexus_app WITH NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'nexus_maintenance') THEN
        CREATE ROLE nexus_maintenance WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
    ELSE
        ALTER ROLE nexus_maintenance WITH NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
    END IF;
END $$;

-- ---------------------------------------------------------------------------
-- 2. Model Manager Tables
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS model_tenant_keys (
    tenant_id VARCHAR(64) PRIMARY KEY,
    wrapped_dek TEXT NOT NULL,
    kek_version VARCHAR(32) NOT NULL DEFAULT 'v1',
    created_at DOUBLE PRECISION NOT NULL,
    rotated_at DOUBLE PRECISION
);

CREATE TABLE IF NOT EXISTS model_tenant_credentials (
    tenant_id VARCHAR(64) NOT NULL,
    provider VARCHAR(32) NOT NULL,
    encrypted_key TEXT NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (tenant_id, provider)
);

CREATE TABLE IF NOT EXISTS model_tool_executions (
    tenant_id VARCHAR(64) NOT NULL,
    tool_execution_id VARCHAR(128) NOT NULL,
    tool_name VARCHAR(64) NOT NULL,
    arguments_hash VARCHAR(64) NOT NULL,
    status VARCHAR(32) NOT NULL, -- 'PENDING_APPROVAL', 'PENDING', 'EXECUTING', 'COMMITTED', 'FAILED', 'UNKNOWN', 'REJECTED', 'CANCELLED', 'EXPIRED'
    reconciliation_required BOOLEAN NOT NULL DEFAULT FALSE,
    result_payload JSONB,
    error_details TEXT,
    requires_human_approval BOOLEAN NOT NULL DEFAULT FALSE,
    approved_by VARCHAR(64),
    approved_at DOUBLE PRECISION,
    approval_expires_at DOUBLE PRECISION,
    requested_by VARCHAR(64),
    rejection_reason TEXT,
    approval_token_jti VARCHAR(128),
    execution_nonce VARCHAR(64),
    reconciled_by VARCHAR(64),
    reconciled_at DOUBLE PRECISION,
    reconciliation_notes TEXT,
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    heartbeat_at DOUBLE PRECISION NOT NULL,
    executed_at DOUBLE PRECISION DEFAULT 0,
    PRIMARY KEY (tenant_id, tool_execution_id)
);

CREATE TABLE IF NOT EXISTS model_usage_ledger (
    id SERIAL PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL,
    model_id VARCHAR(128) NOT NULL,
    provider VARCHAR(32) NOT NULL,
    agent_id VARCHAR(64),
    credential_mode VARCHAR(16),
    request_id VARCHAR(128),
    prompt_tokens INT NOT NULL,
    cached_tokens INT NOT NULL,
    completion_tokens INT NOT NULL,
    total_tokens INT NOT NULL,
    cost_usd DOUBLE PRECISION NOT NULL,
    created_at DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS control_agents (
    tenant_id VARCHAR(64) NOT NULL,
    agent_id VARCHAR(64) NOT NULL,
    name VARCHAR(128) NOT NULL,
    system_prompt TEXT NOT NULL,
    model_id VARCHAR(128) NOT NULL,
    credential_mode VARCHAR(16) NOT NULL DEFAULT 'CENTRAL',
    voice_config JSONB NOT NULL DEFAULT '{}'::jsonb,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    revoked BOOLEAN NOT NULL DEFAULT FALSE,
    revoked_at DOUBLE PRECISION,
    revocation_reason TEXT,
    version BIGINT NOT NULL DEFAULT 1,
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (tenant_id, agent_id)
);

CREATE TABLE IF NOT EXISTS control_agent_audit_events (
    audit_id BIGSERIAL PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL,
    agent_id VARCHAR(64) NOT NULL,
    actor_id VARCHAR(128) NOT NULL,
    operation VARCHAR(64) NOT NULL,
    version BIGINT NOT NULL DEFAULT 1,
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_control_agent_audit_tenant
    ON control_agent_audit_events (tenant_id, agent_id, created_at DESC);

CREATE TABLE IF NOT EXISTS runtime_workers (
    worker_id VARCHAR(128) PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL,
    runtime_instance_id VARCHAR(128) NOT NULL,
    lifecycle_state VARCHAR(32) NOT NULL DEFAULT 'HEALTHY',
    capabilities JSONB NOT NULL DEFAULT '[]'::jsonb,
    max_capacity INT NOT NULL DEFAULT 10,
    active_sessions INT NOT NULL DEFAULT 0,
    version BIGINT NOT NULL DEFAULT 1,
    last_heartbeat_at DOUBLE PRECISION NOT NULL,
    lease_expires_at DOUBLE PRECISION NOT NULL,
    registered_at DOUBLE PRECISION NOT NULL,
    shutdown_at DOUBLE PRECISION,
    updated_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_runtime_workers_tenant_state
    ON runtime_workers (tenant_id, lifecycle_state, lease_expires_at);

CREATE TABLE IF NOT EXISTS runtime_worker_audit_events (
    audit_id BIGSERIAL PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL,
    worker_id VARCHAR(128) NOT NULL,
    runtime_instance_id VARCHAR(128) NOT NULL,
    actor_id VARCHAR(128) NOT NULL,
    operation VARCHAR(64) NOT NULL,
    version BIGINT NOT NULL DEFAULT 1,
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_runtime_worker_audit_tenant
    ON runtime_worker_audit_events (tenant_id, worker_id, created_at DESC);

CREATE TABLE IF NOT EXISTS voice_session_turns (
    turn_id BIGSERIAL PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL,
    agent_id VARCHAR(64) NOT NULL,
    session_id VARCHAR(256) NOT NULL,
    idempotency_key VARCHAR(256) NOT NULL,
    seq_no INT NOT NULL,
    role VARCHAR(32) NOT NULL,
    content TEXT NOT NULL,
    tool_execution_id VARCHAR(128),
    tool_result JSONB,
    created_at DOUBLE PRECISION NOT NULL,
    UNIQUE (tenant_id, session_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_voice_session_turns_lookup
    ON voice_session_turns (tenant_id, session_id, seq_no, turn_id);

CREATE TABLE IF NOT EXISTS voice_session_events (
    event_id BIGSERIAL PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL,
    agent_id VARCHAR(64) NOT NULL,
    session_id VARCHAR(256) NOT NULL,
    idempotency_key VARCHAR(256) NOT NULL,
    event_type VARCHAR(64) NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at DOUBLE PRECISION NOT NULL,
    UNIQUE (tenant_id, session_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_voice_session_events_lookup
    ON voice_session_events (tenant_id, session_id, event_id);

CREATE TABLE IF NOT EXISTS agent_session_ownership (
    session_id VARCHAR(256) PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL,
    agent_id VARCHAR(128) NOT NULL,
    worker_id VARCHAR(128) NOT NULL,
    lifecycle_state VARCHAR(32) NOT NULL DEFAULT 'RESERVED',
    fencing_generation BIGINT NOT NULL DEFAULT 1,
    lease_expires_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    last_heartbeat_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    reclaimed_at DOUBLE PRECISION,
    reclaimed_by VARCHAR(128),
    dispatch_state VARCHAR(32) NOT NULL DEFAULT 'NONE',
    dispatch_id VARCHAR(128),
    cleanup_state VARCHAR(32) NOT NULL DEFAULT 'NONE',
    cleanup_room VARCHAR(256),
    cleanup_owner VARCHAR(128),
    cleanup_lease_expires_at DOUBLE PRECISION,
    cleanup_attempts INT NOT NULL DEFAULT 0,
    cleanup_next_retry_at DOUBLE PRECISION,
    cleanup_last_error TEXT,
    termination_reason TEXT,
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    terminated_at DOUBLE PRECISION
);

CREATE INDEX IF NOT EXISTS idx_agent_session_ownership_tenant
    ON agent_session_ownership (tenant_id, agent_id, lifecycle_state);

CREATE TABLE IF NOT EXISTS control_model_configs (
    tenant_id VARCHAR(64) NOT NULL,
    model_id VARCHAR(128) NOT NULL,
    credential_mode VARCHAR(16) NOT NULL DEFAULT 'CENTRAL',
    fallback_models JSONB NOT NULL DEFAULT '[]'::jsonb,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (tenant_id, model_id)
);

CREATE TABLE IF NOT EXISTS nexus_kek_versions (
    kek_version VARCHAR(32) PRIMARY KEY,
    kms_provider VARCHAR(32) NOT NULL,
    kms_key_id TEXT NOT NULL,
    kms_key_version TEXT,
    wrapped_kek_b64 TEXT NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'ACTIVE',
    created_at DOUBLE PRECISION NOT NULL,
    rotated_at DOUBLE PRECISION
);

CREATE TABLE IF NOT EXISTS nexus_kek_rotation_jobs (
    job_id VARCHAR(64) PRIMARY KEY,
    old_kek_version VARCHAR(32) NOT NULL,
    new_kek_version VARCHAR(32) NOT NULL,
    status VARCHAR(16) NOT NULL,
    total_tenants INT NOT NULL DEFAULT 0,
    processed_tenants INT NOT NULL DEFAULT 0,
    last_tenant_id VARCHAR(64),
    error_message TEXT,
    started_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    completed_at DOUBLE PRECISION
);

-- Upgrades for model_tool_executions approval, fencing, and reconciliation columns
DO $$
BEGIN
    ALTER TABLE model_tenant_keys ADD COLUMN IF NOT EXISTS kek_version VARCHAR(32) NOT NULL DEFAULT 'v1';
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS executed_at DOUBLE PRECISION DEFAULT 0;
    ALTER TABLE model_tool_executions ALTER COLUMN executed_at DROP NOT NULL;
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS reconciliation_required BOOLEAN NOT NULL DEFAULT FALSE;
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS error_details TEXT;
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS requires_human_approval BOOLEAN NOT NULL DEFAULT FALSE;
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS approved_by VARCHAR(64);
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS approved_at DOUBLE PRECISION;
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS approval_expires_at DOUBLE PRECISION;
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS requested_by VARCHAR(64);
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS rejection_reason TEXT;
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS approval_token_jti VARCHAR(128);
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS execution_nonce VARCHAR(64);
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS reconciled_by VARCHAR(64);
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS reconciled_at DOUBLE PRECISION;
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS reconciliation_notes TEXT;
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS created_at DOUBLE PRECISION DEFAULT 0;
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS updated_at DOUBLE PRECISION DEFAULT 0;
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS heartbeat_at DOUBLE PRECISION DEFAULT 0;
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS encrypted_arguments TEXT;
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS session_id VARCHAR(256);
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS agent_id VARCHAR(128);
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS continuation_requested_by VARCHAR(256);
    ALTER TABLE model_usage_ledger ADD COLUMN IF NOT EXISTS agent_id VARCHAR(64);
    ALTER TABLE model_usage_ledger ADD COLUMN IF NOT EXISTS credential_mode VARCHAR(16);
    ALTER TABLE model_usage_ledger ADD COLUMN IF NOT EXISTS request_id VARCHAR(128);
EXCEPTION
    WHEN duplicate_column OR undefined_column THEN NULL;
END $$;

CREATE INDEX IF NOT EXISTS idx_model_usage_tenant ON model_usage_ledger(tenant_id, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_model_usage_request_id
    ON model_usage_ledger(tenant_id, request_id)
    WHERE request_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_model_tool_exec_status ON model_tool_executions(tenant_id, status);
CREATE INDEX IF NOT EXISTS idx_model_tool_heartbeat ON model_tool_executions(status, heartbeat_at);
CREATE INDEX IF NOT EXISTS idx_model_tool_reconcile ON model_tool_executions(tenant_id, reconciliation_required);
CREATE INDEX IF NOT EXISTS idx_model_tool_approval ON model_tool_executions(tenant_id, requires_human_approval, status);
CREATE INDEX IF NOT EXISTS idx_model_tool_session ON model_tool_executions(tenant_id, session_id, status);

-- ---------------------------------------------------------------------------
-- 3. Telephony Tables
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS telephony_call_sessions (
    tenant_id VARCHAR(64) NOT NULL,
    call_sid VARCHAR(128) NOT NULL,
    carrier VARCHAR(32) NOT NULL,
    direction VARCHAR(16) NOT NULL,
    from_number VARCHAR(32) NOT NULL,
    to_number VARCHAR(32) NOT NULL,
    status VARCHAR(32) NOT NULL,
    agent_id VARCHAR(64) NOT NULL,
    started_at DOUBLE PRECISION NOT NULL,
    ended_at DOUBLE PRECISION,
    recording_url TEXT,
    media_stream_id VARCHAR(128),
    sip_target_uri TEXT,
    custom_metadata JSONB,
    conversation_history JSONB NOT NULL DEFAULT '[]'::jsonb,
    recording_consent_state VARCHAR(32) NOT NULL DEFAULT 'UNKNOWN',
    consent_provenance VARCHAR(64),
    recording_suppressed BOOLEAN NOT NULL DEFAULT FALSE,
    retention_expires_at DOUBLE PRECISION,
    erasure_requested_at DOUBLE PRECISION,
    PRIMARY KEY (tenant_id, call_sid)
);

CREATE TABLE IF NOT EXISTS telephony_outbound_opt_outs (
    tenant_id VARCHAR(64) NOT NULL,
    recipient_number VARCHAR(32) NOT NULL,
    reason TEXT,
    recorded_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (tenant_id, recipient_number)
);

CREATE TABLE IF NOT EXISTS telephony_idempotency_records (
    tenant_id VARCHAR(64) NOT NULL,
    idempotency_key VARCHAR(128) NOT NULL,
    carrier VARCHAR(32) NOT NULL,
    to_number VARCHAR(32) NOT NULL,
    status VARCHAR(32) NOT NULL,
    carrier_call_sid VARCHAR(128),
    created_at DOUBLE PRECISION NOT NULL,
    reconciled BOOLEAN NOT NULL DEFAULT FALSE,
    reconciliation_notes TEXT,
    PRIMARY KEY (tenant_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS telephony_recipient_locks (
    tenant_id VARCHAR(64) NOT NULL,
    recipient_number VARCHAR(32) NOT NULL,
    idempotency_key VARCHAR(128) NOT NULL,
    acquired_at DOUBLE PRECISION NOT NULL,
    expires_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (tenant_id, recipient_number)
);

CREATE TABLE IF NOT EXISTS telephony_webhook_events (
    tenant_id VARCHAR(64) NOT NULL,
    event_id VARCHAR(128) NOT NULL,
    carrier VARCHAR(32) NOT NULL,
    payload_hash VARCHAR(64) NOT NULL,
    received_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (tenant_id, event_id)
);

CREATE TABLE IF NOT EXISTS telephony_stream_reservations (
    tenant_id VARCHAR(64) NOT NULL,
    carrier VARCHAR(32) NOT NULL,
    call_sid VARCHAR(128) NOT NULL,
    reservation_id VARCHAR(128) NOT NULL,
    owner_id VARCHAR(128) NOT NULL,
    fencing_generation BIGINT NOT NULL DEFAULT 1,
    livekit_room VARCHAR(128),
    participant_identity VARCHAR(128),
    takeover_state VARCHAR(32) NOT NULL DEFAULT 'ACTIVE_NEW',
    prev_owner_id VARCHAR(128),
    prev_fencing_generation BIGINT,
    prev_participant_identity VARCHAR(128),
    prev_livekit_room VARCHAR(128),
    pending_eviction_identities TEXT NOT NULL DEFAULT '[]',
    eviction_requested_at DOUBLE PRECISION,
    eviction_confirmed_at DOUBLE PRECISION,
    eviction_attempts INTEGER NOT NULL DEFAULT 0,
    eviction_last_error TEXT,
    state VARCHAR(32) NOT NULL DEFAULT 'ACTIVE',
    created_at DOUBLE PRECISION NOT NULL,
    lease_expires_at DOUBLE PRECISION NOT NULL,
    last_heartbeat_at DOUBLE PRECISION NOT NULL,
    released_at DOUBLE PRECISION,
    PRIMARY KEY (tenant_id, carrier, call_sid)
);

ALTER TABLE telephony_stream_reservations
    ADD COLUMN IF NOT EXISTS fencing_generation BIGINT NOT NULL DEFAULT 1;
ALTER TABLE telephony_stream_reservations
    ADD COLUMN IF NOT EXISTS livekit_room VARCHAR(128);
ALTER TABLE telephony_stream_reservations
    ADD COLUMN IF NOT EXISTS participant_identity VARCHAR(128);
ALTER TABLE telephony_stream_reservations
    ADD COLUMN IF NOT EXISTS takeover_state VARCHAR(64) NOT NULL DEFAULT 'ACTIVE_NEW';
ALTER TABLE telephony_stream_reservations
    ADD COLUMN IF NOT EXISTS prev_owner_id VARCHAR(128);
ALTER TABLE telephony_stream_reservations
    ADD COLUMN IF NOT EXISTS prev_fencing_generation BIGINT;
ALTER TABLE telephony_stream_reservations
    ADD COLUMN IF NOT EXISTS prev_participant_identity VARCHAR(128);
ALTER TABLE telephony_stream_reservations
    ADD COLUMN IF NOT EXISTS prev_livekit_room VARCHAR(128);
ALTER TABLE telephony_stream_reservations
    ADD COLUMN IF NOT EXISTS pending_eviction_identities TEXT NOT NULL DEFAULT '[]';
ALTER TABLE telephony_stream_reservations
    ADD COLUMN IF NOT EXISTS eviction_requested_at DOUBLE PRECISION;
ALTER TABLE telephony_stream_reservations
    ADD COLUMN IF NOT EXISTS eviction_confirmed_at DOUBLE PRECISION;
ALTER TABLE telephony_stream_reservations
    ADD COLUMN IF NOT EXISTS eviction_attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE telephony_stream_reservations
    ADD COLUMN IF NOT EXISTS eviction_last_error TEXT;

CREATE INDEX IF NOT EXISTS idx_stream_res_expiry
    ON telephony_stream_reservations (state, lease_expires_at);

CREATE TABLE IF NOT EXISTS carrier_edge_sessions (
    tenant_id VARCHAR(64) NOT NULL,
    carrier VARCHAR(32) NOT NULL,
    call_sid VARCHAR(128) NOT NULL,
    edge_session_id VARCHAR(128) NOT NULL,
    edge_node_id VARCHAR(128) NOT NULL,
    owner_worker_id VARCHAR(128) NOT NULL,
    fencing_generation BIGINT NOT NULL DEFAULT 1,
    state VARCHAR(32) NOT NULL DEFAULT 'ACTIVE',
    takeover_state VARCHAR(64) NOT NULL DEFAULT 'EDGE_NEW_SESSION_RESERVED',
    socket_open BOOLEAN NOT NULL DEFAULT TRUE,
    socket_closed_at DOUBLE PRECISION,
    created_at DOUBLE PRECISION NOT NULL,
    lease_expires_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    revoked_at DOUBLE PRECISION,
    revoked_reason TEXT,
    prev_edge_session_id VARCHAR(128),
    prev_edge_node_id VARCHAR(128),
    prev_fencing_generation BIGINT,
    pending_revocations TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (tenant_id, carrier, call_sid)
);

CREATE TABLE IF NOT EXISTS carrier_edge_authorizations (
    tenant_id VARCHAR(64) NOT NULL,
    nonce VARCHAR(128) NOT NULL,
    edge_session_id VARCHAR(128) NOT NULL,
    carrier VARCHAR(32) NOT NULL,
    call_sid VARCHAR(128) NOT NULL,
    fencing_generation BIGINT NOT NULL,
    worker_id VARCHAR(128) NOT NULL,
    issued_at DOUBLE PRECISION NOT NULL,
    expires_at DOUBLE PRECISION NOT NULL,
    consumed_at DOUBLE PRECISION,
    revoked_at DOUBLE PRECISION,
    PRIMARY KEY (tenant_id, nonce)
);

CREATE TABLE IF NOT EXISTS carrier_edge_audit_events (
    audit_id SERIAL PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL,
    carrier VARCHAR(32) NOT NULL,
    call_sid VARCHAR(128) NOT NULL,
    edge_session_id VARCHAR(128),
    fencing_generation BIGINT,
    event_type VARCHAR(64) NOT NULL,
    detail TEXT,
    created_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_edge_audit_lookup
    ON carrier_edge_audit_events (tenant_id, carrier, call_sid, created_at);

DO $$
BEGIN
    ALTER TABLE telephony_stream_reservations ALTER COLUMN takeover_state TYPE VARCHAR(64);
EXCEPTION
    WHEN undefined_column THEN NULL;
END $$;

CREATE TABLE IF NOT EXISTS telephony_tenant_credentials (
    tenant_id VARCHAR(64) NOT NULL,
    carrier VARCHAR(32) NOT NULL,
    account_sid VARCHAR(128) NOT NULL,
    auth_token_encrypted TEXT NOT NULL,
    api_key VARCHAR(128),
    api_key_encrypted TEXT,
    wrapped_dek TEXT,
    kek_version VARCHAR(32) NOT NULL DEFAULT 'v1',
    key_schema_version VARCHAR(16) NOT NULL DEFAULT 'v2',
    caller_id VARCHAR(32) NOT NULL,
    config_json JSONB,
    updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (tenant_id, carrier)
);

DO $$
BEGIN
    ALTER TABLE telephony_call_sessions ADD COLUMN IF NOT EXISTS conversation_history JSONB NOT NULL DEFAULT '[]'::jsonb;
    ALTER TABLE telephony_call_sessions ADD COLUMN IF NOT EXISTS recording_consent_state VARCHAR(32) NOT NULL DEFAULT 'UNKNOWN';
    ALTER TABLE telephony_call_sessions ADD COLUMN IF NOT EXISTS consent_provenance VARCHAR(64);
    ALTER TABLE telephony_call_sessions ADD COLUMN IF NOT EXISTS recording_suppressed BOOLEAN NOT NULL DEFAULT FALSE;
    ALTER TABLE telephony_call_sessions ADD COLUMN IF NOT EXISTS retention_expires_at DOUBLE PRECISION;
    ALTER TABLE telephony_call_sessions ADD COLUMN IF NOT EXISTS erasure_requested_at DOUBLE PRECISION;
    ALTER TABLE telephony_tenant_credentials ADD COLUMN IF NOT EXISTS api_key_encrypted TEXT;
    ALTER TABLE telephony_tenant_credentials ADD COLUMN IF NOT EXISTS wrapped_dek TEXT;
    ALTER TABLE telephony_tenant_credentials ADD COLUMN IF NOT EXISTS kek_version VARCHAR(32) NOT NULL DEFAULT 'v1';
    ALTER TABLE telephony_tenant_credentials ADD COLUMN IF NOT EXISTS key_schema_version VARCHAR(16) NOT NULL DEFAULT 'v2';
    ALTER TABLE control_agents ADD COLUMN IF NOT EXISTS enabled BOOLEAN NOT NULL DEFAULT TRUE;
    ALTER TABLE control_agents ADD COLUMN IF NOT EXISTS revoked BOOLEAN NOT NULL DEFAULT FALSE;
    ALTER TABLE control_agents ADD COLUMN IF NOT EXISTS revoked_at DOUBLE PRECISION;
    ALTER TABLE control_agents ADD COLUMN IF NOT EXISTS revocation_reason TEXT;
    ALTER TABLE control_agents ADD COLUMN IF NOT EXISTS version BIGINT NOT NULL DEFAULT 1;
    ALTER TABLE control_agents ADD COLUMN IF NOT EXISTS created_at DOUBLE PRECISION NOT NULL DEFAULT 0;
    ALTER TABLE agent_session_ownership ADD COLUMN IF NOT EXISTS lease_expires_at DOUBLE PRECISION NOT NULL DEFAULT 0;
    ALTER TABLE agent_session_ownership ADD COLUMN IF NOT EXISTS last_heartbeat_at DOUBLE PRECISION NOT NULL DEFAULT 0;
    ALTER TABLE agent_session_ownership ADD COLUMN IF NOT EXISTS reclaimed_at DOUBLE PRECISION;
    ALTER TABLE agent_session_ownership ADD COLUMN IF NOT EXISTS reclaimed_by VARCHAR(128);
    ALTER TABLE agent_session_ownership ADD COLUMN IF NOT EXISTS dispatch_state VARCHAR(32) NOT NULL DEFAULT 'NONE';
    ALTER TABLE agent_session_ownership ADD COLUMN IF NOT EXISTS dispatch_id VARCHAR(128);
    ALTER TABLE agent_session_ownership ADD COLUMN IF NOT EXISTS cleanup_state VARCHAR(32) NOT NULL DEFAULT 'NONE';
    ALTER TABLE agent_session_ownership ADD COLUMN IF NOT EXISTS cleanup_room VARCHAR(256);
    ALTER TABLE agent_session_ownership ADD COLUMN IF NOT EXISTS cleanup_owner VARCHAR(128);
    ALTER TABLE agent_session_ownership ADD COLUMN IF NOT EXISTS cleanup_lease_expires_at DOUBLE PRECISION;
    ALTER TABLE agent_session_ownership ADD COLUMN IF NOT EXISTS cleanup_attempts INT NOT NULL DEFAULT 0;
    ALTER TABLE agent_session_ownership ADD COLUMN IF NOT EXISTS cleanup_next_retry_at DOUBLE PRECISION;
    ALTER TABLE agent_session_ownership ADD COLUMN IF NOT EXISTS cleanup_last_error TEXT;
EXCEPTION
    WHEN duplicate_column OR undefined_column THEN NULL;
END $$;

CREATE INDEX IF NOT EXISTS idx_telephony_locks_expiry ON telephony_recipient_locks (expires_at);
CREATE INDEX IF NOT EXISTS idx_telephony_idemp_carrier ON telephony_idempotency_records (tenant_id, carrier);
CREATE INDEX IF NOT EXISTS idx_agent_session_ownership_lease ON agent_session_ownership (lifecycle_state, lease_expires_at);
CREATE INDEX IF NOT EXISTS idx_agent_session_ownership_cleanup ON agent_session_ownership (cleanup_state, cleanup_lease_expires_at, cleanup_next_retry_at);

-- ---------------------------------------------------------------------------
-- 4. Immutable Maintenance Audit Log Table (Platform Maintenance)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS nexus_maintenance_audit_log (
    audit_id SERIAL PRIMARY KEY,
    service_name VARCHAR(64) NOT NULL,
    operation VARCHAR(64) NOT NULL,
    target_tenant_id VARCHAR(64),
    records_affected INT NOT NULL DEFAULT 0,
    status VARCHAR(32) NOT NULL, -- 'SUCCESS', 'FAILED', 'PARTIAL'
    details JSONB,
    executed_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_maint_audit_service ON nexus_maintenance_audit_log(service_name, executed_at);
CREATE INDEX IF NOT EXISTS idx_maint_audit_tenant ON nexus_maintenance_audit_log(target_tenant_id, executed_at);

-- ---------------------------------------------------------------------------
-- 5. Force Row-Level Security on All 9 Tenant Tables
-- ---------------------------------------------------------------------------

ALTER TABLE model_tenant_keys ENABLE ROW LEVEL SECURITY;
ALTER TABLE model_tenant_keys FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_keys_policy ON model_tenant_keys;
CREATE POLICY tenant_isolation_keys_policy ON model_tenant_keys
    FOR ALL USING (
        tenant_id = current_setting('app.current_tenant_id', true)
        OR current_user = 'nexus_maintenance'
    );

ALTER TABLE model_tenant_credentials ENABLE ROW LEVEL SECURITY;
ALTER TABLE model_tenant_credentials FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_credentials_policy ON model_tenant_credentials;
CREATE POLICY tenant_isolation_credentials_policy ON model_tenant_credentials
    FOR ALL USING (tenant_id = current_setting('app.current_tenant_id', true));

ALTER TABLE model_tool_executions ENABLE ROW LEVEL SECURITY;
ALTER TABLE model_tool_executions FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_tool_policy ON model_tool_executions;
CREATE POLICY tenant_isolation_tool_policy ON model_tool_executions
    FOR ALL USING (
        tenant_id = current_setting('app.current_tenant_id', true)
        OR current_user = 'nexus_maintenance'
    );

ALTER TABLE model_usage_ledger ENABLE ROW LEVEL SECURITY;
ALTER TABLE model_usage_ledger FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_usage_policy ON model_usage_ledger;
CREATE POLICY tenant_isolation_usage_policy ON model_usage_ledger
    FOR ALL USING (tenant_id = current_setting('app.current_tenant_id', true));

ALTER TABLE telephony_call_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE telephony_call_sessions FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_call_sessions_policy ON telephony_call_sessions;
CREATE POLICY tenant_isolation_call_sessions_policy ON telephony_call_sessions
    FOR ALL USING (tenant_id = current_setting('app.current_tenant_id', true));

ALTER TABLE telephony_idempotency_records ENABLE ROW LEVEL SECURITY;
ALTER TABLE telephony_idempotency_records FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_idemp_policy ON telephony_idempotency_records;
CREATE POLICY tenant_isolation_idemp_policy ON telephony_idempotency_records
    FOR ALL USING (tenant_id = current_setting('app.current_tenant_id', true));

ALTER TABLE telephony_recipient_locks ENABLE ROW LEVEL SECURITY;
ALTER TABLE telephony_recipient_locks FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_locks_policy ON telephony_recipient_locks;
CREATE POLICY tenant_isolation_locks_policy ON telephony_recipient_locks
    FOR ALL USING (
        tenant_id = current_setting('app.current_tenant_id', true)
        OR current_user = 'nexus_maintenance'
    );

ALTER TABLE telephony_webhook_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE telephony_webhook_events FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_webhook_policy ON telephony_webhook_events;
CREATE POLICY tenant_isolation_webhook_policy ON telephony_webhook_events
    FOR ALL USING (tenant_id = current_setting('app.current_tenant_id', true));

ALTER TABLE telephony_tenant_credentials ENABLE ROW LEVEL SECURITY;
ALTER TABLE telephony_tenant_credentials FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_telephony_cred_policy ON telephony_tenant_credentials;
CREATE POLICY tenant_isolation_telephony_cred_policy ON telephony_tenant_credentials
    FOR ALL USING (
        tenant_id = current_setting('app.current_tenant_id', true)
        OR current_user = 'nexus_maintenance'
    );

ALTER TABLE control_agents ENABLE ROW LEVEL SECURITY;
ALTER TABLE control_agents FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_agents_policy ON control_agents;
CREATE POLICY tenant_isolation_agents_policy ON control_agents
    FOR ALL USING (tenant_id = current_setting('app.current_tenant_id', true));

ALTER TABLE control_agent_audit_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE control_agent_audit_events FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_control_agent_audit_policy ON control_agent_audit_events;
CREATE POLICY tenant_isolation_control_agent_audit_policy ON control_agent_audit_events
    FOR ALL USING (tenant_id = current_setting('app.current_tenant_id', true));

ALTER TABLE runtime_workers ENABLE ROW LEVEL SECURITY;
ALTER TABLE runtime_workers FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_runtime_workers_policy ON runtime_workers;
CREATE POLICY tenant_isolation_runtime_workers_policy ON runtime_workers
    FOR ALL USING (
        tenant_id = current_setting('app.current_tenant_id', true)
        OR current_user = 'nexus_maintenance'
    );

ALTER TABLE runtime_worker_audit_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE runtime_worker_audit_events FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_runtime_worker_audit_policy ON runtime_worker_audit_events;
CREATE POLICY tenant_isolation_runtime_worker_audit_policy ON runtime_worker_audit_events
    FOR ALL USING (
        tenant_id = current_setting('app.current_tenant_id', true)
        OR current_user = 'nexus_maintenance'
    );

ALTER TABLE voice_session_turns ENABLE ROW LEVEL SECURITY;
ALTER TABLE voice_session_turns FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_voice_turns_policy ON voice_session_turns;
CREATE POLICY tenant_isolation_voice_turns_policy ON voice_session_turns
    FOR ALL USING (tenant_id = current_setting('app.current_tenant_id', true));

ALTER TABLE voice_session_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE voice_session_events FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_voice_events_policy ON voice_session_events;
CREATE POLICY tenant_isolation_voice_events_policy ON voice_session_events
    FOR ALL USING (tenant_id = current_setting('app.current_tenant_id', true));

ALTER TABLE control_model_configs ENABLE ROW LEVEL SECURITY;
ALTER TABLE control_model_configs FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_model_configs_policy ON control_model_configs;
CREATE POLICY tenant_isolation_model_configs_policy ON control_model_configs
    FOR ALL USING (tenant_id = current_setting('app.current_tenant_id', true));

ALTER TABLE telephony_outbound_opt_outs ENABLE ROW LEVEL SECURITY;
ALTER TABLE telephony_outbound_opt_outs FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_opt_outs_policy ON telephony_outbound_opt_outs;
CREATE POLICY tenant_isolation_opt_outs_policy ON telephony_outbound_opt_outs
    FOR ALL USING (tenant_id = current_setting('app.current_tenant_id', true));

ALTER TABLE telephony_stream_reservations ENABLE ROW LEVEL SECURITY;
ALTER TABLE telephony_stream_reservations FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_stream_res_policy ON telephony_stream_reservations;
CREATE POLICY tenant_isolation_stream_res_policy ON telephony_stream_reservations
    FOR ALL USING (
        tenant_id = current_setting('app.current_tenant_id', true)
        OR (
            current_user = 'nexus_maintenance'
            AND NULLIF(current_setting('app.current_tenant_id', true), '') IS NULL
            AND current_setting('nexus.maintenance_operation', true) = 'stream_reservation_recovery'
        )
    );

ALTER TABLE carrier_edge_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE carrier_edge_sessions FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_edge_sessions_policy ON carrier_edge_sessions;
CREATE POLICY tenant_isolation_edge_sessions_policy ON carrier_edge_sessions
    FOR ALL USING (
        tenant_id = current_setting('app.current_tenant_id', true)
        OR (
            current_user = 'nexus_maintenance'
            AND NULLIF(current_setting('app.current_tenant_id', true), '') IS NULL
            AND current_setting('nexus.maintenance_operation', true) = 'stream_reservation_recovery'
        )
    );

ALTER TABLE carrier_edge_authorizations ENABLE ROW LEVEL SECURITY;
ALTER TABLE carrier_edge_authorizations FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_edge_auth_policy ON carrier_edge_authorizations;
CREATE POLICY tenant_isolation_edge_auth_policy ON carrier_edge_authorizations
    FOR ALL USING (tenant_id = current_setting('app.current_tenant_id', true));

ALTER TABLE carrier_edge_audit_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE carrier_edge_audit_events FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_edge_audit_policy ON carrier_edge_audit_events;
CREATE POLICY tenant_isolation_edge_audit_policy ON carrier_edge_audit_events
    FOR ALL USING (tenant_id = current_setting('app.current_tenant_id', true));

ALTER TABLE agent_session_ownership ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent_session_ownership FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_agent_session_ownership ON agent_session_ownership;
CREATE POLICY tenant_isolation_agent_session_ownership ON agent_session_ownership
    FOR ALL USING (
        tenant_id = current_setting('app.current_tenant_id', true)
        OR current_user = 'nexus_maintenance'
    );

-- Durable OpenRouter Budget Reservations & Append-Only Audit Log (Step 2E)
CREATE TABLE IF NOT EXISTS openrouter_budget_reservations (
    reservation_id VARCHAR(128) PRIMARY KEY,
    tenant_id VARCHAR(128) NOT NULL,
    session_id VARCHAR(128) NOT NULL,
    provider VARCHAR(64) NOT NULL,
    model_id VARCHAR(256) NOT NULL,
    credential_mode VARCHAR(32) NOT NULL,
    request_id VARCHAR(256) NOT NULL,
    reserved_amount_usd DOUBLE PRECISION NOT NULL,
    confirmed_cost_usd DOUBLE PRECISION,
    currency VARCHAR(16) NOT NULL DEFAULT 'USD',
    status VARCHAR(32) NOT NULL,
    pricing_tier VARCHAR(64),
    settlement_reason TEXT,
    raw_usage_json TEXT,
    reconciled_by VARCHAR(128),
    reconciled_at DOUBLE PRECISION,
    expires_at DOUBLE PRECISION NOT NULL,
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    UNIQUE (tenant_id, request_id)
);
CREATE INDEX IF NOT EXISTS idx_openrouter_res_tenant_status
    ON openrouter_budget_reservations(tenant_id, status, expires_at);

ALTER TABLE openrouter_budget_reservations ENABLE ROW LEVEL SECURITY;
ALTER TABLE openrouter_budget_reservations FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_openrouter_budget_reservations ON openrouter_budget_reservations;
CREATE POLICY tenant_isolation_openrouter_budget_reservations ON openrouter_budget_reservations
    FOR ALL USING (
        tenant_id = current_setting('app.current_tenant_id', true)
        OR current_user = 'nexus_maintenance'
    );

CREATE TABLE IF NOT EXISTS openrouter_budget_audit_log (
    audit_id BIGSERIAL PRIMARY KEY,
    reservation_id VARCHAR(128) NOT NULL,
    tenant_id VARCHAR(128) NOT NULL,
    request_id VARCHAR(256) NOT NULL,
    event_type VARCHAR(64) NOT NULL,
    from_status VARCHAR(32),
    to_status VARCHAR(32) NOT NULL,
    amount_usd DOUBLE PRECISION,
    actor_id VARCHAR(128) NOT NULL,
    details_json TEXT,
    created_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_openrouter_audit_tenant_req
    ON openrouter_budget_audit_log(tenant_id, request_id, audit_id);

ALTER TABLE openrouter_budget_audit_log ENABLE ROW LEVEL SECURITY;
ALTER TABLE openrouter_budget_audit_log FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_openrouter_budget_audit ON openrouter_budget_audit_log;
CREATE POLICY tenant_isolation_openrouter_budget_audit ON openrouter_budget_audit_log
    FOR ALL USING (
        tenant_id = current_setting('app.current_tenant_id', true)
        OR current_user = 'nexus_maintenance'
    );

-- ---------------------------------------------------------------------------
-- 6. Role Permissions (Least Privilege Enforcement)
-- ---------------------------------------------------------------------------

-- Schema Security: prevent unprivileged roles from creating objects in public
REVOKE ALL ON SCHEMA public FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM nexus_app, nexus_maintenance;
GRANT USAGE ON SCHEMA public TO nexus_app, nexus_maintenance;

-- Reset and grant nexus_app strictly DML on tenant tables and append-only audit log
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM nexus_app;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON model_tenant_keys TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON model_tenant_credentials TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON model_tool_executions TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON model_usage_ledger TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON telephony_call_sessions TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON telephony_idempotency_records TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON telephony_recipient_locks TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON telephony_webhook_events TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON telephony_tenant_credentials TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON control_agents TO nexus_app;
GRANT SELECT, INSERT ON control_agent_audit_events TO nexus_app;
GRANT USAGE, SELECT ON SEQUENCE control_agent_audit_events_audit_id_seq TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON runtime_workers TO nexus_app;
GRANT SELECT, INSERT ON runtime_worker_audit_events TO nexus_app;
GRANT USAGE, SELECT ON SEQUENCE runtime_worker_audit_events_audit_id_seq TO nexus_app;
GRANT SELECT, INSERT ON voice_session_turns TO nexus_app;
GRANT USAGE, SELECT ON SEQUENCE voice_session_turns_turn_id_seq TO nexus_app;
GRANT SELECT, INSERT ON voice_session_events TO nexus_app;
GRANT USAGE, SELECT ON SEQUENCE voice_session_events_event_id_seq TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON agent_session_ownership TO nexus_app;
GRANT SELECT, INSERT, UPDATE ON openrouter_budget_reservations TO nexus_app;
GRANT SELECT, INSERT ON openrouter_budget_audit_log TO nexus_app;
GRANT USAGE, SELECT ON SEQUENCE openrouter_budget_audit_log_audit_id_seq TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON control_model_configs TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON telephony_outbound_opt_outs TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON telephony_stream_reservations TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON carrier_edge_sessions TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON carrier_edge_authorizations TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON carrier_edge_audit_events TO nexus_app;
GRANT SELECT ON nexus_kek_versions TO nexus_app;
GRANT INSERT, SELECT ON nexus_maintenance_audit_log TO nexus_app;
GRANT USAGE, SELECT ON SEQUENCE model_usage_ledger_id_seq TO nexus_app;
GRANT USAGE, SELECT ON SEQUENCE nexus_maintenance_audit_log_audit_id_seq TO nexus_app;
GRANT USAGE, SELECT ON SEQUENCE carrier_edge_audit_events_audit_id_seq TO nexus_app;

-- Reset and grant nexus_maintenance strictly minimal privileges for approved recovery & KEK rotation
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM nexus_maintenance;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM nexus_maintenance;
GRANT SELECT, UPDATE ON model_tool_executions TO nexus_maintenance;
GRANT SELECT, UPDATE ON agent_session_ownership TO nexus_maintenance;
GRANT SELECT, UPDATE ON runtime_workers TO nexus_maintenance;
GRANT SELECT, INSERT ON runtime_worker_audit_events TO nexus_maintenance;
GRANT USAGE, SELECT ON SEQUENCE runtime_worker_audit_events_audit_id_seq TO nexus_maintenance;
GRANT SELECT, UPDATE, DELETE ON telephony_recipient_locks TO nexus_maintenance;
GRANT SELECT, UPDATE, DELETE ON telephony_stream_reservations TO nexus_maintenance;
GRANT SELECT, UPDATE, DELETE ON carrier_edge_sessions TO nexus_maintenance;
GRANT SELECT, INSERT, UPDATE ON nexus_kek_versions TO nexus_maintenance;
GRANT SELECT, INSERT, UPDATE ON nexus_kek_rotation_jobs TO nexus_maintenance;
GRANT SELECT, UPDATE ON model_tenant_keys TO nexus_maintenance;
GRANT SELECT (tenant_id, carrier, wrapped_dek, kek_version, updated_at), UPDATE (wrapped_dek, kek_version, updated_at) ON telephony_tenant_credentials TO nexus_maintenance;
GRANT INSERT, SELECT ON nexus_maintenance_audit_log TO nexus_maintenance;
GRANT USAGE, SELECT ON SEQUENCE nexus_maintenance_audit_log_audit_id_seq TO nexus_maintenance;
GRANT SELECT, UPDATE ON openrouter_budget_reservations TO nexus_maintenance;
GRANT SELECT, INSERT ON openrouter_budget_audit_log TO nexus_maintenance;
GRANT USAGE, SELECT ON SEQUENCE openrouter_budget_audit_log_audit_id_seq TO nexus_maintenance;
"""


def apply_schema_migrations(migration_url: str) -> None:
    """
    Applies complete schema migrations, credential-free role provisioning, and RLS policies.
    Requires migration credentials (nexus_admin). Never callable by runtime application role.
    """
    if psycopg is None:
        raise DatabaseMigrationError("psycopg is required for schema migrations")

    logger.info("Applying schema migrations using migration connection: %s", redact_db_url(migration_url))

    try:
        with psycopg.connect(migration_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT current_user, session_user, rolsuper FROM pg_roles WHERE rolname = current_user;")
                row = cur.fetchone()
                if not row or not row[2]:
                    raise DatabaseMigrationError(
                        f"Migration failed: Connected role '{row[0] if row else 'unknown'}' lacks superuser/DDL authority."
                    )
                cur.execute(MIGRATION_DDL_SQL)
        logger.info("Schema migrations applied successfully.")
    except Exception as e:
        redacted = redact_db_url(str(e))
        logger.error("Database migration failed: %s", redacted)
        raise DatabaseMigrationError(f"Database migration execution failed: {redacted}") from e

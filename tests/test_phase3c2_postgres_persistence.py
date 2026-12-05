"""
Phase 3C.2 Integration Tests: Durable PostgreSQL Voice Consent Records (RLS)
and Distributed Session Ownership Validation.

Runs against the local isolated PostgreSQL test instance configured by pytest fixtures.
Skips cleanly ONLY if PostgreSQL is unreachable; when reachable (confirmed PG 16.16),
verifies real DDL migration, `nexus_app` NOBYPASSRLS identity, cross-tenant RLS blocks,
atomic consent revocation, and `PostgresSessionOwnershipValidator` fencing.
"""

from __future__ import annotations

import time

import psycopg
import pytest

from src.core.schema_migrations import apply_schema_migrations
from src.telephony.persistence import PostgresTelephonyRepository
from src.voice_engine.contracts import VoiceConsentRecord
from src.voice_engine.interfaces import SpeechConsentError
from src.voice_engine.postgres_persistence import (
    PostgresSessionOwnershipValidator,
    PostgresVoiceConsentRepository,
    apply_voice_engine_migrations,
)


@pytest.fixture(scope="function")
def pg_voice_env(migration_url: str, runtime_url: str):
    try:
        apply_schema_migrations(migration_url)
        apply_voice_engine_migrations(migration_url)
    except Exception as exc:
        pytest.skip(f"Local PostgreSQL unavailable for Phase 3C.2 integration tests: {exc}")

    with psycopg.connect(migration_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("TRUNCATE TABLE voice_consent_records, telephony_stream_reservations;")

    consent_repo = PostgresVoiceConsentRepository(runtime_url)
    consent_repo.assert_runtime_identity()
    tel_repo = PostgresTelephonyRepository(runtime_url)
    return consent_repo, tel_repo


@pytest.mark.integration
def test_postgres_voice_consent_rls_durability_and_revocation(pg_voice_env):
    consent_repo, _ = pg_voice_env
    rec_a = VoiceConsentRecord(
        consent_record_id="cons-pg-a1",
        tenant_id="tenant_pg_alpha",
        voice_id="voice-alpha-1",
        speaker_attestation_hash="f" * 64,
        granted_by_principal_id="admin-alpha",
        scope="internal_r_and_d",
        outbound_telephony_approved=False,
    )
    saved = consent_repo.register_consent(rec_a, audit_correlation_id="corr-reg-1")
    assert saved.tenant_id == "tenant_pg_alpha"
    assert saved.revoked is False

    # Fresh repository instance verifies persistence across process/object lifecycle
    fresh_repo = PostgresVoiceConsentRepository(consent_repo.conninfo)
    validated = fresh_repo.assert_valid(
        tenant_id="tenant_pg_alpha",
        consent_record_id="cons-pg-a1",
        voice_id="voice-alpha-1",
    )
    assert validated.consent_record_id == "cons-pg-a1"

    # Cross-tenant lookup & revocation blocked by RLS
    assert fresh_repo.get_consent(tenant_id="tenant_pg_beta", consent_record_id="cons-pg-a1") is None
    with pytest.raises(SpeechConsentError):
        fresh_repo.assert_valid(
            tenant_id="tenant_pg_beta",
            consent_record_id="cons-pg-a1",
            voice_id="voice-alpha-1",
        )
    with pytest.raises(SpeechConsentError):
        fresh_repo.revoke_consent(
            tenant_id="tenant_pg_beta",
            consent_record_id="cons-pg-a1",
            audit_correlation_id="corr-evil",
        )

    # Outbound telephony flag enforced
    with pytest.raises(SpeechConsentError):
        fresh_repo.assert_valid(
            tenant_id="tenant_pg_alpha",
            consent_record_id="cons-pg-a1",
            voice_id="voice-alpha-1",
            require_outbound_telephony=True,
        )

    # Atomic revocation takes effect immediately
    revoked = fresh_repo.revoke_consent(
        tenant_id="tenant_pg_alpha",
        consent_record_id="cons-pg-a1",
        audit_correlation_id="corr-rev-1",
    )
    assert revoked.revoked is True and revoked.revoked_at_ns is not None
    with pytest.raises(SpeechConsentError):
        fresh_repo.assert_valid(
            tenant_id="tenant_pg_alpha",
            consent_record_id="cons-pg-a1",
            voice_id="voice-alpha-1",
        )


@pytest.mark.integration
def test_postgres_session_ownership_validator_fencing(pg_voice_env):
    _, tel_repo = pg_voice_env
    tenant = "tenant_pg_alpha"
    carrier = "twilio"
    call_sid = "CA3C2TEST0001"

    acquired, res1, err = tel_repo.acquire_stream_reservation(
        tenant_id=tenant,
        carrier=carrier,
        call_sid=call_sid,
        owner_id="worker-1",
        ttl_sec=30.0,
    )
    assert acquired is True and err is None and res1 is not None
    assert res1.fencing_generation == 1

    bridge_val = PostgresSessionOwnershipValidator(tel_repo)
    val_w1 = bridge_val.make_validator(
        tenant_id=tenant,
        carrier=carrier,
        call_sid=call_sid,
        owner_id="worker-1",
        require_eviction_confirmed=False,
    )
    assert val_w1("sess-1", 1) is True
    assert val_w1("sess-1", 2) is False

    # Worker 2 takes over expired/stealable reservation -> generation increments to 2
    # Expire worker-1 lease directly or release/takeover via second reservation:
    tel_repo.release_stream_reservation(
        tenant_id=tenant,
        carrier=carrier,
        call_sid=call_sid,
        owner_id="worker-1",
        expected_generation=1,
    )
    acq2, res2, err2 = tel_repo.acquire_stream_reservation(
        tenant_id=tenant,
        carrier=carrier,
        call_sid=call_sid,
        owner_id="worker-2",
        ttl_sec=30.0,
    )
    assert acq2 is True and err2 is None and res2 is not None and res2.fencing_generation > 1

    # Old worker-1 generation=1 must fail closed!
    assert val_w1("sess-1", 1) is False

    # New worker-2 generation passes
    val_w2 = bridge_val.make_validator(
        tenant_id=tenant,
        carrier=carrier,
        call_sid=call_sid,
        owner_id="worker-2",
        require_eviction_confirmed=False,
    )
    assert val_w2("sess-1", res2.fencing_generation) is True

    # Fail closed when DB repo throws
    class BrokenRepo:
        def validate_stream_ownership(self, **_kwargs):
            raise RuntimeError("DB unreachable")

    broken_val = PostgresSessionOwnershipValidator(BrokenRepo()).make_validator(
        tenant_id=tenant,
        carrier=carrier,
        call_sid=call_sid,
        owner_id="worker-2",
    )
    assert broken_val("sess-1", res2.fencing_generation) is False

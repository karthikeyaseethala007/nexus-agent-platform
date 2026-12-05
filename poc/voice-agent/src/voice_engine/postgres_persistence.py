"""
Additive PostgreSQL Persistence for Voice Consent Records and
Distributed Session Ownership Fencing (Phase 3C.2).

Security & RLS Guarantees:
- Never modifies existing Phase 3B tables or schemas.
- Executes additive `migrations/001_voice_consent_records.sql` under superuser/migration URL.
- Runtime queries enforce `app.current_tenant_id` GUC inside transactions + `RESET ALL` cleanup
  using least-privileged `nexus_app` identity (`NOBYPASSRLS`) and `FORCE ROW LEVEL SECURITY`.
- Never stores plaintext biometric prints or raw reference audio blobs.
- Session ownership validation reuses Nexus's existing `telephony_stream_reservations` fencing
  table / `PostgresTelephonyRepository.validate_stream_ownership` and fails closed on DB error.
"""

from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Optional

import psycopg
from psycopg.rows import dict_row

from src.core.db_config import DatabaseMigrationError, redact_db_url
from src.core.model_persistence import verify_runtime_identity
from src.core.observability import scrub_sensitive_string
from src.voice_engine.contracts import VoiceConsentRecord
from src.voice_engine.interfaces import SpeechConsentError

logger = logging.getLogger("nexus.voice_engine.postgres")

_MIGRATION_SQL_PATH = Path(__file__).resolve().parent / "migrations" / "001_voice_consent_records.sql"


def apply_voice_engine_migrations(migration_url: str) -> None:
    """Applies additive Phase 3C.2 DDL (`voice_consent_records`) using migration credentials."""
    ddl_sql = _MIGRATION_SQL_PATH.read_text(encoding="utf-8")
    try:
        with psycopg.connect(migration_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT current_user, rolsuper FROM pg_roles WHERE rolname = current_user;"
                )
                row = cur.fetchone()
                if not row or not row[1]:
                    raise DatabaseMigrationError(
                        f"Voice engine migration denied: role '{row[0] if row else 'unknown'}' lacks DDL privilege."
                    )
                cur.execute(ddl_sql)
    except DatabaseMigrationError:
        raise
    except Exception as exc:
        redacted = redact_db_url(str(exc))
        raise DatabaseMigrationError(f"Voice engine migration failed: {redacted}") from exc


class PostgresVoiceConsentRepository:
    """Durable, RLS-enforced PostgreSQL repository for `voice_consent_records`."""

    def __init__(self, runtime_conninfo: str) -> None:
        self.conninfo = runtime_conninfo
        self.redacted_conninfo = redact_db_url(runtime_conninfo)

    def assert_runtime_identity(self) -> None:
        """Verifies connection executes as unprivileged `nexus_app` without BYPASSRLS."""
        with psycopg.connect(self.conninfo) as conn:
            verify_runtime_identity(conn)

    @contextmanager
    def _tenant_cursor(self, tenant_id: str):
        clean_tenant = (tenant_id or "").strip()
        if not clean_tenant:
            raise SpeechConsentError("Authenticated non-empty tenant_id is required.")
        conn = psycopg.connect(self.conninfo, autocommit=False, row_factory=dict_row)
        try:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SELECT set_config('app.current_tenant_id', %s, true);", (clean_tenant,))
                    yield cur
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            try:
                with conn.cursor() as cur:
                    cur.execute("RESET ALL;")
                    conn.commit()
            except Exception:
                pass
            conn.close()

    def register_consent(
        self,
        record: VoiceConsentRecord,
        *,
        audit_correlation_id: str,
    ) -> VoiceConsentRecord:
        try:
            with self._tenant_cursor(record.tenant_id) as cur:
                cur.execute(
                    """
                    INSERT INTO voice_consent_records (
                        tenant_id, consent_record_id, voice_id, speaker_attestation_hash,
                        granted_by_principal_id, consent_scope, outbound_telephony_approved,
                        created_at, revoked, revoked_at, audit_correlation_id
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                    )
                    ON CONFLICT (tenant_id, consent_record_id) DO UPDATE SET
                        voice_id = EXCLUDED.voice_id,
                        speaker_attestation_hash = EXCLUDED.speaker_attestation_hash,
                        consent_scope = EXCLUDED.consent_scope,
                        outbound_telephony_approved = EXCLUDED.outbound_telephony_approved,
                        revoked = EXCLUDED.revoked,
                        revoked_at = EXCLUDED.revoked_at,
                        audit_correlation_id = EXCLUDED.audit_correlation_id
                    RETURNING tenant_id, consent_record_id, voice_id, speaker_attestation_hash,
                              granted_by_principal_id, consent_scope, outbound_telephony_approved,
                              created_at, revoked, revoked_at, audit_correlation_id;
                    """,
                    (
                        record.tenant_id,
                        record.consent_record_id,
                        record.voice_id,
                        record.speaker_attestation_hash,
                        record.granted_by_principal_id,
                        record.scope,
                        record.outbound_telephony_approved,
                        float(record.granted_at_ns) / 1_000_000_000.0,
                        record.revoked,
                        (float(record.revoked_at_ns) / 1_000_000_000.0) if record.revoked_at_ns else None,
                        audit_correlation_id,
                    ),
                )
                row = cur.fetchone()
                return self._row_to_record(row)
        except SpeechConsentError:
            raise
        except Exception as exc:
            raise SpeechConsentError(
                f"Failed to persist consent record: {scrub_sensitive_string(type(exc).__name__)}"
            ) from exc

    def get_consent(self, *, tenant_id: str, consent_record_id: str) -> Optional[VoiceConsentRecord]:
        try:
            with self._tenant_cursor(tenant_id) as cur:
                cur.execute(
                    """
                    SELECT tenant_id, consent_record_id, voice_id, speaker_attestation_hash,
                           granted_by_principal_id, consent_scope, outbound_telephony_approved,
                           created_at, revoked, revoked_at, audit_correlation_id
                    FROM voice_consent_records
                    WHERE tenant_id = %s AND consent_record_id = %s;
                    """,
                    (tenant_id, consent_record_id),
                )
                row = cur.fetchone()
                return self._row_to_record(row) if row else None
        except SpeechConsentError:
            raise
        except Exception as exc:
            raise SpeechConsentError(
                f"Failed to query consent record: {scrub_sensitive_string(type(exc).__name__)}"
            ) from exc

    def revoke_consent(
        self,
        *,
        tenant_id: str,
        consent_record_id: str,
        audit_correlation_id: str,
    ) -> VoiceConsentRecord:
        revoked_at = time.time()
        try:
            with self._tenant_cursor(tenant_id) as cur:
                cur.execute(
                    """
                    UPDATE voice_consent_records
                    SET revoked = TRUE,
                        revoked_at = %s,
                        audit_correlation_id = %s
                    WHERE tenant_id = %s AND consent_record_id = %s
                    RETURNING tenant_id, consent_record_id, voice_id, speaker_attestation_hash,
                              granted_by_principal_id, consent_scope, outbound_telephony_approved,
                              created_at, revoked, revoked_at, audit_correlation_id;
                    """,
                    (revoked_at, audit_correlation_id, tenant_id, consent_record_id),
                )
                row = cur.fetchone()
                if not row:
                    raise SpeechConsentError(
                        f"Consent record '{consent_record_id}' not found for tenant '{tenant_id}'."
                    )
                return self._row_to_record(row)
        except SpeechConsentError:
            raise
        except Exception as exc:
            raise SpeechConsentError(
                f"Failed to revoke consent record: {scrub_sensitive_string(type(exc).__name__)}"
            ) from exc

    def assert_valid(
        self,
        *,
        tenant_id: str,
        consent_record_id: Optional[str],
        voice_id: Optional[str] = None,
        require_outbound_telephony: bool = False,
    ) -> VoiceConsentRecord:
        if not consent_record_id:
            raise SpeechConsentError("Explicit consent_record_id is required; failing closed.")
        record = self.get_consent(tenant_id=tenant_id, consent_record_id=consent_record_id)
        if record is None:
            raise SpeechConsentError(
                f"Consent record '{consent_record_id}' is missing or belongs to another tenant."
            )
        if record.revoked:
            raise SpeechConsentError(f"Consent record '{consent_record_id}' has been revoked.")
        if voice_id is not None and record.voice_id != voice_id:
            raise SpeechConsentError(
                f"Consent record '{consent_record_id}' is not bound to voice_id '{voice_id}'."
            )
        if require_outbound_telephony and not record.outbound_telephony_approved:
            raise SpeechConsentError(
                f"Consent record '{consent_record_id}' is not approved for outbound telephony."
            )
        return record

    @staticmethod
    def _row_to_record(row: Any) -> VoiceConsentRecord:
        return VoiceConsentRecord(
            consent_record_id=str(row["consent_record_id"]),
            tenant_id=str(row["tenant_id"]),
            voice_id=str(row["voice_id"]),
            speaker_attestation_hash=str(row["speaker_attestation_hash"]),
            granted_by_principal_id=str(row["granted_by_principal_id"]),
            scope=str(row["consent_scope"]),
            outbound_telephony_approved=bool(row["outbound_telephony_approved"]),
            revoked=bool(row["revoked"]),
            granted_at_ns=int(float(row["created_at"]) * 1_000_000_000),
            revoked_at_ns=(
                int(float(row["revoked_at"]) * 1_000_000_000)
                if row["revoked_at"] is not None
                else None
            ),
        )


class PostgresSessionOwnershipValidator:
    """
    Connects `VoiceSessionManager.ownership_validator` to Nexus's existing PostgreSQL
    `telephony_stream_reservations` fencing authority (`validate_stream_ownership`).
    """

    def __init__(self, telephony_repo: Any) -> None:
        self._telephony_repo = telephony_repo

    def make_validator(
        self,
        *,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        require_eviction_confirmed: bool = True,
    ) -> Callable[[str, int], bool]:
        """
        Returns a synchronous validator callable `(session_id, expected_generation) -> bool`
        that queries authoritative Postgres fencing state and fails closed on errors.
        """

        def _validate(_session_id: str, expected_generation: int) -> bool:
            try:
                ok, actual_gen, _reason = self._telephony_repo.validate_stream_ownership(
                    tenant_id=tenant_id,
                    carrier=carrier,
                    call_sid=call_sid,
                    owner_id=owner_id,
                    expected_generation=int(expected_generation),
                    require_eviction_confirmed=require_eviction_confirmed,
                )
                return bool(ok and actual_gen == int(expected_generation))
            except Exception:
                return False

        return _validate

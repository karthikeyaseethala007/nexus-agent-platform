"""
Nexus Model Manager: PostgreSQL Persistence, RLS Tenant Isolation & Envelope Encryption
Phase 3A.3.1 Hardened Implementation

Provides:
1. Standard AES-256-GCM envelope encryption (KEK/DEK) with key versioning, rotation, and tamper detection.
2. Strict fail-closed startup validation requiring NEXUS_MASTER_KEK (no hardcoded fallback).
3. Full PostgreSQL 16 Row-Level Security (RLS) across all tenant tables using the unprivileged application role (nexus_app).
4. Durable tool execution lifecycle state machine:
   PENDING -> EXECUTING -> COMMITTED
                        -> FAILED
                        -> UNKNOWN / RECONCILIATION_REQUIRED
5. Process restart recovery and reconciliation controls for ambiguous executions.
6. Connection pool session sanitization (RESET ALL).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.exceptions import InvalidTag
except ImportError:
    AESGCM = None
    InvalidTag = Exception

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:
    psycopg = None
    dict_row = None

try:
    from psycopg_pool import ConnectionPool
except ImportError:
    ConnectionPool = None  # type: ignore

from src.core.kms import KMSProvider, KMSUnavailableError  # noqa: E402,F401

from src.core.db_config import (
    get_runtime_db_url,
    get_migration_db_url,
    get_maintenance_db_url,
    verify_runtime_identity,
    verify_maintenance_identity,
    redact_db_url,
    redact_exception_message,
    DatabaseIdentityError,
    DatabaseMigrationError,
    RuntimeDatabaseIdentityError,
    MaintenanceAuthorizationError,
)
from src.core.auth import (
    AuthenticatedPrincipal,
    AuthenticationError,
    AuthenticationBoundaryNotConfiguredError,
    InvalidPrincipalTokenError,
    CrossTenantPrincipalError,
    InsufficientPrincipalPermissionError,
    PrincipalAuthenticator,
)

logger = logging.getLogger("nexus.model_persistence")


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class ModelPersistenceError(Exception):
    """Base exception for model persistence errors."""
    pass


class SessionOwnershipError(ModelPersistenceError):
    """Raised when distributed session ownership reservation, activation, or verification fails."""
    pass


class AgentConflictError(ModelPersistenceError):
    """Raised on duplicate agent creation, optimistic concurrency mismatch, or revoked agent mutation."""
    pass


class WorkerRegistryError(ModelPersistenceError):
    """Raised on invalid worker registration, state transition, or heartbeat failure."""
    pass


class WorkerCapacityError(WorkerRegistryError):
    """Raised when no healthy worker with available capacity can accept a session."""
    pass


_AGENT_SECRET_KEY_MARKERS = ("secret", "token", "password", "api_key", "credential", "private_key")
_NON_SECRET_AGENT_KEYS = frozenset({"credential_mode"})


def redact_agent_payload(obj: Any) -> Any:
    """Recursively redacts secret-like fields from agent configs and audit payloads."""
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if kl not in _NON_SECRET_AGENT_KEYS and any(m in kl for m in _AGENT_SECRET_KEY_MARKERS):
                out[k] = "[REDACTED]"
            else:
                out[k] = redact_agent_payload(v)
        return out
    if isinstance(obj, list):
        return [redact_agent_payload(item) for item in obj]
    return obj


class ApprovalExpiredError(ModelPersistenceError):
    """Raised when an approval is attempted on an expired tool execution request."""
    pass


class ApprovalReplayError(ModelPersistenceError):
    """Raised when an approval is replayed or re-attempted on an already approved execution."""
    pass


class UnauthorizedApproverError(ModelPersistenceError, AuthenticationError):
    """Raised when approver identity is invalid, unauthenticated, unauthorized, or violates separation of duties."""
    pass


class TamperedCredentialError(ModelPersistenceError):
    """Raised when ciphertext authentication tag fails or data is tampered."""
    pass


class InvalidKeyError(ModelPersistenceError):
    """Raised when KEK/DEK is invalid, missing, or wrong version."""
    pass


class ConflictingToolExecutionError(ModelPersistenceError):
    """Raised when the same tool execution ID is submitted with conflicting arguments or tool name."""
    pass


class ConcurrentToolExecutionError(ModelPersistenceError):
    """Raised when a concurrent duplicate execution is attempted on an in-flight tool."""
    pass


class AmbiguousToolExecutionError(ModelPersistenceError):
    """Raised when an execution is in UNKNOWN state and requires reconciliation before retry."""
    pass


class InvalidStateTransitionError(ModelPersistenceError):
    """Raised when an invalid state transition is attempted on a tool execution."""
    pass


class TenantAuthorizationError(ModelPersistenceError):
    """Raised when a cross-tenant operation is attempted or tenant identity is invalid."""
    pass


class LegacyCiphertextRejectedError(ModelPersistenceError):
    """Raised when a legacy v1 ciphertext is encountered while legacy dual-read is disabled."""
    pass


@dataclass(frozen=True)
class CredentialContext:
    """Canonical AEAD Associated Data binding credential ciphertext to its exact security context."""
    tenant_id: str
    domain: str
    provider: str
    field: str = "api_key"
    schema_version: str = "v2"

    def to_aad_bytes(self) -> bytes:
        for label, val in (
            ("tenant_id", self.tenant_id),
            ("domain", self.domain),
            ("provider", self.provider),
            ("field", self.field),
            ("schema_version", self.schema_version),
        ):
            if not val or not isinstance(val, str) or not val.strip():
                raise ValueError(f"CredentialContext '{label}' must be a non-empty string.")
        canonical = (
            f"{self.schema_version.strip()}|tenant={self.tenant_id.strip()}"
            f"|domain={self.domain.strip()}|provider={self.provider.strip()}"
            f"|field={self.field.strip()}"
        )
        return canonical.encode("utf-8")


# ---------------------------------------------------------------------------
# Envelope Encryption (NIST SP 800-57 Standard Authenticated AES-256-GCM)
# ---------------------------------------------------------------------------

class EnvelopeEncryptionEngine:
    """
    Standard Envelope Encryption Engine using AES-256-GCM.
    
    Architecture (3-Tier Envelope Hierarchy):
    1. Cloud KMS (Google Cloud KMS / AWS KMS) protects the root Key-Encryption Key (KEK).
    2. Master KEK wraps tenant Data-Encryption Keys (DEKs).
    3. Tenant DEKs encrypt provider credentials using AES-256-GCM with 96-bit CSPRNG nonces.
    - Wire Format: nexenv:<kek_version>:<nonce_b64>:<ciphertext_tag_b64>
    - Credential Format: nexcred:v1:<nonce_b64>:<ciphertext_tag_b64>
    - Fail-Closed: Startup fails immediately if KMS is unavailable or KEK is absent/invalid.
    """

    def __init__(
        self,
        master_kek: Optional[bytes] = None,
        kek_version: str = "v1",
        kms_provider: Optional[KMSProvider] = None,
        wrapped_master_kek: Optional[bytes] = None,
        kms_key_resource_id: Optional[str] = None,
        wrapped_keks: Optional[Dict[str, Tuple[bytes, str]]] = None,
        revoked_kek_versions: Optional[set[str]] = None,
        allow_legacy_v1_read: Optional[bool] = None,
    ):
        if AESGCM is None:
            raise ImportError("cryptography package is required for EnvelopeEncryptionEngine")

        self._kms_provider = kms_provider
        self._key_ring: Dict[str, bytes] = {}
        self._revoked_versions: set[str] = set(revoked_kek_versions or set())
        if allow_legacy_v1_read is None:
            raw_flag = os.getenv("NEXUS_ALLOW_LEGACY_V1_READ", "true").strip().lower()
            self.allow_legacy_v1_read = raw_flag in ("1", "true", "yes")
        else:
            self.allow_legacy_v1_read = bool(allow_legacy_v1_read)

        # Tier 1: Cloud / Local KMS Unwrapping (multi-version restart support)
        if kms_provider is not None:
            if wrapped_keks:
                for ver, (w_blob, res_id) in wrapped_keks.items():
                    if ver in self._revoked_versions:
                        continue
                    try:
                        unwrapped = kms_provider.unwrap_kek(w_blob, res_id)
                    except Exception as e:
                        raise KMSUnavailableError(
                            f"Cloud KMS unwrapping failed for version '{ver}' key '{res_id}': {e}. Failing closed without fallback."
                        ) from e
                    if len(unwrapped) != 32:
                        raise InvalidKeyError(f"Unwrapped KEK '{ver}' must be 32 bytes, got {len(unwrapped)}.")
                    self._key_ring[ver] = unwrapped
                if master_kek is not None:
                    self._key_ring[kek_version] = master_kek
                if kek_version not in self._key_ring:
                    raise InvalidKeyError(f"Active KEK version '{kek_version}' could not be unwrapped.")
                master_kek = self._key_ring[kek_version]
            else:
                if not wrapped_master_kek:
                    raise ValueError("wrapped_master_kek is required when kms_provider is configured.")
                key_res = (
                    kms_key_resource_id
                    or os.getenv("NEXUS_OCI_KMS_KEY_ID")
                    or getattr(kms_provider, "default_key_id", None)
                    or getattr(kms_provider, "key_id", None)
                    or "ocid1.key.oc1.nexus.kek"
                )
                try:
                    master_kek = kms_provider.unwrap_kek(wrapped_master_kek, key_res)
                except Exception as e:
                    raise KMSUnavailableError(
                        f"Cloud KMS unwrapping failed for key '{key_res}': {e}. Failing closed without fallback."
                    ) from e

        if master_kek is None:
            raw_kek = os.getenv("NEXUS_MASTER_KEK")
            if not raw_kek or not raw_kek.strip():
                raise ValueError(
                    "NEXUS_MASTER_KEK environment variable is required and must not be empty. "
                    "Hardcoded fallback keys are strictly prohibited."
                )

            if len(raw_kek) == 64:
                try:
                    master_kek = bytes.fromhex(raw_kek)
                except ValueError:
                    pass

            if master_kek is None:
                try:
                    decoded = base64.b64decode(raw_kek)
                    if len(decoded) == 32:
                        master_kek = decoded
                except Exception:
                    pass

            if master_kek is None:
                master_kek = raw_kek.encode("utf-8")

        if len(master_kek) != 32:
            raise ValueError(
                f"NEXUS_MASTER_KEK must be exactly 32 bytes (256 bits), got {len(master_kek)} bytes."
            )

        self._current_kek_version = kek_version
        self._key_ring[kek_version] = master_kek

    @property
    def current_kek_version(self) -> str:
        return self._current_kek_version

    def add_kek(self, version: str, key_bytes: bytes) -> None:
        """Adds a historic or new versioned KEK to the keyring for rotation or decryption."""
        if len(key_bytes) != 32:
            raise ValueError(f"KEK version {version} must be exactly 32 bytes, got {len(key_bytes)}.")
        self._revoked_versions.discard(version)
        self._key_ring[version] = key_bytes

    def revoke_kek_version(self, version: str) -> None:
        """Immediately revokes a KEK version in memory, preventing unwrap operations."""
        self._revoked_versions.add(version)
        self._key_ring.pop(version, None)

    def generate_tenant_dek(self) -> bytes:
        """Generates a cryptographically secure 256-bit tenant Data Encryption Key."""
        return AESGCM.generate_key(bit_length=256)

    def wrap_dek(self, dek: bytes, version: Optional[str] = None) -> str:
        """Wraps (encrypts) a tenant DEK under the versioned master KEK using AES-256-GCM."""
        ver = version or self._current_kek_version
        if ver in self._revoked_versions or ver not in self._key_ring:
            raise InvalidKeyError(f"KEK version '{ver}' is not registered or is revoked.")

        kek = self._key_ring[ver]
        aesgcm = AESGCM(kek)
        nonce = os.urandom(12)  # 96-bit standard GCM nonce
        ct = aesgcm.encrypt(nonce, dek, ver.encode("utf-8"))

        nonce_b64 = base64.b64encode(nonce).decode("ascii")
        ct_b64 = base64.b64encode(ct).decode("ascii")
        return f"nexenv:{ver}:{nonce_b64}:{ct_b64}"

    def unwrap_dek(self, wrapped_bundle: str) -> bytes:
        """Unwraps (decrypts) a tenant DEK using the matching versioned master KEK."""
        parts = wrapped_bundle.split(":")
        if len(parts) != 4 or parts[0] != "nexenv":
            raise InvalidKeyError("Invalid wrapped DEK bundle format. Expected nexenv:<version>:<nonce>:<ct>")

        ver, nonce_b64, ct_b64 = parts[1], parts[2], parts[3]
        if ver in self._revoked_versions:
            raise InvalidKeyError(f"KEK version '{ver}' has been revoked.")
        if ver not in self._key_ring:
            raise InvalidKeyError(f"KEK version '{ver}' not found in active keyring.")

        kek = self._key_ring[ver]
        aesgcm = AESGCM(kek)
        try:
            nonce = base64.b64decode(nonce_b64.encode("ascii"))
            ct = base64.b64decode(ct_b64.encode("ascii"))
            return aesgcm.decrypt(nonce, ct, ver.encode("utf-8"))
        except InvalidTag:
            raise TamperedCredentialError("Wrapped tenant key ciphertext corrupted or tampered (InvalidTag).")
        except Exception as e:
            raise InvalidKeyError(f"Failed to unwrap DEK: {e}")

    def encrypt_credential(
        self,
        plaintext: str,
        tenant_dek: bytes,
        context: CredentialContext,
    ) -> str:
        """
        Encrypts a credential under the tenant DEK using AES-256-GCM (v2-only writes).
        Always binds canonical AAD (tenant, domain, provider, field, schema_version=v2).
        """
        if len(tenant_dek) != 32:
            raise ValueError(f"Tenant DEK must be 32 bytes, got {len(tenant_dek)}.")
        if context.schema_version != "v2":
            raise ValueError("DEC-004 enforces v2-only writes for new encrypted credentials.")

        aesgcm = AESGCM(tenant_dek)
        nonce = os.urandom(12)
        aad = context.to_aad_bytes()
        ct = aesgcm.encrypt(nonce, plaintext.encode("utf-8"), aad)

        nonce_b64 = base64.b64encode(nonce).decode("ascii")
        ct_b64 = base64.b64encode(ct).decode("ascii")
        return f"nexcred:v2:{nonce_b64}:{ct_b64}"

    def decrypt_credential_with_status(
        self,
        ciphertext_bundle: str,
        tenant_dek: bytes,
        context: CredentialContext,
        allow_legacy_v1_read: Optional[bool] = None,
    ) -> Tuple[str, bool]:
        """
        Decrypts v2 ciphertext enforcing canonical AAD, with optional audited temporary v1 dual-read (DEC-004).
        Returns `(plaintext, was_legacy_v1)`.
        """
        parts = ciphertext_bundle.split(":")
        if len(parts) != 4 or parts[0] != "nexcred":
            raise InvalidKeyError("Invalid credential ciphertext bundle format.")

        version, nonce_b64, ct_b64 = parts[1], parts[2], parts[3]
        aesgcm = AESGCM(tenant_dek)
        try:
            nonce = base64.b64decode(nonce_b64.encode("ascii"), validate=True)
            ct = base64.b64decode(ct_b64.encode("ascii"), validate=True)
        except Exception as exc:
            raise InvalidKeyError(f"Invalid credential ciphertext encoding: {exc}") from exc

        if version == "v2":
            aad = CredentialContext(
                tenant_id=context.tenant_id,
                domain=context.domain,
                provider=context.provider,
                field=context.field,
                schema_version="v2",
            ).to_aad_bytes()
            try:
                plaintext_bytes = aesgcm.decrypt(nonce, ct, aad)
                return plaintext_bytes.decode("utf-8"), False
            except InvalidTag:
                raise TamperedCredentialError("Credential ciphertext corrupted or tampered (InvalidTag; ciphertext or AAD mismatch).")

        if version == "v1":
            permit_v1 = self.allow_legacy_v1_read if allow_legacy_v1_read is None else allow_legacy_v1_read
            if not permit_v1:
                raise LegacyCiphertextRejectedError(
                    f"Legacy nexcred:v1 ciphertext rejected for tenant='{context.tenant_id}' "
                    f"provider='{context.provider}' (v1 dual-read disabled)."
                )
            logger.warning(
                "AUDIT: Reading legacy nexcred:v1 ciphertext under temporary DEC-004 compatibility "
                "(tenant=%s domain=%s provider=%s field=%s).",
                context.tenant_id,
                context.domain,
                context.provider,
                context.field,
            )
            try:
                plaintext_bytes = aesgcm.decrypt(nonce, ct, None)
                return plaintext_bytes.decode("utf-8"), True
            except InvalidTag:
                raise TamperedCredentialError("Legacy credential ciphertext corrupted or tampered (InvalidTag).")

        raise InvalidKeyError(f"Unsupported credential ciphertext version '{version}'.")

    def decrypt_credential(
        self,
        ciphertext_bundle: str,
        tenant_dek: bytes,
        context: CredentialContext,
        allow_legacy_v1_read: Optional[bool] = None,
    ) -> str:
        """Decrypts credential and returns plaintext string."""
        plaintext, _ = self.decrypt_credential_with_status(
            ciphertext_bundle=ciphertext_bundle,
            tenant_dek=tenant_dek,
            context=context,
            allow_legacy_v1_read=allow_legacy_v1_read,
        )
        return plaintext


# ---------------------------------------------------------------------------
# PostgreSQL Schema DDL (Phase 3A.3.1)
# ---------------------------------------------------------------------------

MODEL_MANAGER_POSTGRES_SCHEMA = """
-- PostgreSQL Production Schema for Nexus Model Manager & Tenant Isolation (Phase 3A.3.1)

-- 1. Tenant DEK Envelope Encryption Table (RLS Protected)
CREATE TABLE IF NOT EXISTS model_tenant_keys (
    tenant_id VARCHAR(64) PRIMARY KEY,
    wrapped_dek TEXT NOT NULL,
    kek_version VARCHAR(32) NOT NULL DEFAULT 'v1',
    created_at DOUBLE PRECISION NOT NULL,
    rotated_at DOUBLE PRECISION
);

-- 2. Tenant Provider Credentials (RLS Protected)
CREATE TABLE IF NOT EXISTS model_tenant_credentials (
    tenant_id VARCHAR(64) NOT NULL,
    provider VARCHAR(32) NOT NULL,
    encrypted_key TEXT NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (tenant_id, provider)
);

-- 3. Durable Tool Execution State Machine Table (RLS Protected)
CREATE TABLE IF NOT EXISTS model_tool_executions (
    tenant_id VARCHAR(64) NOT NULL,
    tool_execution_id VARCHAR(128) NOT NULL,
    tool_name VARCHAR(64) NOT NULL,
    arguments_hash VARCHAR(64) NOT NULL,
    status VARCHAR(32) NOT NULL, -- 'PENDING', 'EXECUTING', 'COMMITTED', 'FAILED', 'UNKNOWN'
    reconciliation_required BOOLEAN NOT NULL DEFAULT FALSE,
    result_payload JSONB,
    error_details TEXT,
    requires_human_approval BOOLEAN NOT NULL DEFAULT FALSE,
    approved_by VARCHAR(64),
    encrypted_arguments TEXT,
    session_id VARCHAR(256),
    agent_id VARCHAR(128),
    continuation_requested_by VARCHAR(256),
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    heartbeat_at DOUBLE PRECISION NOT NULL,
    executed_at DOUBLE PRECISION DEFAULT 0,
    PRIMARY KEY (tenant_id, tool_execution_id)
);

-- 4. Metered Model Usage Ledger (RLS Protected)
CREATE TABLE IF NOT EXISTS model_usage_ledger (
    id SERIAL PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL,
    model_id VARCHAR(128) NOT NULL,
    provider VARCHAR(32) NOT NULL,
    prompt_tokens INT NOT NULL,
    cached_tokens INT NOT NULL,
    completion_tokens INT NOT NULL,
    total_tokens INT NOT NULL,
    cost_usd DOUBLE PRECISION NOT NULL,
    created_at DOUBLE PRECISION NOT NULL
);

-- Graceful Schema Alterations for Upgrades (run before index creation)
DO $$
BEGIN
    ALTER TABLE model_tenant_keys ADD COLUMN IF NOT EXISTS kek_version VARCHAR(32) NOT NULL DEFAULT 'v1';
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS executed_at DOUBLE PRECISION DEFAULT 0;
    ALTER TABLE model_tool_executions ALTER COLUMN executed_at DROP NOT NULL;
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS reconciliation_required BOOLEAN NOT NULL DEFAULT FALSE;
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS error_details TEXT;
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS requires_human_approval BOOLEAN NOT NULL DEFAULT FALSE;
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS approved_by VARCHAR(64);
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS created_at DOUBLE PRECISION DEFAULT 0;
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS updated_at DOUBLE PRECISION DEFAULT 0;
    ALTER TABLE model_tool_executions ADD COLUMN IF NOT EXISTS heartbeat_at DOUBLE PRECISION DEFAULT 0;
EXCEPTION
    WHEN duplicate_column OR undefined_column THEN NULL;
END
$$;

-- Indexes for performance and reconciliation
CREATE INDEX IF NOT EXISTS idx_model_usage_tenant ON model_usage_ledger(tenant_id, created_at);
CREATE INDEX IF NOT EXISTS idx_model_tool_exec_status ON model_tool_executions(tenant_id, status);
CREATE INDEX IF NOT EXISTS idx_model_tool_heartbeat ON model_tool_executions(status, heartbeat_at);
CREATE INDEX IF NOT EXISTS idx_model_tool_reconcile ON model_tool_executions(tenant_id, reconciliation_required);

-- Enable and FORCE Row-Level Security on ALL model tables
ALTER TABLE model_tenant_keys ENABLE ROW LEVEL SECURITY;
ALTER TABLE model_tenant_keys FORCE ROW LEVEL SECURITY;
ALTER TABLE model_tenant_credentials ENABLE ROW LEVEL SECURITY;
ALTER TABLE model_tenant_credentials FORCE ROW LEVEL SECURITY;
ALTER TABLE model_tool_executions ENABLE ROW LEVEL SECURITY;
ALTER TABLE model_tool_executions FORCE ROW LEVEL SECURITY;
ALTER TABLE model_usage_ledger ENABLE ROW LEVEL SECURITY;
ALTER TABLE model_usage_ledger FORCE ROW LEVEL SECURITY;

-- Recreate Strict RLS Policies for Tenant Isolation
DROP POLICY IF EXISTS tenant_isolation_keys_policy ON model_tenant_keys;
CREATE POLICY tenant_isolation_keys_policy ON model_tenant_keys
    FOR ALL
    USING (tenant_id = current_setting('app.current_tenant_id', true));

DROP POLICY IF EXISTS tenant_isolation_credentials_policy ON model_tenant_credentials;
CREATE POLICY tenant_isolation_credentials_policy ON model_tenant_credentials
    FOR ALL
    USING (tenant_id = current_setting('app.current_tenant_id', true));

DROP POLICY IF EXISTS tenant_isolation_tool_policy ON model_tool_executions;
CREATE POLICY tenant_isolation_tool_policy ON model_tool_executions
    FOR ALL
    USING (
        tenant_id = current_setting('app.current_tenant_id', true)
        OR current_user = 'nexus_maintenance'
    );

DROP POLICY IF EXISTS tenant_isolation_usage_policy ON model_usage_ledger;
CREATE POLICY tenant_isolation_usage_policy ON model_usage_ledger
    FOR ALL
    USING (tenant_id = current_setting('app.current_tenant_id', true));

-- Provision Unprivileged Application Role (No hardcoded credentials)
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'nexus_app') THEN
        CREATE ROLE nexus_app;
    END IF;
END
$$;

-- Least Privilege Permissions: DML only, no DDL/superuser
GRANT SELECT, INSERT, UPDATE, DELETE ON model_tenant_keys TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON model_tenant_credentials TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON model_tool_executions TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON model_usage_ledger TO nexus_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO nexus_app;
"""


# ---------------------------------------------------------------------------
# Model Manager Persistence Repository
# ---------------------------------------------------------------------------

class PostgresModelRepository:
    """
    Authoritative PostgreSQL-backed persistence repository for Model Manager.
    
    Security Contract:
    - Normal application connections authenticate directly as nexus_app (not via SET LOCAL ROLE from superuser).
    - Runtime identity assertions fail closed if session_user/current_user is superuser or has BYPASSRLS.
    - Tenant isolation is enforced via PostgreSQL Row-Level Security (FORCE ROW LEVEL SECURITY) on all tables.
    - Session state is sanitized on exit via RESET ALL.
    """

    def __init__(
        self,
        pg_uri: Optional[str] = None,
        master_kek: Optional[bytes] = None,
        kek_version: str = "v1",
        app_role: str = "nexus_app",
        kms_provider: Optional[KMSProvider] = None,
        wrapped_master_kek: Optional[bytes] = None,
        kms_key_resource_id: Optional[str] = None,
        enforce_runtime_identity: bool = True,
        maintenance_pg_uri: Optional[str] = None,
        authenticator: Optional[PrincipalAuthenticator] = None,
        use_pool: bool = True,
        pool_min_size: Optional[int] = None,
        pool_max_size: Optional[int] = None,
        pool_timeout: Optional[float] = None,
        wrapped_keks: Optional[Dict[str, Tuple[bytes, str]]] = None,
        bootstrap_keks_from_db: bool = False,
        allow_legacy_v1_read: Optional[bool] = None,
    ):
        if psycopg is None:
            raise ImportError("psycopg is required for PostgresModelRepository")

        self.pg_uri = pg_uri or get_runtime_db_url()
        self.redacted_uri = redact_db_url(self.pg_uri)
        self.maintenance_pg_uri = maintenance_pg_uri or get_maintenance_db_url()
        self.app_role = os.getenv("NEXUS_DB_APP_ROLE", app_role)
        env_name = (os.getenv("NEXUS_ENV") or os.getenv("ENVIRONMENT") or "").strip().lower()
        if authenticator is not None:
            self.authenticator = authenticator
        elif env_name in ("staging", "production", "prod"):
            self.authenticator = None
        else:
            self.authenticator = PrincipalAuthenticator.from_env_optional()
        self.use_pool = use_pool
        self.pool_min_size = pool_min_size if pool_min_size is not None else int(os.getenv("NEXUS_PG_POOL_MIN", "2"))
        self.pool_max_size = pool_max_size if pool_max_size is not None else int(os.getenv("NEXUS_PG_POOL_MAX", "20"))
        self.pool_timeout = pool_timeout if pool_timeout is not None else float(os.getenv("NEXUS_PG_POOL_TIMEOUT", "10.0"))
        self._pool: Optional[Any] = None

        if bootstrap_keks_from_db and kms_provider is None:
            raise KMSUnavailableError("bootstrap_keks_from_db=True requires a configured KMSProvider.")

        if enforce_runtime_identity:
            self.assert_runtime_identity()

        if use_pool and ConnectionPool is not None:
            pool = None
            try:
                pool = ConnectionPool(
                    self.pg_uri,
                    min_size=self.pool_min_size,
                    max_size=self.pool_max_size,
                    timeout=self.pool_timeout,
                    max_lifetime=1800.0,
                    max_idle=300.0,
                    reconnect_timeout=30.0,
                    check=ConnectionPool.check_connection,
                    open=True,
                    kwargs={"autocommit": False, "prepare_threshold": None},
                )
                pool.wait(timeout=self.pool_timeout)
                self._pool = pool
            except Exception as exc:
                if pool is not None:
                    try:
                        pool.close()
                    except Exception:
                        pass
                self._pool = None
                raise RuntimeDatabaseIdentityError(
                    f"Model repository pool initialization failed ({self.redacted_uri}): {redact_exception_message(exc)}"
                ) from exc

        try:
            loaded_wrapped_keks = wrapped_keks
            loaded_revoked: set[str] = set()
            loaded_active_version = kek_version
            if bootstrap_keks_from_db:
                loaded_wrapped_keks, loaded_revoked, db_active = self._fetch_db_kek_versions()
                if db_active:
                    loaded_active_version = db_active

            self.crypto = EnvelopeEncryptionEngine(
                master_kek=master_kek,
                kek_version=loaded_active_version,
                kms_provider=kms_provider,
                wrapped_master_kek=wrapped_master_kek,
                kms_key_resource_id=kms_key_resource_id,
                wrapped_keks=loaded_wrapped_keks,
                revoked_kek_versions=loaded_revoked,
                allow_legacy_v1_read=allow_legacy_v1_read,
            )
        except Exception:
            self.close()
            raise

    @classmethod
    def for_maintenance_only(cls, maintenance_pg_uri: str) -> "PostgresModelRepository":
        """Constructs a least-privilege maintenance repository without KEK or app credentials."""
        inst = cls.__new__(cls)
        inst.pg_uri = maintenance_pg_uri
        inst.redacted_uri = redact_db_url(maintenance_pg_uri)
        inst.maintenance_pg_uri = maintenance_pg_uri
        inst.app_role = "nexus_maintenance"
        inst.authenticator = None
        inst.use_pool = False
        inst._pool = None
        inst.crypto = None
        inst.enforce_runtime_identity = False
        return inst

    def _fetch_db_kek_versions(self) -> Tuple[Dict[str, Tuple[bytes, str]], set[str], Optional[str]]:
        wrapped_map: Dict[str, Tuple[bytes, str]] = {}
        revoked: set[str] = set()
        active_ver: Optional[str] = None
        with self._checkout_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT kek_version, kms_key_id, wrapped_kek_b64, status FROM nexus_kek_versions ORDER BY created_at ASC;"
                )
                for ver, key_id, wrapped_b64, st in cur.fetchall():
                    if st == "REVOKED":
                        revoked.add(ver)
                        continue
                    wrapped_map[ver] = (base64.b64decode(wrapped_b64.encode("ascii")), key_id)
                    if st == "ACTIVE":
                        active_ver = ver
        if not wrapped_map:
            raise InvalidKeyError("No ACTIVE/RETIRED KEK versions registered in nexus_kek_versions.")
        return wrapped_map, revoked, active_ver

    def register_kek_version(
        self,
        kek_version: str,
        kms_provider_name: str,
        kms_key_id: str,
        wrapped_kek_bytes: bytes,
        kms_key_version: Optional[str] = None,
        status: str = "ACTIVE",
        maintenance_uri: Optional[str] = None,
    ) -> None:
        """Persists a KMS-wrapped KEK version into nexus_kek_versions using maintenance identity."""
        wrapped_b64 = base64.b64encode(wrapped_kek_bytes).decode("ascii")
        now = time.time()
        with self.privileged_service_context("kek_version_registry", maintenance_uri=maintenance_uri) as cur:
            if status == "ACTIVE":
                cur.execute(
                    "UPDATE nexus_kek_versions SET status = 'RETIRED', rotated_at = %s WHERE status = 'ACTIVE' AND kek_version != %s;",
                    (now, kek_version),
                )
            cur.execute(
                """
                INSERT INTO nexus_kek_versions
                (kek_version, kms_provider, kms_key_id, kms_key_version, wrapped_kek_b64, status, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (kek_version) DO UPDATE SET
                    kms_provider = EXCLUDED.kms_provider,
                    kms_key_id = EXCLUDED.kms_key_id,
                    kms_key_version = EXCLUDED.kms_key_version,
                    wrapped_kek_b64 = EXCLUDED.wrapped_kek_b64,
                    status = EXCLUDED.status;
                """,
                (kek_version, kms_provider_name, kms_key_id, kms_key_version, wrapped_b64, status, now),
            )

    def revoke_kek_version_in_db(self, kek_version: str, maintenance_uri: Optional[str] = None) -> None:
        """Marks a KEK version REVOKED in DB and evicts it from local keyring."""
        with self.privileged_service_context("kek_version_revocation", maintenance_uri=maintenance_uri) as cur:
            cur.execute(
                "UPDATE nexus_kek_versions SET status = 'REVOKED', rotated_at = %s WHERE kek_version = %s;",
                (time.time(), kek_version),
            )
            cur.execute(
                """
                INSERT INTO nexus_maintenance_audit_log
                (service_name, operation, target_tenant_id, records_affected, status, details, executed_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s);
                """,
                ("kek_version_revocation", "revoke_kek_version", None, 1, "SUCCESS", json.dumps({"kek_version": kek_version}), time.time()),
            )
        self.crypto.revoke_kek_version(kek_version)

    def close(self) -> None:
        if self._pool is not None:
            self._pool.close()
            self._pool = None

    @property
    def pool_stats(self) -> Dict[str, Any]:
        return self._pool.get_stats() if self._pool is not None else {}

    def __repr__(self) -> str:
        return f"<PostgresModelRepository uri={self.redacted_uri!r} app_role={self.app_role!r}>"

    def assert_runtime_identity(self) -> None:
        """Verifies that the connected database role conforms strictly to unprivileged runtime contract."""
        try:
            with self._get_connection() as conn:
                verify_runtime_identity(conn)
        except RuntimeDatabaseIdentityError:
            raise
        except Exception as exc:
            raise RuntimeDatabaseIdentityError(
                f"Runtime database identity check failed ({self.redacted_uri}): {redact_exception_message(exc)}"
            ) from exc

    def _get_connection(self):
        return psycopg.connect(self.pg_uri, autocommit=False)

    @contextmanager
    def _checkout_connection(self):
        if "_get_connection" in self.__dict__ or self._get_connection.__func__ is not PostgresModelRepository._get_connection:
            conn = self._get_connection()
            try:
                yield conn
            finally:
                if hasattr(conn, "closed") and not conn.closed:
                    conn.close()
        elif self._pool is not None:
            with self._pool.connection() as conn:
                yield conn
        else:
            conn = psycopg.connect(self.pg_uri, autocommit=False)
            try:
                yield conn
            finally:
                if hasattr(conn, "closed") and not conn.closed:
                    conn.close()

    @contextmanager
    def tenant_context(self, tenant_id: str):
        """
        Enforces least-privileged application role and Row-Level Security for a specific tenant.
        PgBouncer transaction-pool safe: sets local tenant GUC inside explicit transaction
        and cleanses session state on exit via RESET ALL.
        """
        if not tenant_id or not isinstance(tenant_id, str) or not tenant_id.strip():
            raise TenantAuthorizationError("A non-empty authenticated tenant_id is required for database operations.")

        with self._checkout_connection() as conn:
            try:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SELECT set_config('app.current_tenant_id', %s, true);", (tenant_id,))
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

    @contextmanager
    def privileged_service_context(self, service_name: str, maintenance_uri: Optional[str] = None):
        """
        Audited privileged context for platform-level maintenance daemons (e.g. tool crash recovery).
        Requires dedicated nexus_maintenance credentials. Cleanses session state on exit via RESET ALL.
        """
        maint_uri = maintenance_uri or self.maintenance_pg_uri or get_maintenance_db_url(required=True)
        from src.core.db_config import assert_scratch_db_marker_on_connection, validate_test_db_url_if_destructive

        maint_uri, is_destructive_test = validate_test_db_url_if_destructive(
            maint_uri, label="NEXUS_DB_TEST_MAINT_URL"
        )
        logger.info(f"AUDIT: Entering privileged maintenance context for '{service_name}'")
        try:
            conn = psycopg.connect(maint_uri, autocommit=False)
        except Exception as exc:
            raise MaintenanceAuthorizationError(
                f"Maintenance connection failed for '{service_name}' ({redact_db_url(maint_uri)}): "
                f"{redact_exception_message(exc)}"
            ) from exc
        try:
            if is_destructive_test:
                assert_scratch_db_marker_on_connection(conn)
            verify_maintenance_identity(conn)
            with conn.transaction():
                with conn.cursor(row_factory=dict_row) as cur:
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
            logger.info(f"AUDIT: Exited privileged maintenance context for '{service_name}'")

    # -----------------------------------------------------------------------
    # Task 1 & 2: Credential Vault & Envelope Encryption with RLS
    # -----------------------------------------------------------------------

    def store_tenant_credential(self, tenant_id: str, provider: str, raw_api_key: str) -> None:
        """Stores a provider credential encrypted under the tenant's envelope-wrapped DEK using nexcred:v2 AAD."""
        with self.tenant_context(tenant_id) as cur:
            cur.execute("SELECT wrapped_dek, kek_version FROM model_tenant_keys WHERE tenant_id = %s;", (tenant_id,))
            row = cur.fetchone()
            if row:
                wrapped_dek, _ = row
                dek = self.crypto.unwrap_dek(wrapped_dek)
            else:
                dek = self.crypto.generate_tenant_dek()
                wrapped_dek = self.crypto.wrap_dek(dek)
                cur.execute(
                    """
                    INSERT INTO model_tenant_keys (tenant_id, wrapped_dek, kek_version, created_at)
                    VALUES (%s, %s, %s, %s);
                    """,
                    (tenant_id, wrapped_dek, self.crypto.current_kek_version, time.time()),
                )

            ctx = CredentialContext(tenant_id=tenant_id, domain="model", provider=provider, field="api_key", schema_version="v2")
            encrypted_key = self.crypto.encrypt_credential(raw_api_key, dek, context=ctx)

            cur.execute(
                """
                INSERT INTO model_tenant_credentials (tenant_id, provider, encrypted_key, updated_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (tenant_id, provider) DO UPDATE
                SET encrypted_key = EXCLUDED.encrypted_key, updated_at = EXCLUDED.updated_at;
                """,
                (tenant_id, provider, encrypted_key, time.time()),
            )

    def get_tenant_credential(
        self,
        tenant_id: str,
        provider: str,
        reencrypt_legacy_v1: bool = False,
    ) -> Optional[str]:
        """Retrieves and decrypts a tenant credential under RLS enforcement (v2 + audited legacy v1 read)."""
        with self.tenant_context(tenant_id) as cur:
            cur.execute("SELECT wrapped_dek FROM model_tenant_keys WHERE tenant_id = %s;", (tenant_id,))
            key_row = cur.fetchone()
            if not key_row:
                return None

            dek = self.crypto.unwrap_dek(key_row[0])

            cur.execute(
                "SELECT encrypted_key FROM model_tenant_credentials WHERE tenant_id = %s AND provider = %s;",
                (tenant_id, provider),
            )
            cred_row = cur.fetchone()
            if not cred_row:
                return None

            ctx = CredentialContext(tenant_id=tenant_id, domain="model", provider=provider, field="api_key", schema_version="v2")
            plaintext, was_legacy_v1 = self.crypto.decrypt_credential_with_status(cred_row[0], dek, context=ctx)
            if was_legacy_v1 and reencrypt_legacy_v1:
                new_ct = self.crypto.encrypt_credential(plaintext, dek, context=ctx)
                cur.execute(
                    "UPDATE model_tenant_credentials SET encrypted_key = %s, updated_at = %s WHERE tenant_id = %s AND provider = %s;",
                    (new_ct, time.time(), tenant_id, provider),
                )
            return plaintext

    def get_tenant_credential_metadata(self, tenant_id: str, provider: str) -> Optional[Dict[str, Any]]:
        """Returns non-secret credential metadata for control-plane inspection."""
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT c.provider, split_part(c.encrypted_key, ':', 2) AS ciphertext_version,
                       c.updated_at, k.kek_version
                FROM model_tenant_credentials c
                LEFT JOIN model_tenant_keys k ON c.tenant_id = k.tenant_id
                WHERE c.tenant_id = %s AND c.provider = %s;
                """,
                (tenant_id, provider),
            )
            row = cur.fetchone()
            if not row:
                return None
            return {
                "provider": row[0],
                "configured": True,
                "ciphertext_version": row[1],
                "updated_at": row[2],
                "kek_version": row[3],
            }

    def delete_tenant_credential(self, tenant_id: str, provider: str) -> bool:
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                "DELETE FROM model_tenant_credentials WHERE tenant_id = %s AND provider = %s;",
                (tenant_id, provider),
            )
            return cur.rowcount > 0

    def revoke_tenant_keys(self, tenant_id: str) -> None:
        """
        Cryptographic Eradication: Deleting the wrapped DEK instantly renders all
        stored credentials for that tenant permanently unrecoverable.
        """
        with self.tenant_context(tenant_id) as cur:
            cur.execute("DELETE FROM model_tenant_credentials WHERE tenant_id = %s;", (tenant_id,))
            cur.execute("DELETE FROM model_tenant_keys WHERE tenant_id = %s;", (tenant_id,))

    def rotate_master_kek(
        self,
        old_version: str,
        new_version: str,
        new_kek: bytes,
        tenant_id: Optional[str] = None,
        maintenance_uri: Optional[str] = None,
        batch_size: int = 100,
        fail_after_count: Optional[int] = None,
    ) -> int:
        """
        Transactionally re-wraps tenant DEKs under a new Master KEK with checkpointing
        and durable audit entries in nexus_maintenance_audit_log.
        Never uses autocommit=True or superuser bypass on runtime data.
        """
        self.crypto.add_kek(new_version, new_kek)
        re_wrapped_count = 0
        now = time.time()

        if tenant_id:
            with self.tenant_context(tenant_id) as cur:
                cur.execute(
                    "SELECT tenant_id, wrapped_dek FROM model_tenant_keys WHERE kek_version = %s AND tenant_id = %s FOR UPDATE;",
                    (old_version, tenant_id),
                )
                rows = cur.fetchall()
                for t_id, old_wrapped in rows:
                    dek = self.crypto.unwrap_dek(old_wrapped)
                    new_wrapped = self.crypto.wrap_dek(dek, version=new_version)
                    cur.execute(
                        "UPDATE model_tenant_keys SET wrapped_dek = %s, kek_version = %s, rotated_at = %s WHERE tenant_id = %s;",
                        (new_wrapped, new_version, time.time(), t_id),
                    )
                    re_wrapped_count += 1
                    if fail_after_count is not None and re_wrapped_count >= fail_after_count:
                        raise RuntimeError("Simulated KEK rotation interruption inside tenant transaction.")
                cur.execute(
                    """
                    INSERT INTO nexus_maintenance_audit_log
                    (service_name, operation, target_tenant_id, records_affected, status, details, executed_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s);
                    """,
                    ("kek_rotation_service", "tenant_kek_rotation", tenant_id, re_wrapped_count, "SUCCESS",
                     json.dumps({"old_version": old_version, "new_version": new_version}), now),
                )
        else:
            job_id = f"kek-rot-{old_version}-to-{new_version}-{int(now * 1000)}"
            res = self.rotate_master_kek_resumable(
                job_id=job_id,
                old_version=old_version,
                new_version=new_version,
                new_kek=new_kek,
                maintenance_uri=maintenance_uri,
                batch_size=batch_size,
                fail_after_count=fail_after_count,
            )
            re_wrapped_count = res["re_wrapped_count"]

        self.crypto._current_kek_version = new_version
        logger.info(f"Master KEK rotated from {old_version} to {new_version}. {re_wrapped_count} DEKs re-wrapped.")
        return re_wrapped_count

    def rotate_master_kek_resumable(
        self,
        job_id: str,
        old_version: str,
        new_version: str,
        new_kek: bytes,
        maintenance_uri: Optional[str] = None,
        batch_size: int = 100,
        fail_after_count: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Resumable batched cross-tenant DEK re-wrapping under nexus_maintenance least privilege.
        Each batch commits atomically alongside progress in nexus_kek_rotation_jobs.
        """
        self.crypto.add_kek(new_version, new_kek)
        total_processed = 0
        now = time.time()

        with self.privileged_service_context("kek_rotation_job_init", maintenance_uri=maintenance_uri) as cur:
            cur.execute("SELECT status, processed_tenants FROM nexus_kek_rotation_jobs WHERE job_id = %s FOR UPDATE;", (job_id,))
            existing = cur.fetchone()
            if existing and existing["status"] == "COMPLETED":
                return {"job_id": job_id, "status": "COMPLETED", "re_wrapped_count": 0}
            cur.execute(
                "SELECT count(*) AS cnt FROM model_tenant_keys WHERE kek_version = %s;",
                (old_version,),
            )
            remaining = int(cur.fetchone()["cnt"])
            if not existing:
                cur.execute(
                    """
                    INSERT INTO nexus_kek_rotation_jobs
                    (job_id, old_kek_version, new_kek_version, status, total_tenants, processed_tenants, started_at, updated_at)
                    VALUES (%s, %s, %s, 'RUNNING', %s, 0, %s, %s);
                    """,
                    (job_id, old_version, new_version, remaining, now, now),
                )
            else:
                cur.execute(
                    "UPDATE nexus_kek_rotation_jobs SET status = 'RUNNING', error_message = NULL, updated_at = %s WHERE job_id = %s;",
                    (now, job_id),
                )

        try:
            while True:
                batch_done = 0
                last_tid = None
                with self.privileged_service_context("kek_rotation_batch", maintenance_uri=maintenance_uri) as cur:
                    cur.execute(
                        """
                        SELECT tenant_id, wrapped_dek FROM model_tenant_keys
                        WHERE kek_version = %s
                        ORDER BY tenant_id ASC
                        LIMIT %s
                        FOR UPDATE SKIP LOCKED;
                        """,
                        (old_version, batch_size),
                    )
                    rows = cur.fetchall()
                    if not rows:
                        cur.execute(
                            "UPDATE nexus_kek_rotation_jobs SET status = 'COMPLETED', completed_at = %s, updated_at = %s WHERE job_id = %s;",
                            (time.time(), time.time(), job_id),
                        )
                        cur.execute(
                            """
                            INSERT INTO nexus_maintenance_audit_log
                            (service_name, operation, target_tenant_id, records_affected, status, details, executed_at)
                            VALUES (%s, %s, %s, %s, %s, %s, %s);
                            """,
                            ("kek_rotation_service", "cross_tenant_kek_rotation", None, total_processed, "SUCCESS",
                             json.dumps({"job_id": job_id, "old_version": old_version, "new_version": new_version}), time.time()),
                        )
                        break

                    for r in rows:
                        t_id = r["tenant_id"] if isinstance(r, dict) else r[0]
                        old_wrapped = r["wrapped_dek"] if isinstance(r, dict) else r[1]
                        dek = self.crypto.unwrap_dek(old_wrapped)
                        new_wrapped = self.crypto.wrap_dek(dek, version=new_version)
                        cur.execute(
                            "UPDATE model_tenant_keys SET wrapped_dek = %s, kek_version = %s, rotated_at = %s WHERE tenant_id = %s;",
                            (new_wrapped, new_version, time.time(), t_id),
                        )
                        batch_done += 1
                        last_tid = t_id
                        if fail_after_count is not None and (total_processed + batch_done) >= fail_after_count:
                            raise RuntimeError("Simulated mid-rotation interruption; transactional batch rolled back cleanly.")

                    total_processed += batch_done
                    cur.execute(
                        """
                        UPDATE nexus_kek_rotation_jobs
                        SET processed_tenants = processed_tenants + %s, last_tenant_id = %s, updated_at = %s
                        WHERE job_id = %s;
                        """,
                        (batch_done, last_tid, time.time(), job_id),
                    )
        except Exception as exc:
            with self.privileged_service_context("kek_rotation_failure_record", maintenance_uri=maintenance_uri) as cur:
                cur.execute(
                    "UPDATE nexus_kek_rotation_jobs SET status = 'FAILED', error_message = %s, updated_at = %s WHERE job_id = %s;",
                    (redact_exception_message(exc), time.time(), job_id),
                )
                cur.execute(
                    """
                    INSERT INTO nexus_maintenance_audit_log
                    (service_name, operation, target_tenant_id, records_affected, status, details, executed_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s);
                    """,
                    ("kek_rotation_service", "cross_tenant_kek_rotation", None, total_processed, "FAILED",
                     json.dumps({"job_id": job_id, "error": redact_exception_message(exc)}), time.time()),
                )
            raise

        self.crypto._current_kek_version = new_version
        return {"job_id": job_id, "status": "COMPLETED", "re_wrapped_count": total_processed}

    # -----------------------------------------------------------------------
    # Task 3: Tool Execution State Machine
    # -----------------------------------------------------------------------

    def _require_authenticator(self) -> PrincipalAuthenticator:
        """Fails closed if no cryptographic authentication boundary is configured."""
        if self.authenticator is None:
            raise AuthenticationBoundaryNotConfiguredError(
                "No authentication boundary configured (NEXUS_JWT_SIGNING_KEY / PrincipalAuthenticator absent). "
                "Human-approved actions and principal-bound operations fail closed."
            )
        return self.authenticator

    def register_tool_execution(
        self,
        tenant_id: str,
        tool_execution_id: str,
        tool_name: str,
        arguments: Dict[str, Any],
        requires_human_approval: bool = False,
        requested_by: Optional[str] = None,
        request_token: Optional[str] = None,
        approval_ttl_sec: Optional[float] = None,
        session_id: Optional[str] = None,
        agent_id: Optional[str] = None,
    ) -> bool:
        """
        Registers execution intent.

        Security Contract:
        - When requires_human_approval=True, requester identity MUST be derived from a verified
          cryptographic request_token (raw caller-supplied requested_by strings are rejected).
        - State Transitions:
          - If new: creates record with PENDING (or PENDING_APPROVAL) status. Returns True.
          - If exists with same args and COMMITTED: returns False (duplicate committed, already executed).
          - If exists with same args and EXECUTING: raises ConcurrentToolExecutionError.
          - If exists with same args and UNKNOWN: raises AmbiguousToolExecutionError (requires reconciliation).
          - If exists with conflicting args or tool name: raises ConflictingToolExecutionError.
          - If exists in terminal approval states (REJECTED, CANCELLED, EXPIRED): raises InvalidStateTransitionError.
        """
        verified_requester: Optional[str] = requested_by
        if requires_human_approval:
            auth = self._require_authenticator()
            if not request_token:
                raise UnauthorizedApproverError(
                    "Human-approved tool registrations require a verified request_token; "
                    "unverified requested_by strings are not accepted."
                )
            req_principal = auth.verify_token(
                request_token,
                expected_tenant_id=tenant_id,
                required_any_permission=("tool:execute", "tool:request"),
            )
            verified_requester = req_principal.principal_id
        elif request_token is not None:
            auth = self._require_authenticator()
            req_principal = auth.verify_token(
                request_token,
                expected_tenant_id=tenant_id,
                required_any_permission=("tool:execute", "tool:request"),
            )
            verified_requester = req_principal.principal_id

        if approval_ttl_sec is not None and approval_ttl_sec <= 0:
            raise ValueError("approval_ttl_sec must be strictly positive when specified.")

        canonical_args_json = json.dumps(arguments, sort_keys=True)
        args_hash = hashlib.sha256(canonical_args_json.encode("utf-8")).hexdigest()
        now = time.time()
        expires_at = (now + approval_ttl_sec) if approval_ttl_sec is not None else None
        expired_in_db = False
        clean_session_id = (session_id or "").strip() or None
        clean_agent_id = (agent_id or "").strip() or None

        with self.tenant_context(tenant_id) as cur:
            encrypted_args: Optional[str] = None
            if self.crypto is not None:
                cur.execute("SELECT wrapped_dek FROM model_tenant_keys WHERE tenant_id = %s;", (tenant_id,))
                key_row = cur.fetchone()
                if key_row:
                    dek = self.crypto.unwrap_dek(key_row[0])
                else:
                    dek = self.crypto.generate_tenant_dek()
                    wrapped_dek = self.crypto.wrap_dek(dek)
                    cur.execute(
                        """
                        INSERT INTO model_tenant_keys (tenant_id, wrapped_dek, kek_version, created_at)
                        VALUES (%s, %s, %s, %s);
                        """,
                        (tenant_id, wrapped_dek, self.crypto.current_kek_version, now),
                    )
                arg_ctx = CredentialContext(
                    tenant_id=tenant_id,
                    domain="tool_execution",
                    provider=tool_execution_id,
                    field="arguments",
                    schema_version="v2",
                )
                encrypted_args = self.crypto.encrypt_credential(canonical_args_json, dek, context=arg_ctx)

            cur.execute(
                """
                SELECT status, tool_name, arguments_hash, reconciliation_required, requires_human_approval, approval_expires_at
                FROM model_tool_executions
                WHERE tool_execution_id = %s
                FOR UPDATE;
                """,
                (tool_execution_id,),
            )
            existing = cur.fetchone()
            if existing:
                status, existing_tool, existing_hash, reconcile_req, existing_req_approval, existing_expires_at = existing

                # Reject same ID with different arguments or tool name
                if existing_tool != tool_name or existing_hash != args_hash:
                    raise ConflictingToolExecutionError(
                        f"Execution ID '{tool_execution_id}' was already registered with conflicting arguments "
                        f"(Tool: {existing_tool} vs {tool_name}). Execution rejected."
                    )

                if status == "COMMITTED":
                    return False  # Already executed and committed

                if status == "EXECUTING":
                    raise ConcurrentToolExecutionError(
                        f"Execution ID '{tool_execution_id}' is currently in-flight by another worker. "
                        "Concurrent duplicate execution prevented."
                    )

                if status == "UNKNOWN" or reconcile_req:
                    raise AmbiguousToolExecutionError(
                        f"Execution ID '{tool_execution_id}' is in UNKNOWN state. "
                        "Manual or automatic reconciliation is required before retry."
                    )

                if status == "PENDING_APPROVAL":
                    if existing_expires_at is not None and now > existing_expires_at:
                        cur.execute(
                            "UPDATE model_tool_executions SET status = 'EXPIRED', updated_at = %s WHERE tool_execution_id = %s;",
                            (now, tool_execution_id),
                        )
                        expired_in_db = True
                    else:
                        return True

                elif status == "PENDING":
                    if requires_human_approval:
                        cur.execute(
                            """
                            UPDATE model_tool_executions
                            SET status = 'PENDING_APPROVAL',
                                requires_human_approval = TRUE,
                                requested_by = COALESCE(%s, requested_by),
                                approval_expires_at = COALESCE(%s, approval_expires_at),
                                encrypted_arguments = COALESCE(encrypted_arguments, %s),
                                session_id = COALESCE(session_id, %s),
                                agent_id = COALESCE(agent_id, %s),
                                updated_at = %s
                            WHERE tool_execution_id = %s AND status = 'PENDING';
                            """,
                            (verified_requester, expires_at, encrypted_args, clean_session_id, clean_agent_id, now, tool_execution_id),
                        )
                    elif clean_session_id is not None or clean_agent_id is not None:
                        cur.execute(
                            """
                            UPDATE model_tool_executions
                            SET session_id = COALESCE(session_id, %s),
                                agent_id = COALESCE(agent_id, %s),
                                encrypted_arguments = COALESCE(encrypted_arguments, %s),
                                updated_at = %s
                            WHERE tool_execution_id = %s AND status = 'PENDING';
                            """,
                            (clean_session_id, clean_agent_id, encrypted_args, now, tool_execution_id),
                        )
                    return True

                elif status == "FAILED":
                    retry_status = "PENDING_APPROVAL" if requires_human_approval else "PENDING"
                    cur.execute(
                        """
                        UPDATE model_tool_executions
                        SET status = %s,
                            reconciliation_required = FALSE,
                            execution_nonce = NULL,
                            requires_human_approval = %s,
                            requested_by = COALESCE(%s, requested_by),
                            approval_expires_at = COALESCE(%s, approval_expires_at),
                            updated_at = %s
                        WHERE tool_execution_id = %s AND status = 'FAILED';
                        """,
                        (
                            retry_status,
                            requires_human_approval,
                            verified_requester,
                            expires_at,
                            now,
                            tool_execution_id,
                        ),
                    )
                    return True

                elif status in ("REJECTED", "CANCELLED", "EXPIRED"):
                    raise InvalidStateTransitionError(
                        f"Execution ID '{tool_execution_id}' cannot be re-registered: terminal status is '{status}'."
                    )
            else:
                # Register intent with initial status
                initial_status = "PENDING_APPROVAL" if requires_human_approval else "PENDING"
                cur.execute(
                    """
                    INSERT INTO model_tool_executions
                    (tenant_id, tool_execution_id, tool_name, arguments_hash, status,
                     reconciliation_required, requires_human_approval, requested_by,
                     approval_expires_at, encrypted_arguments, session_id, agent_id,
                     created_at, updated_at, heartbeat_at, executed_at)
                    VALUES (%s, %s, %s, %s, %s, FALSE, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
                    """,
                    (
                        tenant_id,
                        tool_execution_id,
                        tool_name,
                        args_hash,
                        initial_status,
                        requires_human_approval,
                        verified_requester,
                        expires_at,
                        encrypted_args,
                        clean_session_id,
                        clean_agent_id,
                        now,
                        now,
                        now,
                        now,
                    ),
                )
                return True

        if expired_in_db:
            raise ApprovalExpiredError(
                f"Execution ID '{tool_execution_id}' was registered for approval but has expired."
            )
        return True

    def approve_tool_execution(
        self,
        tenant_id: str,
        tool_execution_id: str,
        approval_token: str,
        expected_tool_name: Optional[str] = None,
        expected_arguments: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Consumes a human approval request, transitioning status from PENDING_APPROVAL to PENDING.

        Enforces:
        - Cryptographic authentication boundary MUST be configured (fails closed otherwise).
        - Approver identity derived strictly from verified approval_token (never caller-supplied string).
        - Principal must match tenant_id and hold 'tool:approve' permission.
        - Unconditional separation of duties: verified approver cannot match requested_by.
        - Replay prevention: cannot approve already approved/executing/committed execution.
        - Expiration: rejects if current time exceeds approval_expires_at.
        - Canonical fingerprinting: validates expected_tool_name and expected_arguments hash.
        - Terminal states (REJECTED, CANCELLED, EXPIRED) reject approval.
        """
        auth = self._require_authenticator()
        principal = auth.verify_token(
            approval_token,
            expected_tenant_id=tenant_id,
            required_permission="tool:approve",
        )
        approver_id = principal.principal_id

        now = time.time()
        is_expired = False
        expired_msg = ""
        updated_record = None

        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT status, tool_name, arguments_hash, requested_by, approval_expires_at
                FROM model_tool_executions
                WHERE tool_execution_id = %s
                FOR UPDATE;
                """,
                (tool_execution_id,),
            )
            row = cur.fetchone()
            if not row:
                raise ModelPersistenceError(f"Tool execution '{tool_execution_id}' does not exist for tenant '{tenant_id}'.")

            status, tool_name, arguments_hash, requested_by, approval_expires_at = row

            if status in ("PENDING", "EXECUTING", "COMMITTED"):
                raise ApprovalReplayError(
                    f"Approval replay rejected: tool execution '{tool_execution_id}' is already in status '{status}'."
                )

            if status == "EXPIRED":
                raise ApprovalExpiredError(
                    f"Approval rejected: tool execution '{tool_execution_id}' has already expired."
                )

            if status in ("REJECTED", "CANCELLED"):
                raise InvalidStateTransitionError(
                    f"Cannot approve tool execution '{tool_execution_id}': status is '{status}'."
                )

            if status != "PENDING_APPROVAL":
                raise InvalidStateTransitionError(
                    f"Cannot approve tool execution '{tool_execution_id}': status is '{status}' (expected PENDING_APPROVAL)."
                )

            # Check expiration
            if approval_expires_at is not None and now > approval_expires_at:
                cur.execute(
                    "UPDATE model_tool_executions SET status = 'EXPIRED', updated_at = %s WHERE tool_execution_id = %s;",
                    (now, tool_execution_id),
                )
                is_expired = True
                expired_msg = (
                    f"Approval expired for execution '{tool_execution_id}': "
                    f"expired at {approval_expires_at:.2f}, current time is {now:.2f}."
                )
            else:
                # Unconditional separation of duties enforcement
                if not requested_by or not requested_by.strip():
                    raise UnauthorizedApproverError(
                        f"Execution '{tool_execution_id}' lacks a verified requester identity; "
                        "cannot enforce separation of duties (failing closed)."
                    )
                if approver_id == requested_by.strip():
                    raise UnauthorizedApproverError(
                        f"Separation of duties violation: authenticated approver '{approver_id}' "
                        f"cannot approve own request (requested_by '{requested_by}')."
                    )

                # Expected tool name validation
                if expected_tool_name and expected_tool_name != tool_name:
                    raise ConflictingToolExecutionError(
                        f"Approval tool name mismatch: expected '{expected_tool_name}', got registered tool '{tool_name}'."
                    )

                # Canonical arguments fingerprint validation
                if expected_arguments is not None:
                    exp_hash = hashlib.sha256(json.dumps(expected_arguments, sort_keys=True).encode("utf-8")).hexdigest()
                    if exp_hash != arguments_hash:
                        raise ConflictingToolExecutionError(
                            f"Approval arguments mismatch: supplied arguments do not match registered hash {arguments_hash}."
                        )

                # Atomic consumption: PENDING_APPROVAL -> PENDING
                cur.execute(
                    """
                    UPDATE model_tool_executions
                    SET status = 'PENDING', approved_by = %s, approved_at = %s,
                        approval_token_jti = %s, updated_at = %s
                    WHERE tool_execution_id = %s AND status = 'PENDING_APPROVAL'
                    RETURNING tool_execution_id, tool_name, status, approved_by, approved_at, approval_token_jti;
                    """,
                    (approver_id, now, principal.token_jti, now, tool_execution_id),
                )
                updated = cur.fetchone()
                if not updated:
                    raise ApprovalReplayError(
                        f"Concurrent approval detected: tool execution '{tool_execution_id}' could not be transitioned to PENDING."
                    )

                updated_record = {
                    "tool_execution_id": updated[0],
                    "tool_name": updated[1],
                    "status": updated[2],
                    "approved_by": updated[3],
                    "approved_at": updated[4],
                    "approval_token_jti": updated[5],
                    "auth_method": principal.auth_method,
                }

        if is_expired:
            raise ApprovalExpiredError(expired_msg)

        return updated_record

    def reject_tool_execution(
        self,
        tenant_id: str,
        tool_execution_id: str,
        approval_token: str,
        reason: str = "Rejected by reviewer",
    ) -> None:
        """Transitions execution from PENDING_APPROVAL to REJECTED using verified reviewer token."""
        auth = self._require_authenticator()
        principal = auth.verify_token(
            approval_token,
            expected_tenant_id=tenant_id,
            required_any_permission=("tool:approve", "tool:reject"),
        )
        reviewer_id = principal.principal_id
        now = time.time()

        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                UPDATE model_tool_executions
                SET status = 'REJECTED', approved_by = %s, approval_token_jti = %s,
                    rejection_reason = %s, updated_at = %s
                WHERE tool_execution_id = %s AND status = 'PENDING_APPROVAL';
                """,
                (reviewer_id, principal.token_jti, reason, now, tool_execution_id),
            )
            if cur.rowcount == 0:
                cur.execute(
                    "SELECT status FROM model_tool_executions WHERE tool_execution_id = %s;",
                    (tool_execution_id,),
                )
                row = cur.fetchone()
                current_status = row[0] if row else "NONEXISTENT"
                raise InvalidStateTransitionError(
                    f"Cannot reject tool execution '{tool_execution_id}': status is '{current_status}' (expected PENDING_APPROVAL)."
                )

    def cancel_tool_execution(
        self,
        tenant_id: str,
        tool_execution_id: str,
        caller_token: str,
        reason: str = "Cancelled by user",
    ) -> None:
        """
        Transitions execution from PENDING_APPROVAL or PENDING to CANCELLED.
        Caller must hold 'tool:cancel'/'tool:approve' permission OR be the verified requester.
        """
        auth = self._require_authenticator()
        principal = auth.verify_token(caller_token, expected_tenant_id=tenant_id)
        cancelled_by = principal.principal_id
        now = time.time()

        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                "SELECT status, requested_by FROM model_tool_executions WHERE tool_execution_id = %s FOR UPDATE;",
                (tool_execution_id,),
            )
            row = cur.fetchone()
            if not row:
                raise InvalidStateTransitionError(
                    f"Cannot cancel tool execution '{tool_execution_id}': status is 'NONEXISTENT' (expected PENDING_APPROVAL or PENDING)."
                )
            current_status, requested_by = row
            has_cancel_perm = any(p in principal.permissions for p in ("tool:cancel", "tool:approve"))
            is_requester = bool(requested_by and cancelled_by == requested_by.strip())
            if not (has_cancel_perm or is_requester):
                raise UnauthorizedApproverError(
                    f"Principal '{cancelled_by}' lacks permission to cancel execution '{tool_execution_id}'."
                )
            if current_status not in ("PENDING_APPROVAL", "PENDING"):
                raise InvalidStateTransitionError(
                    f"Cannot cancel tool execution '{tool_execution_id}': status is '{current_status}' (expected PENDING_APPROVAL or PENDING)."
                )

            cur.execute(
                """
                UPDATE model_tool_executions
                SET status = 'CANCELLED', rejection_reason = %s, updated_at = %s
                WHERE tool_execution_id = %s AND status IN ('PENDING_APPROVAL', 'PENDING');
                """,
                (f"{reason} (by {cancelled_by})", now, tool_execution_id),
            )

    def cancel_pending_tool_execution(
        self,
        tenant_id: str,
        tool_execution_id: str,
        reason: str = "Async task cancelled before tool dispatch",
    ) -> bool:
        """
        Internal safe pre-dispatch cancellation transition: PENDING -> CANCELLED.
        Never cancels an already-dispatched (EXECUTING) or terminal execution.
        """
        now = time.time()
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                UPDATE model_tool_executions
                SET status = 'CANCELLED', rejection_reason = %s, updated_at = %s
                WHERE tool_execution_id = %s AND status = 'PENDING';
                """,
                (reason, now, tool_execution_id),
            )
            return cur.rowcount > 0

    def _lock_and_decrypt_approved_tool(
        self,
        cur: Any,
        *,
        tenant_id: str,
        tool_execution_id: str,
        continuation_requested_by: str,
        now: float,
    ) -> Dict[str, Any]:
        """Locks model_tool_executions FOR UPDATE, validates PENDING/approval/expiry, and decrypts/verifies arguments."""
        clean_actor = (continuation_requested_by or "").strip()
        if not clean_actor:
            raise UnauthorizedApproverError("continuation_requested_by is required.")
        cur.execute(
            """
            SELECT tool_name, arguments_hash, status, reconciliation_required,
                   requires_human_approval, requested_by, approved_by,
                   approval_expires_at, encrypted_arguments, session_id, agent_id
            FROM model_tool_executions
            WHERE tool_execution_id = %s
            FOR UPDATE;
            """,
            (tool_execution_id,),
        )
        row = cur.fetchone()
        if not row:
            raise ModelPersistenceError(
                f"Tool execution '{tool_execution_id}' does not exist for tenant '{tenant_id}'."
            )
        (
            tool_name,
            arguments_hash,
            status,
            reconciliation_required,
            requires_human_approval,
            requested_by,
            approved_by,
            approval_expires_at,
            encrypted_arguments,
            session_id,
            agent_id,
        ) = row

        if status == "UNKNOWN" or reconciliation_required:
            raise AmbiguousToolExecutionError(
                f"Execution ID '{tool_execution_id}' is in UNKNOWN state and requires reconciliation."
            )
        if status == "COMMITTED":
            raise ApprovalReplayError(
                f"Tool execution '{tool_execution_id}' is already COMMITTED."
            )
        if status == "EXECUTING":
            raise ConcurrentToolExecutionError(
                f"Tool execution '{tool_execution_id}' is currently EXECUTING."
            )
        if status == "EXPIRED":
            raise ApprovalExpiredError(
                f"Tool execution '{tool_execution_id}' approval has expired."
            )
        if status != "PENDING":
            raise InvalidStateTransitionError(
                f"Cannot execute tool '{tool_execution_id}': status is '{status}' (expected PENDING)."
            )
        if requires_human_approval:
            if not approved_by or not str(approved_by).strip():
                raise InvalidStateTransitionError(
                    f"Tool execution '{tool_execution_id}' lacks recorded approver identity."
                )
            if requested_by and str(approved_by).strip() == str(requested_by).strip():
                raise UnauthorizedApproverError(
                    f"Separation of duties violation on '{tool_execution_id}'."
                )
            if approval_expires_at is not None and now > float(approval_expires_at):
                cur.execute(
                    "UPDATE model_tool_executions SET status = 'EXPIRED', updated_at = %s WHERE tool_execution_id = %s;",
                    (now, tool_execution_id),
                )
                raise ApprovalExpiredError(
                    f"Approval expired for execution '{tool_execution_id}'."
                )

        if not encrypted_arguments or not session_id or not agent_id:
            raise ConflictingToolExecutionError(
                f"ERR_TOOL_ARGUMENTS_UNRECOVERABLE: Execution '{tool_execution_id}' lacks recoverable encrypted arguments, session_id, or agent_id."
            )
        if self.crypto is None:
            raise InvalidKeyError("Encryption engine unavailable for tool argument decryption.")

        cur.execute("SELECT wrapped_dek FROM model_tenant_keys WHERE tenant_id = %s;", (tenant_id,))
        key_row = cur.fetchone()
        if not key_row:
            raise InvalidKeyError(
                f"Missing tenant DEK for '{tenant_id}'; failing closed without provisioning replacement."
            )
        dek = self.crypto.unwrap_dek(key_row[0])
        arg_ctx = CredentialContext(
            tenant_id=tenant_id,
            domain="tool_execution",
            provider=tool_execution_id,
            field="arguments",
            schema_version="v2",
        )
        plaintext = self.crypto.decrypt_credential(encrypted_arguments, dek, context=arg_ctx)
        computed_hash = hashlib.sha256(plaintext.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(computed_hash, str(arguments_hash)):
            raise ConflictingToolExecutionError(
                f"Stored argument hash mismatch for execution '{tool_execution_id}'."
            )
        parsed_args = json.loads(plaintext)
        if not isinstance(parsed_args, dict):
            raise ConflictingToolExecutionError("Decrypted tool arguments must decode to a JSON object.")

        return {
            "tenant_id": tenant_id,
            "tool_execution_id": tool_execution_id,
            "tool_name": tool_name,
            "arguments": parsed_args,
            "session_id": session_id,
            "agent_id": agent_id,
            "requested_by": requested_by,
            "approved_by": approved_by,
            "continuation_requested_by": clean_actor,
            "requires_human_approval": bool(requires_human_approval),
        }

    def prepare_approved_tool_execution(
        self,
        *,
        tenant_id: str,
        tool_execution_id: str,
        continuation_requested_by: str,
    ) -> Dict[str, Any]:
        """
        Retrieves and verifies an approved PENDING tool execution under tenant RLS:
        - Decrypts stored arguments using existing tenant DEK only (never provisions a replacement DEK).
        - Verifies SHA-256 against stored arguments_hash with hmac.compare_digest.
        - Fails closed on legacy NULL fields, missing DEK, tamper, expiry, or invalid state.
        """
        now = time.time()
        with self.tenant_context(tenant_id) as cur:
            prep = self._lock_and_decrypt_approved_tool(
                cur,
                tenant_id=tenant_id,
                tool_execution_id=tool_execution_id,
                continuation_requested_by=continuation_requested_by,
                now=now,
            )
            cur.execute(
                """
                UPDATE model_tool_executions
                SET continuation_requested_by = %s, updated_at = %s
                WHERE tool_execution_id = %s;
                """,
                (prep["continuation_requested_by"], now, tool_execution_id),
            )
        return prep

    def claim_approved_tool_execution(
        self,
        *,
        tenant_id: str,
        tool_execution_id: str,
        continuation_requested_by: str,
        authorize_fn: Optional[Callable[[Optional[Dict[str, Any]], Optional[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]], Any]] = None,
    ) -> Dict[str, Any]:
        """
        Atomically prepares, row-locks, authorizes, and claims an approved tool execution
        in a single PostgreSQL transaction using deadlock-free canonical lock order:
          1. model_tool_executions (FOR UPDATE)
          2. agent_session_ownership (FOR UPDATE)
          3. control_agents (FOR UPDATE)
        Commits the EXECUTING + execution_nonce claim before any external network dispatch.
        """
        now = time.time()
        attempt_nonce = secrets.token_hex(16)
        with self.tenant_context(tenant_id) as cur:
            prep = self._lock_and_decrypt_approved_tool(
                cur,
                tenant_id=tenant_id,
                tool_execution_id=tool_execution_id,
                continuation_requested_by=continuation_requested_by,
                now=now,
            )
            session_id = prep["session_id"]
            agent_id = prep["agent_id"]

            cur.execute(
                """
                SELECT session_id, tenant_id, agent_id, worker_id, lifecycle_state,
                       fencing_generation, lease_expires_at, last_heartbeat_at,
                       reclaimed_at, reclaimed_by, termination_reason,
                       dispatch_state, dispatch_id,
                       created_at, updated_at, terminated_at
                FROM agent_session_ownership
                WHERE session_id = %s
                FOR UPDATE;
                """,
                (session_id,),
            )
            s_row = cur.fetchone()
            ownership: Optional[Dict[str, Any]] = None
            if s_row:
                s_cols = [d[0] for d in cur.description]
                ownership = dict(zip(s_cols, s_row))

            cur.execute(
                """
                SELECT tenant_id, agent_id, name, system_prompt, model_id, credential_mode, voice_config,
                       enabled, revoked, revoked_at, revocation_reason, version, created_at, updated_at
                FROM control_agents
                WHERE agent_id = %s
                FOR UPDATE;
                """,
                (agent_id,),
            )
            a_row = cur.fetchone()
            agent_record: Optional[Dict[str, Any]] = None
            if a_row:
                a_cols = [d[0] for d in cur.description]
                agent_record = self._row_to_agent_dict(a_cols, a_row)

            cur.execute(
                "SELECT tenant_id, model_id, credential_mode, fallback_models, enabled, updated_at FROM control_model_configs ORDER BY model_id ASC;"
            )
            mc_cols = [d[0] for d in cur.description]
            model_configs = [dict(r) if isinstance(r, dict) else dict(zip(mc_cols, r)) for r in cur.fetchall()]

            auth_result = authorize_fn(ownership, agent_record, model_configs, prep) if authorize_fn is not None else None

            cur.execute(
                """
                UPDATE model_tool_executions
                SET status = 'EXECUTING',
                    execution_nonce = %s,
                    continuation_requested_by = %s,
                    updated_at = %s,
                    heartbeat_at = %s
                WHERE tool_execution_id = %s AND status = 'PENDING';
                """,
                (attempt_nonce, prep["continuation_requested_by"], now, now, tool_execution_id),
            )
            if cur.rowcount == 0:
                cur.execute("SELECT status FROM model_tool_executions WHERE tool_execution_id = %s;", (tool_execution_id,))
                r = cur.fetchone()
                current_status = r[0] if r else "NONEXISTENT"
                raise ConcurrentToolExecutionError(
                    f"Cannot start execution for '{tool_execution_id}': status is '{current_status}' (expected PENDING)."
                )

        return {
            **prep,
            "execution_nonce": attempt_nonce,
            "authorized": auth_result,
        }

    def start_tool_execution_fenced(self, tenant_id: str, tool_execution_id: str) -> str:
        """
        Atomically transitions state from PENDING to EXECUTING and returns a unique
        fencing nonce for this attempt. Prevents late executor threads from previous
        timed-out/cancelled attempts from committing over subsequent or reconciled states.
        """
        now = time.time()
        attempt_nonce = secrets.token_hex(16)
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT status, requires_human_approval, approval_expires_at
                FROM model_tool_executions
                WHERE tool_execution_id = %s
                FOR UPDATE;
                """,
                (tool_execution_id,),
            )
            row = cur.fetchone()
            if not row:
                raise ConcurrentToolExecutionError(
                    f"Cannot start execution for '{tool_execution_id}': status is 'NONEXISTENT'."
                )
            status, req_approval, expires_at = row
            if status == "PENDING_APPROVAL":
                raise InvalidStateTransitionError(
                    f"Cannot start execution for '{tool_execution_id}': execution requires approval (status is PENDING_APPROVAL)."
                )
            if status in ("REJECTED", "CANCELLED", "EXPIRED"):
                raise InvalidStateTransitionError(
                    f"Cannot start execution for '{tool_execution_id}': status is terminal '{status}'."
                )

            cur.execute(
                """
                UPDATE model_tool_executions
                SET status = 'EXECUTING', execution_nonce = %s, updated_at = %s, heartbeat_at = %s
                WHERE tool_execution_id = %s AND status = 'PENDING';
                """,
                (attempt_nonce, now, now, tool_execution_id),
            )
            if cur.rowcount == 0:
                cur.execute(
                    "SELECT status FROM model_tool_executions WHERE tool_execution_id = %s;",
                    (tool_execution_id,),
                )
                r = cur.fetchone()
                current_status = r[0] if r else "NONEXISTENT"
                raise ConcurrentToolExecutionError(
                    f"Cannot start execution for '{tool_execution_id}': status is '{current_status}' (expected PENDING)."
                )
            return attempt_nonce

    def start_tool_execution(self, tenant_id: str, tool_execution_id: str) -> bool:
        """
        Atomically transitions state from PENDING to EXECUTING.
        Returns True if acquired; raises ConcurrentToolExecutionError if already executing or committed.
        """
        self.start_tool_execution_fenced(tenant_id, tool_execution_id)
        return True

    def commit_tool_execution(
        self,
        tenant_id: str,
        tool_execution_id: str,
        result_payload: Dict[str, Any],
        expected_nonce: Optional[str] = None,
    ) -> None:
        """
        Persists the result and marks execution as COMMITTED.
        State guard: Enforces WHERE tool_execution_id = %s AND status = 'EXECUTING'
        (and execution_nonce = expected_nonce when supplied).
        Raises InvalidStateTransitionError if the execution is not in EXECUTING state or was superseded.
        """
        now = time.time()
        with self.tenant_context(tenant_id) as cur:
            if expected_nonce is not None:
                cur.execute(
                    """
                    UPDATE model_tool_executions
                    SET status = 'COMMITTED', result_payload = %s, execution_nonce = NULL,
                        updated_at = %s, heartbeat_at = %s
                    WHERE tool_execution_id = %s AND status = 'EXECUTING' AND execution_nonce = %s;
                    """,
                    (json.dumps(result_payload), now, now, tool_execution_id, expected_nonce),
                )
            else:
                cur.execute(
                    """
                    UPDATE model_tool_executions
                    SET status = 'COMMITTED', result_payload = %s, execution_nonce = NULL,
                        updated_at = %s, heartbeat_at = %s
                    WHERE tool_execution_id = %s AND status = 'EXECUTING';
                    """,
                    (json.dumps(result_payload), now, now, tool_execution_id),
                )
            if cur.rowcount == 0:
                cur.execute(
                    "SELECT status FROM model_tool_executions WHERE tool_execution_id = %s;",
                    (tool_execution_id,),
                )
                row = cur.fetchone()
                current_status = row[0] if row else "NONEXISTENT"
                raise InvalidStateTransitionError(
                    f"Cannot commit tool execution '{tool_execution_id}': status is '{current_status}' "
                    "(expected EXECUTING with matching attempt nonce)."
                )

    def fail_tool_execution(
        self,
        tenant_id: str,
        tool_execution_id: str,
        error_details: str,
        is_ambiguous: bool = False,
        expected_nonce: Optional[str] = None,
    ) -> None:
        """
        Marks execution as FAILED (determinate error) or UNKNOWN (ambiguous timeout/cancellation).
        Ambiguous failures require reconciliation before any retry is permitted.
        State guard: Enforces WHERE tool_execution_id = %s AND status = 'EXECUTING'.
        """
        now = time.time()
        target_status = "UNKNOWN" if is_ambiguous else "FAILED"
        with self.tenant_context(tenant_id) as cur:
            if expected_nonce is not None:
                cur.execute(
                    """
                    UPDATE model_tool_executions
                    SET status = %s, reconciliation_required = %s, error_details = %s, updated_at = %s
                    WHERE tool_execution_id = %s AND status = 'EXECUTING' AND execution_nonce = %s;
                    """,
                    (target_status, is_ambiguous, error_details, now, tool_execution_id, expected_nonce),
                )
            else:
                cur.execute(
                    """
                    UPDATE model_tool_executions
                    SET status = %s, reconciliation_required = %s, error_details = %s, updated_at = %s
                    WHERE tool_execution_id = %s AND status = 'EXECUTING';
                    """,
                    (target_status, is_ambiguous, error_details, now, tool_execution_id),
                )
            if cur.rowcount == 0:
                cur.execute(
                    "SELECT status FROM model_tool_executions WHERE tool_execution_id = %s;",
                    (tool_execution_id,),
                )
                row = cur.fetchone()
                current_status = row[0] if row else "NONEXISTENT"
                raise InvalidStateTransitionError(
                    f"Cannot fail tool execution '{tool_execution_id}': status is '{current_status}' "
                    "(expected EXECUTING with matching attempt nonce)."
                )

    def record_late_execution_evidence(
        self,
        tenant_id: str,
        tool_execution_id: str,
        expected_nonce: str,
        evidence: str,
    ) -> bool:
        """
        Non-mutating diagnostic hook for orphaned executor threads completing after timeout/cancellation.
        Records evidence ONLY when row is still in UNKNOWN state for the same nonce;
        never transitions status and never overwrites COMMITTED, FAILED, or reconciled states.
        """
        now = time.time()
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                UPDATE model_tool_executions
                SET reconciliation_notes = COALESCE(reconciliation_notes || E'\\n', '') || %s,
                    updated_at = %s
                WHERE tool_execution_id = %s
                  AND status = 'UNKNOWN'
                  AND execution_nonce = %s;
                """,
                (evidence, now, tool_execution_id, expected_nonce),
            )
            return cur.rowcount > 0

    def reconcile_tool_execution(
        self,
        tenant_id: str,
        tool_execution_id: str,
        resolution: str,
        result_payload: Optional[Dict[str, Any]] = None,
        notes: str = "",
        reconciled_by: Optional[str] = None,
    ) -> None:
        """
        Resolves an UNKNOWN execution into COMMITTED or FAILED following downstream reconciliation.
        Clears execution_nonce so orphaned threads can never mutate the reconciled outcome,
        and preserves original cancellation/timeout error_details alongside reconciliation notes.
        """
        if resolution not in ("COMMITTED", "FAILED"):
            raise ValueError("Reconciliation resolution must be either 'COMMITTED' or 'FAILED'.")

        now = time.time()
        payload_json = json.dumps(result_payload) if result_payload else None
        reconcile_summary = f"Reconciled ({resolution}): {notes}" if notes else f"Reconciled ({resolution})"

        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                UPDATE model_tool_executions
                SET status = %s,
                    reconciliation_required = FALSE,
                    result_payload = %s,
                    execution_nonce = NULL,
                    reconciled_by = %s,
                    reconciled_at = %s,
                    reconciliation_notes = COALESCE(reconciliation_notes || E'\\n', '') || %s,
                    error_details = CASE
                        WHEN error_details IS NULL OR error_details = '' THEN %s
                        ELSE error_details || ' | ' || %s
                    END,
                    updated_at = %s
                WHERE tool_execution_id = %s AND status = 'UNKNOWN';
                """,
                (
                    resolution,
                    payload_json,
                    reconciled_by,
                    now,
                    reconcile_summary,
                    reconcile_summary,
                    reconcile_summary,
                    now,
                    tool_execution_id,
                ),
            )
            if cur.rowcount == 0:
                raise ModelPersistenceError(
                    f"Tool execution '{tool_execution_id}' could not be reconciled. Record not in UNKNOWN state."
                )

    def get_tool_execution(
        self, tenant_id: str, tool_execution_id: str
    ) -> Optional[Tuple[str, Optional[Dict[str, Any]]]]:
        """Returns (status, result_payload) for an execution under RLS."""
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                "SELECT status, result_payload FROM model_tool_executions WHERE tool_execution_id = %s;",
                (tool_execution_id,),
            )
            row = cur.fetchone()
            if not row:
                return None
            status, res_json = row
            res = json.loads(res_json) if isinstance(res_json, str) else res_json
            return status, res

    def recover_stale_executions(
        self, stale_timeout_sec: float = 60.0, tenant_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Crash Recovery: Scans for executions abandoned in 'EXECUTING' state past the heartbeat timeout.
        Transitions them to UNKNOWN with reconciliation_required=True. Never blindly retries!
        Uses tenant_context(tenant_id) if scoped to a tenant, or audited privileged_service_context (nexus_maintenance) if platform-wide.
        Persists structured audit events into nexus_maintenance_audit_log.
        """
        now = time.time()
        threshold = now - stale_timeout_sec
        recovered = []

        if tenant_id:
            with self.tenant_context(tenant_id) as cur:
                cur.execute(
                    """
                    SELECT tenant_id, tool_execution_id, tool_name, status, heartbeat_at
                    FROM model_tool_executions
                    WHERE status = 'EXECUTING' AND heartbeat_at < %s
                    FOR UPDATE;
                    """,
                    (threshold,),
                )
                stale_records = cur.fetchall()
                for r in stale_records:
                    rec_dict = r if isinstance(r, dict) else {
                        "tenant_id": r[0],
                        "tool_execution_id": r[1],
                        "tool_name": r[2],
                        "status": r[3],
                        "heartbeat_at": r[4],
                    }
                    cur.execute(
                        """
                        UPDATE model_tool_executions
                        SET status = 'UNKNOWN', reconciliation_required = TRUE,
                            error_details = 'Worker heartbeat expired during execution (presumed crash).',
                            updated_at = %s
                        WHERE tenant_id = %s AND tool_execution_id = %s;
                        """,
                        (now, rec_dict["tenant_id"], rec_dict["tool_execution_id"]),
                    )
                    recovered.append(rec_dict)

                cur.execute(
                    """
                    INSERT INTO nexus_maintenance_audit_log
                    (service_name, operation, target_tenant_id, records_affected, status, details, executed_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s);
                    """,
                    (
                        "model_tool_crash_recovery_daemon",
                        "tenant_stale_recovery",
                        tenant_id,
                        len(recovered),
                        "SUCCESS",
                        json.dumps({"stale_timeout_sec": stale_timeout_sec, "recovered_count": len(recovered)}),
                        now,
                    ),
                )
        else:
            with self.privileged_service_context("model_tool_crash_recovery_daemon") as cur:
                cur.execute(
                    """
                    SELECT tenant_id, tool_execution_id, tool_name, status, heartbeat_at
                    FROM model_tool_executions
                    WHERE status = 'EXECUTING' AND heartbeat_at < %s
                    FOR UPDATE;
                    """,
                    (threshold,),
                )
                stale_records = cur.fetchall()
                for r in stale_records:
                    rec_dict = {
                        "tenant_id": r["tenant_id"] if isinstance(r, dict) else r[0],
                        "tool_execution_id": r["tool_execution_id"] if isinstance(r, dict) else r[1],
                        "tool_name": r["tool_name"] if isinstance(r, dict) else r[2],
                        "status": r["status"] if isinstance(r, dict) else r[3],
                        "heartbeat_at": r["heartbeat_at"] if isinstance(r, dict) else r[4],
                    }
                    cur.execute(
                        """
                        UPDATE model_tool_executions
                        SET status = 'UNKNOWN', reconciliation_required = TRUE,
                            error_details = 'Worker heartbeat expired during execution (presumed crash).',
                            updated_at = %s
                        WHERE tenant_id = %s AND tool_execution_id = %s;
                        """,
                        (now, rec_dict["tenant_id"], rec_dict["tool_execution_id"]),
                    )
                    recovered.append(rec_dict)

                cur.execute(
                    """
                    INSERT INTO nexus_maintenance_audit_log
                    (service_name, operation, target_tenant_id, records_affected, status, details, executed_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s);
                    """,
                    (
                        "model_tool_crash_recovery_daemon",
                        "cross_tenant_stale_recovery",
                        None,
                        len(recovered),
                        "SUCCESS",
                        json.dumps({"stale_timeout_sec": stale_timeout_sec, "recovered_count": len(recovered)}),
                        now,
                    ),
                )

        if recovered:
            logger.warning(f"Crash recovery marked {len(recovered)} abandoned executions as UNKNOWN for reconciliation.")
        return recovered

    def get_tool_execution_record(self, tenant_id: str, tool_execution_id: str) -> Optional[Dict[str, Any]]:
        """Returns structured tool execution & approval record under RLS."""
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT tenant_id, tool_execution_id, tool_name, arguments_hash, status,
                       reconciliation_required, result_payload, error_details, requires_human_approval,
                       requested_by, approved_by, approved_at, approval_expires_at, rejection_reason,
                       session_id, agent_id, continuation_requested_by, created_at, updated_at
                FROM model_tool_executions WHERE tool_execution_id = %s;
                """,
                (tool_execution_id,),
            )
            row = cur.fetchone()
            if not row:
                return None
            cols = [desc[0] for desc in cur.description]
            return dict(zip(cols, row))

    def list_tool_executions(
        self, tenant_id: str, status_filter: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Lists tenant-scoped tool executions under RLS."""
        with self.tenant_context(tenant_id) as cur:
            if status_filter:
                cur.execute(
                    """
                    SELECT tenant_id, tool_execution_id, tool_name, status, requires_human_approval,
                           requested_by, approved_by, approved_at, approval_expires_at, created_at, updated_at
                    FROM model_tool_executions WHERE status = %s ORDER BY created_at DESC;
                    """,
                    (status_filter,),
                )
            else:
                cur.execute(
                    """
                    SELECT tenant_id, tool_execution_id, tool_name, status, requires_human_approval,
                           requested_by, approved_by, approved_at, approval_expires_at, created_at, updated_at
                    FROM model_tool_executions ORDER BY created_at DESC;
                    """
                )
            cols = [desc[0] for desc in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]


    def find_session_tool_executions(
        self,
        tenant_id: str,
        session_id: str,
    ) -> List[Dict[str, Any]]:
        """Finds tenant- and session-scoped durable tool executions under RLS."""
        clean_sid = (session_id or "").strip()
        if not clean_sid:
            return []
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT tenant_id, tool_execution_id, tool_name, arguments_hash, status,
                       reconciliation_required, result_payload, error_details, requires_human_approval,
                       requested_by, approved_by, approved_at, approval_expires_at, rejection_reason,
                       session_id, agent_id, continuation_requested_by, created_at, updated_at
                FROM model_tool_executions
                WHERE session_id = %s
                ORDER BY created_at ASC, tool_execution_id ASC;
                """,
                (clean_sid,),
            )
            cols = [desc[0] for desc in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]

    def register_text_tool_intent_batch(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        session_id: str,
        turn_key: str,
        round_idx: int,
        intents: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        Atomically persists a complete model-generated tool-intent batch into
        `voice_session_events` and pre-registers all `model_tool_executions` rows
        in `PENDING` state before the first external tool is dispatched.

        If a batch already exists for `(tenant_id, session_id, turn_key, round_idx)`:
        - Verifies tool_name and arguments_hash for each intent match; raises
          `ConflictingToolExecutionError` on any mismatch.
        - Returns the authoritative existing batch (preserving original
          `tool_execution_id`s) so regenerated model IDs cannot create a second batch.
        """
        clean_tenant = (tenant_id or "").strip()
        clean_agent = (agent_id or "").strip()
        clean_sid = (session_id or "").strip()
        clean_turn = (turn_key or "").strip()
        if not clean_tenant or not clean_agent or not clean_sid or not clean_turn:
            raise ValueError("tenant_id, agent_id, session_id, and turn_key are required.")
        if not intents:
            raise ValueError("intents must be non-empty.")

        batch_idem_key = f"{clean_turn}:batch:r{int(round_idx)}"
        now = time.time()
        normalized_intents: List[Dict[str, Any]] = []
        for idx, item in enumerate(intents):
            t_id = str(item.get("tool_execution_id") or "").strip()
            t_name = str(item.get("tool_name") or "").strip()
            args = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
            if not t_id or not t_name:
                raise ValueError("Each batch intent requires non-empty tool_execution_id and tool_name.")
            canonical_args = json.dumps(args, sort_keys=True)
            args_hash = hashlib.sha256(canonical_args.encode("utf-8")).hexdigest()
            normalized_intents.append(
                {
                    "index": idx,
                    "tool_execution_id": t_id,
                    "tool_call_id": str(item.get("tool_call_id") or t_id),
                    "tool_name": t_name,
                    "arguments_hash": args_hash,
                    "canonical_args": canonical_args,
                }
            )

        with self.tenant_context(clean_tenant) as cur:
            cur.execute(
                """
                SELECT payload
                FROM voice_session_events
                WHERE session_id = %s AND idempotency_key = %s;
                """,
                (clean_sid, batch_idem_key),
            )
            existing_row = cur.fetchone()
            if existing_row:
                existing_payload = existing_row[0]
                if isinstance(existing_payload, str):
                    existing_payload = json.loads(existing_payload)
                ex_intents = (existing_payload or {}).get("intents") or []
                if len(ex_intents) != len(normalized_intents):
                    raise ConflictingToolExecutionError(
                        f"Tool intent batch '{batch_idem_key}' already exists with {len(ex_intents)} intents, "
                        f"cannot replace with {len(normalized_intents)} intents."
                    )
                for ex_item, new_item in zip(ex_intents, normalized_intents):
                    if (
                        ex_item.get("tool_name") != new_item["tool_name"]
                        or ex_item.get("arguments_hash") != new_item["arguments_hash"]
                    ):
                        raise ConflictingToolExecutionError(
                            f"Tool intent batch '{batch_idem_key}' conflicts with existing recorded intent "
                            f"at index {new_item['index']} ({ex_item.get('tool_name')} vs {new_item['tool_name']})."
                        )
                return {"deduplicated": True, "payload": existing_payload}

            dek = None
            if self.crypto is not None:
                cur.execute("SELECT wrapped_dek FROM model_tenant_keys WHERE tenant_id = %s;", (clean_tenant,))
                key_row = cur.fetchone()
                if key_row:
                    dek = self.crypto.unwrap_dek(key_row[0])
                else:
                    dek = self.crypto.generate_tenant_dek()
                    wrapped_dek = self.crypto.wrap_dek(dek)
                    cur.execute(
                        """
                        INSERT INTO model_tenant_keys (tenant_id, wrapped_dek, kek_version, created_at)
                        VALUES (%s, %s, %s, %s);
                        """,
                        (clean_tenant, wrapped_dek, self.crypto.current_kek_version, now),
                    )

            for item in normalized_intents:
                t_id = item["tool_execution_id"]
                t_name = item["tool_name"]
                args_hash = item["arguments_hash"]
                encrypted_args: Optional[str] = None
                if self.crypto is not None and dek is not None:
                    arg_ctx = CredentialContext(
                        tenant_id=clean_tenant,
                        domain="tool_execution",
                        provider=t_id,
                        field="arguments",
                        schema_version="v2",
                    )
                    encrypted_args = self.crypto.encrypt_credential(item["canonical_args"], dek, context=arg_ctx)

                cur.execute(
                    """
                    SELECT status, tool_name, arguments_hash
                    FROM model_tool_executions
                    WHERE tool_execution_id = %s
                    FOR UPDATE;
                    """,
                    (t_id,),
                )
                ex_exec = cur.fetchone()
                if ex_exec:
                    if ex_exec[1] != t_name or ex_exec[2] != args_hash:
                        raise ConflictingToolExecutionError(
                            f"Execution ID '{t_id}' already registered with conflicting tool or arguments."
                        )
                else:
                    cur.execute(
                        """
                        INSERT INTO model_tool_executions
                        (tenant_id, tool_execution_id, tool_name, arguments_hash, status,
                         reconciliation_required, requires_human_approval, encrypted_arguments,
                         session_id, agent_id, created_at, updated_at, heartbeat_at)
                        VALUES (%s, %s, %s, %s, 'PENDING', FALSE, FALSE, %s, %s, %s, %s, %s, %s);
                        """,
                        (
                            clean_tenant,
                            t_id,
                            t_name,
                            args_hash,
                            encrypted_args,
                            clean_sid,
                            clean_agent,
                            now,
                            now,
                            now,
                        ),
                    )

            public_intents = [
                {
                    "index": item["index"],
                    "tool_execution_id": item["tool_execution_id"],
                    "tool_call_id": item["tool_call_id"],
                    "tool_name": item["tool_name"],
                    "arguments_hash": item["arguments_hash"],
                }
                for item in normalized_intents
            ]
            batch_payload = {
                "turn_key": clean_turn,
                "round_idx": int(round_idx),
                "intents": public_intents,
            }
            cur.execute(
                """
                INSERT INTO voice_session_events
                (tenant_id, agent_id, session_id, idempotency_key, event_type, payload, created_at)
                VALUES (%s, %s, %s, %s, 'text_tool_intent_batch', %s::jsonb, EXTRACT(EPOCH FROM clock_timestamp()))
                ON CONFLICT (tenant_id, session_id, idempotency_key) DO NOTHING
                RETURNING event_id;
                """,
                (clean_tenant, clean_agent, clean_sid, batch_idem_key, json.dumps(batch_payload)),
            )
            ins_row = cur.fetchone()
            if not ins_row:
                cur.execute(
                    "SELECT payload FROM voice_session_events WHERE session_id = %s AND idempotency_key = %s;",
                    (clean_sid, batch_idem_key),
                )
                ex_row = cur.fetchone()
                ex_payload = ex_row[0] if ex_row else batch_payload
                if isinstance(ex_payload, str):
                    ex_payload = json.loads(ex_payload)
                return {"deduplicated": True, "payload": ex_payload}
            return {"deduplicated": False, "payload": batch_payload}

    def find_tool_executions_by_prefix(
        self,
        tenant_id: str,
        prefix: str,
        *,
        session_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Finds tenant-scoped tool executions matching a deterministic ID prefix under RLS."""
        clean_prefix = (prefix or "").strip()
        if not clean_prefix:
            return []
        like_pattern = clean_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        with self.tenant_context(tenant_id) as cur:
            if session_id:
                cur.execute(
                    """
                    SELECT tenant_id, tool_execution_id, tool_name, arguments_hash, status,
                           reconciliation_required, result_payload, error_details, requires_human_approval,
                           requested_by, approved_by, approved_at, approval_expires_at, rejection_reason,
                           session_id, agent_id, continuation_requested_by, created_at, updated_at
                    FROM model_tool_executions
                    WHERE tool_execution_id LIKE %s ESCAPE '\\' AND session_id = %s
                    ORDER BY created_at ASC, tool_execution_id ASC;
                    """,
                    (like_pattern, session_id),
                )
            else:
                cur.execute(
                    """
                    SELECT tenant_id, tool_execution_id, tool_name, arguments_hash, status,
                           reconciliation_required, result_payload, error_details, requires_human_approval,
                           requested_by, approved_by, approved_at, approval_expires_at, rejection_reason,
                           session_id, agent_id, continuation_requested_by, created_at, updated_at
                    FROM model_tool_executions
                    WHERE tool_execution_id LIKE %s ESCAPE '\\'
                    ORDER BY created_at ASC, tool_execution_id ASC;
                    """,
                    (like_pattern,),
                )
            cols = [desc[0] for desc in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]


    def _record_agent_audit(
        self,
        cur: Any,
        *,
        tenant_id: str,
        agent_id: str,
        actor_id: str,
        operation: str,
        version: int,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        safe_details = redact_agent_payload(details or {})
        cur.execute(
            """
            INSERT INTO control_agent_audit_events
            (tenant_id, agent_id, actor_id, operation, version, details, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, EXTRACT(EPOCH FROM clock_timestamp()));
            """,
            (tenant_id, agent_id, actor_id or "system", operation, int(version), json.dumps(safe_details)),
        )

    def _row_to_agent_dict(self, cols: List[str], row: Any) -> Dict[str, Any]:
        rec = dict(zip(cols, row)) if not isinstance(row, dict) else dict(row)
        vc = rec.get("voice_config")
        if isinstance(vc, str):
            try:
                rec["voice_config"] = json.loads(vc)
            except Exception:
                pass
        if isinstance(rec.get("voice_config"), dict) and "description" in rec["voice_config"]:
            rec.setdefault("description", rec["voice_config"]["description"])
        return redact_agent_payload(rec)

    def upsert_agent(self, tenant_id: str, agent: Dict[str, Any], *, actor_id: str = "system") -> Dict[str, Any]:
        now = time.time()
        enabled_val = bool(agent.get("enabled", True))
        clean_agent_id = (agent.get("agent_id") or "").strip()
        if not clean_agent_id:
            raise ValueError("agent_id is required.")
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                "SELECT version, revoked FROM control_agents WHERE agent_id = %s FOR UPDATE;",
                (clean_agent_id,),
            )
            existing = cur.fetchone()
            if existing is not None and bool(existing[1]):
                raise AgentConflictError(f"Agent '{clean_agent_id}' is revoked and cannot be modified.")
            op = "UPDATE" if existing is not None else "CREATE"
            cur.execute(
                """
                INSERT INTO control_agents
                (tenant_id, agent_id, name, system_prompt, model_id, credential_mode, voice_config, enabled,
                 revoked, version, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, FALSE, 1, %s, %s)
                ON CONFLICT (tenant_id, agent_id) DO UPDATE SET
                    name = EXCLUDED.name,
                    system_prompt = EXCLUDED.system_prompt,
                    model_id = EXCLUDED.model_id,
                    credential_mode = EXCLUDED.credential_mode,
                    voice_config = EXCLUDED.voice_config,
                    enabled = EXCLUDED.enabled,
                    version = control_agents.version + 1,
                    updated_at = EXCLUDED.updated_at
                RETURNING tenant_id, agent_id, name, system_prompt, model_id, credential_mode, voice_config,
                          enabled, revoked, revoked_at, revocation_reason, version, created_at, updated_at;
                """,
                (
                    tenant_id,
                    clean_agent_id,
                    agent["name"],
                    agent.get("system_prompt", ""),
                    agent["model_id"],
                    agent.get("credential_mode", "CENTRAL"),
                    json.dumps(agent.get("voice_config", {})),
                    enabled_val,
                    now,
                    now,
                ),
            )
            cols = [d[0] for d in cur.description]
            rec = self._row_to_agent_dict(cols, cur.fetchone())
            self._record_agent_audit(
                cur,
                tenant_id=tenant_id,
                agent_id=clean_agent_id,
                actor_id=actor_id,
                operation=op,
                version=int(rec["version"]),
                details={"model_id": rec["model_id"], "credential_mode": rec["credential_mode"], "enabled": rec["enabled"]},
            )
        return rec

    def create_agent(self, tenant_id: str, agent: Dict[str, Any], *, actor_id: str = "system") -> Dict[str, Any]:
        clean_agent_id = (agent.get("agent_id") or "").strip()
        if not clean_agent_id:
            raise ValueError("agent_id is required.")
        now = time.time()
        enabled_val = bool(agent.get("enabled", True))
        with self.tenant_context(tenant_id) as cur:
            cur.execute("SELECT 1 FROM control_agents WHERE agent_id = %s FOR UPDATE;", (clean_agent_id,))
            if cur.fetchone() is not None:
                raise AgentConflictError(f"Agent '{clean_agent_id}' already exists for tenant '{tenant_id}'.")
            cur.execute(
                """
                INSERT INTO control_agents
                (tenant_id, agent_id, name, system_prompt, model_id, credential_mode, voice_config, enabled,
                 revoked, version, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, FALSE, 1, %s, %s)
                RETURNING tenant_id, agent_id, name, system_prompt, model_id, credential_mode, voice_config,
                          enabled, revoked, revoked_at, revocation_reason, version, created_at, updated_at;
                """,
                (
                    tenant_id,
                    clean_agent_id,
                    agent["name"],
                    agent.get("system_prompt", ""),
                    agent["model_id"],
                    agent.get("credential_mode", "CENTRAL"),
                    json.dumps(agent.get("voice_config", {})),
                    enabled_val,
                    now,
                    now,
                ),
            )
            cols = [d[0] for d in cur.description]
            rec = self._row_to_agent_dict(cols, cur.fetchone())
            self._record_agent_audit(
                cur,
                tenant_id=tenant_id,
                agent_id=clean_agent_id,
                actor_id=actor_id,
                operation="CREATE",
                version=1,
                details={"model_id": rec["model_id"], "credential_mode": rec["credential_mode"], "enabled": rec["enabled"]},
            )
        return rec

    def update_agent(
        self,
        tenant_id: str,
        agent_id: str,
        updates: Dict[str, Any],
        *,
        expected_version: Optional[int] = None,
        allow_disabled_update: bool = False,
        actor_id: str = "system",
    ) -> Dict[str, Any]:
        now = time.time()
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT tenant_id, agent_id, name, system_prompt, model_id, credential_mode, voice_config,
                       enabled, revoked, revoked_at, revocation_reason, version, created_at, updated_at
                FROM control_agents
                WHERE agent_id = %s
                FOR UPDATE;
                """,
                (agent_id,),
            )
            row = cur.fetchone()
            if not row:
                raise ModelPersistenceError(f"Agent '{agent_id}' not found for tenant '{tenant_id}'.")
            cols = [d[0] for d in cur.description]
            current = self._row_to_agent_dict(cols, row)
            if current.get("revoked"):
                raise AgentConflictError(f"Agent '{agent_id}' is revoked and cannot be updated.")
            if not current.get("enabled", True) and not allow_disabled_update:
                raise AgentConflictError(f"Agent '{agent_id}' is disabled and cannot be updated without administrative override.")
            if expected_version is not None and int(current["version"]) != int(expected_version):
                raise AgentConflictError(
                    f"Optimistic concurrency conflict for agent '{agent_id}': "
                    f"expected version {expected_version}, actual {current['version']}."
                )

            # Prevent weakening mandatory approval on existing n8n_workflow_policies
            old_vc = current.get("voice_config") if isinstance(current.get("voice_config"), dict) else {}
            if "voice_config" in updates and isinstance(updates["voice_config"], dict):
                new_vc = dict(updates["voice_config"])
                if "agent_memory" in old_vc and "agent_memory" not in new_vc:
                    new_vc["agent_memory"] = old_vc["agent_memory"]
            else:
                new_vc = dict(old_vc)
            old_policies = old_vc.get("n8n_workflow_policies") or {}
            new_policies = new_vc.get("n8n_workflow_policies") or {}
            if isinstance(old_policies, dict) and isinstance(new_policies, dict):
                for wf_id, old_pol in old_policies.items():
                    if not isinstance(old_pol, dict):
                        continue
                    old_req = bool(old_pol.get("requires_human_approval", False)) or str(old_pol.get("risk_level", "")).lower() in ("high", "destructive_financial")
                    if old_req and wf_id in new_policies and isinstance(new_policies[wf_id], dict):
                        new_pol = new_policies[wf_id]
                        new_req = bool(new_pol.get("requires_human_approval", False)) or str(new_pol.get("risk_level", "")).lower() in ("high", "destructive_financial")
                        if not new_req:
                            raise ValueError(
                                f"Update rejected: cannot weaken mandatory approval policy for workflow '{wf_id}'."
                            )

            new_name = updates.get("name", current["name"])
            new_prompt = updates.get("system_prompt", current["system_prompt"])
            new_model = updates.get("model_id", current["model_id"])
            new_mode = updates.get("credential_mode", current["credential_mode"])
            new_enabled = bool(updates.get("enabled", current["enabled"]))

            cur.execute(
                """
                UPDATE control_agents
                SET name = %s, system_prompt = %s, model_id = %s, credential_mode = %s,
                    voice_config = %s, enabled = %s, version = version + 1, updated_at = %s
                WHERE agent_id = %s
                RETURNING tenant_id, agent_id, name, system_prompt, model_id, credential_mode, voice_config,
                          enabled, revoked, revoked_at, revocation_reason, version, created_at, updated_at;
                """,
                (new_name, new_prompt, new_model, new_mode, json.dumps(new_vc), new_enabled, now, agent_id),
            )
            upd_cols = [d[0] for d in cur.description]
            rec = self._row_to_agent_dict(upd_cols, cur.fetchone())
            self._record_agent_audit(
                cur,
                tenant_id=tenant_id,
                agent_id=agent_id,
                actor_id=actor_id,
                operation="UPDATE",
                version=int(rec["version"]),
                details={"updated_fields": sorted(updates.keys()), "model_id": rec["model_id"], "enabled": rec["enabled"]},
            )
        return rec

    def set_agent_enabled(
        self,
        tenant_id: str,
        agent_id: str,
        *,
        enabled: bool,
        expected_version: Optional[int] = None,
        actor_id: str = "system",
    ) -> Dict[str, Any]:
        now = time.time()
        with self.tenant_context(tenant_id) as cur:
            cur.execute("SELECT version, revoked FROM control_agents WHERE agent_id = %s FOR UPDATE;", (agent_id,))
            row = cur.fetchone()
            if not row:
                raise ModelPersistenceError(f"Agent '{agent_id}' not found for tenant '{tenant_id}'.")
            if bool(row[1]):
                raise AgentConflictError(f"Agent '{agent_id}' is permanently revoked and cannot be enabled/disabled.")
            if expected_version is not None and int(row[0]) != int(expected_version):
                raise AgentConflictError(f"Optimistic concurrency conflict for agent '{agent_id}'.")
            cur.execute(
                """
                UPDATE control_agents
                SET enabled = %s, version = version + 1, updated_at = %s
                WHERE agent_id = %s
                RETURNING tenant_id, agent_id, name, system_prompt, model_id, credential_mode, voice_config,
                          enabled, revoked, revoked_at, revocation_reason, version, created_at, updated_at;
                """,
                (bool(enabled), now, agent_id),
            )
            cols = [d[0] for d in cur.description]
            rec = self._row_to_agent_dict(cols, cur.fetchone())
            self._record_agent_audit(
                cur,
                tenant_id=tenant_id,
                agent_id=agent_id,
                actor_id=actor_id,
                operation="ENABLE" if enabled else "DISABLE",
                version=int(rec["version"]),
                details={"enabled": bool(enabled)},
            )
        return rec

    def revoke_agent(
        self,
        tenant_id: str,
        agent_id: str,
        *,
        reason: str = "Revoked by tenant administrator",
        expected_version: Optional[int] = None,
        actor_id: str = "system",
    ) -> Dict[str, Any]:
        now = time.time()
        with self.tenant_context(tenant_id) as cur:
            cur.execute("SELECT version, revoked FROM control_agents WHERE agent_id = %s FOR UPDATE;", (agent_id,))
            row = cur.fetchone()
            if not row:
                raise ModelPersistenceError(f"Agent '{agent_id}' not found for tenant '{tenant_id}'.")
            if expected_version is not None and int(row[0]) != int(expected_version):
                raise AgentConflictError(f"Optimistic concurrency conflict for agent '{agent_id}'.")
            cur.execute(
                """
                UPDATE control_agents
                SET enabled = FALSE, revoked = TRUE, revoked_at = COALESCE(revoked_at, %s),
                    revocation_reason = %s, version = version + 1, updated_at = %s
                WHERE agent_id = %s
                RETURNING tenant_id, agent_id, name, system_prompt, model_id, credential_mode, voice_config,
                          enabled, revoked, revoked_at, revocation_reason, version, created_at, updated_at;
                """,
                (now, reason, now, agent_id),
            )
            cols = [d[0] for d in cur.description]
            rec = self._row_to_agent_dict(cols, cur.fetchone())
            self._record_agent_audit(
                cur,
                tenant_id=tenant_id,
                agent_id=agent_id,
                actor_id=actor_id,
                operation="REVOKE",
                version=int(rec["version"]),
                details={"reason": reason},
            )
        return rec

    def get_agent_runtime_status(self, tenant_id: str, agent_id: str) -> Optional[Dict[str, Any]]:
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT tenant_id, agent_id, enabled, revoked, revoked_at, revocation_reason, version, updated_at
                FROM control_agents
                WHERE agent_id = %s;
                """,
                (agent_id,),
            )
            row = cur.fetchone()
            if not row:
                return None
            cur.execute(
                """
                SELECT lifecycle_state, COUNT(*)
                FROM agent_session_ownership
                WHERE agent_id = %s
                GROUP BY lifecycle_state;
                """,
                (agent_id,),
            )
            counts = {r[0]: int(r[1]) for r in cur.fetchall()}
        return {
            "tenant_id": row[0],
            "agent_id": row[1],
            "enabled": bool(row[2]),
            "revoked": bool(row[3]),
            "revoked_at": row[4],
            "revocation_reason": row[5],
            "version": int(row[6]),
            "updated_at": float(row[7]),
            "session_counts": counts,
        }

    def list_agent_audit_events(self, tenant_id: str, agent_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        with self.tenant_context(tenant_id) as cur:
            if agent_id is not None:
                cur.execute(
                    """
                    SELECT audit_id, tenant_id, agent_id, actor_id, operation, version, details, created_at
                    FROM control_agent_audit_events
                    WHERE agent_id = %s
                    ORDER BY audit_id DESC
                    LIMIT %s;
                    """,
                    (agent_id, int(limit)),
                )
            else:
                cur.execute(
                    """
                    SELECT audit_id, tenant_id, agent_id, actor_id, operation, version, details, created_at
                    FROM control_agent_audit_events
                    ORDER BY audit_id DESC
                    LIMIT %s;
                    """,
                    (int(limit),),
                )
            cols = [d[0] for d in cur.description]
            return [redact_agent_payload(dict(zip(cols, r))) for r in cur.fetchall()]

    def get_agent(self, tenant_id: str, agent_id: str) -> Optional[Dict[str, Any]]:
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT tenant_id, agent_id, name, system_prompt, model_id, credential_mode, voice_config,
                       enabled, revoked, revoked_at, revocation_reason, version, created_at, updated_at
                FROM control_agents
                WHERE agent_id = %s;
                """,
                (agent_id,),
            )
            row = cur.fetchone()
            if not row:
                return None
            cols = [d[0] for d in cur.description]
            return self._row_to_agent_dict(cols, row)

    def list_agents(self, tenant_id: str) -> List[Dict[str, Any]]:
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT tenant_id, agent_id, name, system_prompt, model_id, credential_mode, voice_config,
                       enabled, revoked, revoked_at, revocation_reason, version, created_at, updated_at
                FROM control_agents
                ORDER BY agent_id ASC;
                """
            )
            cols = [d[0] for d in cur.description]
            return [self._row_to_agent_dict(cols, r) for r in cur.fetchall()]

    # -----------------------------------------------------------------------
    # Tenant- & Agent-Scoped Persistent Memory (reuses control_agents.voice_config)
    # -----------------------------------------------------------------------

    def upsert_agent_memory(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        namespace: str,
        key: str,
        value: Any,
        expires_at: Optional[float] = None,
        source: str = "agent",
    ) -> Dict[str, Any]:
        now = time.time()
        ns = (namespace or "default").strip()
        k = (key or "").strip()
        if not k:
            raise ValueError("Memory key is required.")
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT voice_config, revoked
                FROM control_agents
                WHERE agent_id = %s
                FOR UPDATE;
                """,
                (agent_id,),
            )
            row = cur.fetchone()
            if not row:
                raise ModelPersistenceError(f"Agent '{agent_id}' not found for tenant '{tenant_id}'.")
            raw_vc, revoked = row
            if revoked:
                raise AgentConflictError(f"Agent '{agent_id}' is revoked; memory write denied.")
            vc = dict(raw_vc) if isinstance(raw_vc, dict) else json.loads(raw_vc or "{}")
            mem_map = dict(vc.get("agent_memory") or {})
            ns_map = {
                mk: mv
                for mk, mv in dict(mem_map.get(ns) or {}).items()
                if not (isinstance(mv, dict) and mv.get("expires_at") is not None and float(mv["expires_at"]) <= now)
            }
            entry = {
                "namespace": ns,
                "key": k,
                "value": value,
                "updated_at": now,
                "expires_at": expires_at,
                "source": source,
            }
            ns_map[k] = entry
            mem_map[ns] = ns_map
            vc["agent_memory"] = mem_map
            cur.execute(
                """
                UPDATE control_agents
                SET voice_config = %s, updated_at = %s
                WHERE agent_id = %s;
                """,
                (json.dumps(vc), now, agent_id),
            )
            return entry

    def get_agent_memory(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        namespace: str,
        key: str,
    ) -> Optional[Dict[str, Any]]:
        now = time.time()
        ns = (namespace or "default").strip()
        k = (key or "").strip()
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                "SELECT voice_config FROM control_agents WHERE agent_id = %s;",
                (agent_id,),
            )
            row = cur.fetchone()
            if not row:
                return None
            vc = row[0] if isinstance(row[0], dict) else json.loads(row[0] or "{}")
            entry = (vc.get("agent_memory") or {}).get(ns, {}).get(k)
            if not isinstance(entry, dict):
                return None
            if entry.get("expires_at") is not None and float(entry["expires_at"]) <= now:
                return None
            return dict(entry)

    def list_agent_memory(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        namespace: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        now = time.time()
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                "SELECT voice_config FROM control_agents WHERE agent_id = %s;",
                (agent_id,),
            )
            row = cur.fetchone()
            if not row:
                return []
            vc = row[0] if isinstance(row[0], dict) else json.loads(row[0] or "{}")
            mem_map = vc.get("agent_memory") or {}
            out: List[Dict[str, Any]] = []
            for ns_name, ns_entries in mem_map.items():
                if namespace is not None and ns_name != namespace.strip():
                    continue
                if not isinstance(ns_entries, dict):
                    continue
                for entry in ns_entries.values():
                    if not isinstance(entry, dict):
                        continue
                    if entry.get("expires_at") is not None and float(entry["expires_at"]) <= now:
                        continue
                    out.append(dict(entry))
            return sorted(out, key=lambda e: (str(e.get("namespace", "")), str(e.get("key", ""))))

    def delete_agent_memory(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        namespace: str,
        key: str,
    ) -> bool:
        now = time.time()
        ns = (namespace or "default").strip()
        k = (key or "").strip()
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                "SELECT voice_config FROM control_agents WHERE agent_id = %s FOR UPDATE;",
                (agent_id,),
            )
            row = cur.fetchone()
            if not row:
                return False
            vc = dict(row[0]) if isinstance(row[0], dict) else json.loads(row[0] or "{}")
            mem_map = dict(vc.get("agent_memory") or {})
            ns_map = dict(mem_map.get(ns) or {})
            if k not in ns_map:
                return False
            del ns_map[k]
            mem_map[ns] = ns_map
            vc["agent_memory"] = mem_map
            cur.execute(
                "UPDATE control_agents SET voice_config = %s, updated_at = %s WHERE agent_id = %s;",
                (json.dumps(vc), now, agent_id),
            )
            return True

    # -----------------------------------------------------------------------
    # Worker Registry, Capacity-Bounded Assignment, & Stale Reconciliation
    # -----------------------------------------------------------------------

    _VALID_WORKER_TRANSITIONS = {
        "HEALTHY": frozenset({"DRAINING", "UNHEALTHY", "STOPPED"}),
        "DRAINING": frozenset({"STOPPED", "UNHEALTHY"}),
        "UNHEALTHY": frozenset({"STOPPED"}),
        "STOPPED": frozenset(),
    }

    def _record_worker_audit(
        self,
        cur: Any,
        *,
        tenant_id: str,
        worker_id: str,
        runtime_instance_id: str,
        actor_id: str,
        operation: str,
        version: int,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        cur.execute(
            """
            INSERT INTO runtime_worker_audit_events
            (tenant_id, worker_id, runtime_instance_id, actor_id, operation, version, details, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, EXTRACT(EPOCH FROM clock_timestamp()));
            """,
            (
                tenant_id,
                worker_id,
                runtime_instance_id,
                actor_id or "system",
                operation,
                int(version),
                json.dumps(redact_agent_payload(details or {})),
            ),
        )

    def _row_to_worker_dict(self, cols: List[str], row: Any) -> Dict[str, Any]:
        rec = dict(zip(cols, row)) if not isinstance(row, dict) else dict(row)
        caps = rec.get("capabilities")
        if isinstance(caps, str):
            try:
                rec["capabilities"] = json.loads(caps)
            except Exception:
                pass
        return rec

    def register_worker(
        self,
        *,
        worker_id: str,
        tenant_id: str,
        runtime_instance_id: str,
        capabilities: Optional[List[str]] = None,
        max_capacity: int = 10,
        heartbeat_ttl_sec: float = 30.0,
        actor_id: str = "worker",
    ) -> Dict[str, Any]:
        clean_wid = (worker_id or "").strip()
        clean_tenant = (tenant_id or "").strip()
        clean_inst = (runtime_instance_id or "").strip()
        if not clean_wid or not clean_tenant or not clean_inst:
            raise WorkerRegistryError("worker_id, tenant_id, and runtime_instance_id must be non-empty.")
        if max_capacity <= 0:
            raise WorkerRegistryError("max_capacity must be strictly positive.")
        if heartbeat_ttl_sec <= 0:
            raise WorkerRegistryError("heartbeat_ttl_sec must be strictly positive.")
        caps_list = sorted({str(c).strip() for c in (capabilities or []) if str(c).strip()})

        try:
            with self.tenant_context(clean_tenant) as cur:
                cur.execute(
                    """
                    SELECT runtime_instance_id, lifecycle_state, version
                    FROM runtime_workers
                    WHERE worker_id = %s
                    FOR UPDATE;
                    """,
                    (clean_wid,),
                )
                existing = cur.fetchone()
                if existing is None:
                    cur.execute(
                        """
                        INSERT INTO runtime_workers
                        (worker_id, tenant_id, runtime_instance_id, lifecycle_state, capabilities,
                         max_capacity, active_sessions, version, last_heartbeat_at, lease_expires_at,
                         registered_at, updated_at)
                        VALUES (
                            %s, %s, %s, 'HEALTHY', %s::jsonb, %s, 0, 1,
                            EXTRACT(EPOCH FROM clock_timestamp()),
                            EXTRACT(EPOCH FROM clock_timestamp()) + %s,
                            EXTRACT(EPOCH FROM clock_timestamp()),
                            EXTRACT(EPOCH FROM clock_timestamp())
                        )
                        RETURNING worker_id, tenant_id, runtime_instance_id, lifecycle_state, capabilities,
                                  max_capacity, active_sessions, version, last_heartbeat_at, lease_expires_at,
                                  registered_at, shutdown_at, updated_at;
                        """,
                        (clean_wid, clean_tenant, clean_inst, json.dumps(caps_list), int(max_capacity), float(heartbeat_ttl_sec)),
                    )
                    op = "REGISTER"
                else:
                    ex_inst, ex_state, _ex_ver = existing
                    if ex_inst == clean_inst:
                        if ex_state in ("STOPPED", "UNHEALTHY"):
                            raise WorkerRegistryError(
                                f"Worker '{clean_wid}' runtime_instance_id '{clean_inst}' is in terminal/unhealthy state '{ex_state}'."
                            )
                        # Idempotent re-registration for same live runtime instance
                        cur.execute(
                            """
                            UPDATE runtime_workers
                            SET capabilities = %s::jsonb,
                                max_capacity = %s,
                                last_heartbeat_at = EXTRACT(EPOCH FROM clock_timestamp()),
                                lease_expires_at = EXTRACT(EPOCH FROM clock_timestamp()) + %s,
                                updated_at = EXTRACT(EPOCH FROM clock_timestamp())
                            WHERE worker_id = %s
                            RETURNING worker_id, tenant_id, runtime_instance_id, lifecycle_state, capabilities,
                                      max_capacity, active_sessions, version, last_heartbeat_at, lease_expires_at,
                                      registered_at, shutdown_at, updated_at;
                            """,
                            (json.dumps(caps_list), int(max_capacity), float(heartbeat_ttl_sec), clean_wid),
                        )
                        op = "REREGISTER"
                    else:
                        # Worker restarted with a new runtime_instance_id
                        cur.execute(
                            """
                            UPDATE runtime_workers
                            SET runtime_instance_id = %s,
                                lifecycle_state = 'HEALTHY',
                                capabilities = %s::jsonb,
                                max_capacity = %s,
                                active_sessions = 0,
                                version = version + 1,
                                last_heartbeat_at = EXTRACT(EPOCH FROM clock_timestamp()),
                                lease_expires_at = EXTRACT(EPOCH FROM clock_timestamp()) + %s,
                                shutdown_at = NULL,
                                updated_at = EXTRACT(EPOCH FROM clock_timestamp())
                            WHERE worker_id = %s
                            RETURNING worker_id, tenant_id, runtime_instance_id, lifecycle_state, capabilities,
                                      max_capacity, active_sessions, version, last_heartbeat_at, lease_expires_at,
                                      registered_at, shutdown_at, updated_at;
                            """,
                            (clean_inst, json.dumps(caps_list), int(max_capacity), float(heartbeat_ttl_sec), clean_wid),
                        )
                        op = "RESTART_REGISTER"

                cols = [d[0] for d in cur.description]
                rec = self._row_to_worker_dict(cols, cur.fetchone())
                self._record_worker_audit(
                    cur,
                    tenant_id=clean_tenant,
                    worker_id=clean_wid,
                    runtime_instance_id=clean_inst,
                    actor_id=actor_id,
                    operation=op,
                    version=int(rec["version"]),
                    details={"capabilities": caps_list, "max_capacity": int(max_capacity)},
                )
            return rec
        except WorkerRegistryError:
            raise
        except Exception as exc:
            if psycopg is not None and isinstance(exc, psycopg.errors.UniqueViolation):
                raise WorkerRegistryError(f"Worker '{clean_wid}' is already registered under another tenant.") from exc
            raise WorkerRegistryError(f"Worker registration failed: {redact_exception_message(exc)}") from exc

    def heartbeat_worker(
        self,
        *,
        worker_id: str,
        tenant_id: str,
        runtime_instance_id: str,
        heartbeat_ttl_sec: float = 30.0,
    ) -> Dict[str, Any]:
        if heartbeat_ttl_sec <= 0:
            raise WorkerRegistryError("heartbeat_ttl_sec must be strictly positive.")
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT runtime_instance_id, lifecycle_state, lease_expires_at,
                       EXTRACT(EPOCH FROM clock_timestamp()) AS db_now
                FROM runtime_workers
                WHERE worker_id = %s
                FOR UPDATE;
                """,
                (worker_id,),
            )
            row = cur.fetchone()
            if not row:
                raise WorkerRegistryError(f"Worker '{worker_id}' is not registered for tenant '{tenant_id}'.")
            if row[0] != runtime_instance_id:
                raise WorkerRegistryError(f"Worker '{worker_id}' runtime_instance_id mismatch.")
            if row[1] not in ("HEALTHY", "DRAINING"):
                raise WorkerRegistryError(f"Worker '{worker_id}' cannot heartbeat in state '{row[1]}'.")
            if float(row[2]) < float(row[3]):
                raise WorkerRegistryError(f"Worker '{worker_id}' lease already expired.")
            cur.execute(
                """
                UPDATE runtime_workers
                SET last_heartbeat_at = EXTRACT(EPOCH FROM clock_timestamp()),
                    lease_expires_at = EXTRACT(EPOCH FROM clock_timestamp()) + %s,
                    updated_at = EXTRACT(EPOCH FROM clock_timestamp())
                WHERE worker_id = %s
                RETURNING worker_id, tenant_id, runtime_instance_id, lifecycle_state, capabilities,
                          max_capacity, active_sessions, version, last_heartbeat_at, lease_expires_at,
                          registered_at, shutdown_at, updated_at;
                """,
                (float(heartbeat_ttl_sec), worker_id),
            )
            cols = [d[0] for d in cur.description]
            return self._row_to_worker_dict(cols, cur.fetchone())

    def transition_worker_state(
        self,
        *,
        worker_id: str,
        tenant_id: str,
        target_state: str,
        runtime_instance_id: Optional[str] = None,
        expected_version: Optional[int] = None,
        actor_id: str = "system",
    ) -> Dict[str, Any]:
        norm_target = (target_state or "").strip().upper()
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT runtime_instance_id, lifecycle_state, version
                FROM runtime_workers
                WHERE worker_id = %s
                FOR UPDATE;
                """,
                (worker_id,),
            )
            row = cur.fetchone()
            if not row:
                raise WorkerRegistryError(f"Worker '{worker_id}' not found for tenant '{tenant_id}'.")
            cur_inst, cur_state, cur_ver = row
            if runtime_instance_id is not None and cur_inst != runtime_instance_id:
                raise WorkerRegistryError(f"Worker '{worker_id}' runtime_instance_id mismatch.")
            if expected_version is not None and int(cur_ver) != int(expected_version):
                raise WorkerRegistryError(f"Optimistic concurrency conflict for worker '{worker_id}'.")
            if cur_state == norm_target:
                cur.execute(
                    """
                    SELECT worker_id, tenant_id, runtime_instance_id, lifecycle_state, capabilities,
                           max_capacity, active_sessions, version, last_heartbeat_at, lease_expires_at,
                           registered_at, shutdown_at, updated_at
                    FROM runtime_workers WHERE worker_id = %s;
                    """,
                    (worker_id,),
                )
                return self._row_to_worker_dict([d[0] for d in cur.description], cur.fetchone())
            allowed = self._VALID_WORKER_TRANSITIONS.get(cur_state, frozenset())
            if norm_target not in allowed:
                raise WorkerRegistryError(f"Invalid worker state transition: {cur_state} -> {norm_target}.")

            cur.execute(
                """
                UPDATE runtime_workers
                SET lifecycle_state = %s,
                    version = version + 1,
                    shutdown_at = CASE WHEN %s = 'STOPPED' THEN EXTRACT(EPOCH FROM clock_timestamp()) ELSE shutdown_at END,
                    updated_at = EXTRACT(EPOCH FROM clock_timestamp())
                WHERE worker_id = %s
                RETURNING worker_id, tenant_id, runtime_instance_id, lifecycle_state, capabilities,
                          max_capacity, active_sessions, version, last_heartbeat_at, lease_expires_at,
                          registered_at, shutdown_at, updated_at;
                """,
                (norm_target, norm_target, worker_id),
            )
            cols = [d[0] for d in cur.description]
            rec = self._row_to_worker_dict(cols, cur.fetchone())
            self._record_worker_audit(
                cur,
                tenant_id=tenant_id,
                worker_id=worker_id,
                runtime_instance_id=cur_inst,
                actor_id=actor_id,
                operation=f"STATE_{norm_target}",
                version=int(rec["version"]),
                details={"from_state": cur_state, "to_state": norm_target},
            )
        return rec

    def assign_session_to_worker(
        self,
        *,
        session_id: str,
        tenant_id: str,
        agent_id: str,
        worker_id: Optional[str] = None,
        required_capabilities: Optional[List[str]] = None,
        lease_ttl_sec: float = 30.0,
        actor_id: str = "control_plane",
    ) -> Dict[str, Any]:
        """Atomically verifies active agent, reserves capacity on an eligible healthy worker, and creates session ownership."""
        clean_sid = (session_id or "").strip()
        clean_tenant = (tenant_id or "").strip()
        clean_agent = (agent_id or "").strip()
        if not clean_sid or not clean_tenant or not clean_agent:
            raise WorkerRegistryError("session_id, tenant_id, and agent_id are required for assignment.")
        if lease_ttl_sec <= 0:
            raise WorkerRegistryError("lease_ttl_sec must be strictly positive.")

        req_caps = sorted({str(c).strip() for c in (required_capabilities or []) if str(c).strip()})
        try:
            with self.tenant_context(clean_tenant) as cur:
                cur.execute("SELECT enabled, revoked FROM control_agents WHERE agent_id = %s FOR SHARE;", (clean_agent,))
                agent_row = cur.fetchone()
                if not agent_row:
                    raise SessionOwnershipError(f"Agent '{clean_agent}' is not registered for tenant '{clean_tenant}'.")
                if bool(agent_row[1]) or not bool(agent_row[0]):
                    raise SessionOwnershipError(f"Agent '{clean_agent}' is disabled or revoked and cannot be assigned.")

                clauses = [
                    "lifecycle_state = 'HEALTHY'",
                    "lease_expires_at >= EXTRACT(EPOCH FROM clock_timestamp())",
                    "active_sessions < max_capacity",
                ]
                params: List[Any] = []
                if worker_id is not None:
                    clauses.append("worker_id = %s")
                    params.append(worker_id)
                if req_caps:
                    clauses.append("capabilities @> %s::jsonb")
                    params.append(json.dumps(req_caps))
                where_sql = " AND ".join(clauses)
                cur.execute(
                    f"""
                    SELECT worker_id, runtime_instance_id, active_sessions, max_capacity
                    FROM runtime_workers
                    WHERE {where_sql}
                    ORDER BY active_sessions ASC, last_heartbeat_at DESC
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED;
                    """,
                    tuple(params),
                )
                w_row = cur.fetchone()
                if not w_row:
                    raise WorkerCapacityError(
                        f"No healthy eligible worker with available capacity for tenant '{clean_tenant}'."
                    )
                sel_wid, sel_inst, _act, _cap = w_row

                cur.execute("SELECT 1 FROM agent_session_ownership WHERE session_id = %s FOR UPDATE;", (clean_sid,))
                if cur.fetchone() is not None:
                    raise SessionOwnershipError(f"Session '{clean_sid}' already exists and cannot be assigned.")

                cur.execute(
                    """
                    INSERT INTO agent_session_ownership
                    (session_id, tenant_id, agent_id, worker_id, lifecycle_state, fencing_generation,
                     lease_expires_at, last_heartbeat_at, created_at, updated_at)
                    VALUES (
                        %s, %s, %s, %s, 'RESERVED', 1,
                        EXTRACT(EPOCH FROM clock_timestamp()) + %s,
                        EXTRACT(EPOCH FROM clock_timestamp()),
                        EXTRACT(EPOCH FROM clock_timestamp()),
                        EXTRACT(EPOCH FROM clock_timestamp())
                    )
                    RETURNING lease_expires_at, created_at;
                    """,
                    (clean_sid, clean_tenant, clean_agent, sel_wid, float(lease_ttl_sec)),
                )
                s_ts = cur.fetchone()

                cur.execute(
                    """
                    UPDATE runtime_workers
                    SET active_sessions = active_sessions + 1,
                        version = version + 1,
                        updated_at = EXTRACT(EPOCH FROM clock_timestamp())
                    WHERE worker_id = %s
                    RETURNING active_sessions, version;
                    """,
                    (sel_wid,),
                )
                w_upd = cur.fetchone()
                self._record_worker_audit(
                    cur,
                    tenant_id=clean_tenant,
                    worker_id=sel_wid,
                    runtime_instance_id=sel_inst,
                    actor_id=actor_id,
                    operation="ASSIGN_SESSION",
                    version=int(w_upd[1]),
                    details={"session_id": clean_sid, "agent_id": clean_agent, "active_sessions": int(w_upd[0])},
                )
            return {
                "session_id": clean_sid,
                "tenant_id": clean_tenant,
                "agent_id": clean_agent,
                "worker_id": sel_wid,
                "runtime_instance_id": sel_inst,
                "lifecycle_state": "RESERVED",
                "fencing_generation": 1,
                "lease_expires_at": float(s_ts[0]),
                "worker_active_sessions": int(w_upd[0]),
            }
        except (WorkerRegistryError, SessionOwnershipError):
            raise
        except Exception as exc:
            if psycopg is not None and isinstance(exc, psycopg.errors.UniqueViolation):
                raise SessionOwnershipError(f"Session '{clean_sid}' is already owned by another tenant or worker.") from exc
            raise WorkerRegistryError(f"Session assignment failed: {redact_exception_message(exc)}") from exc

    def release_worker_session(
        self,
        *,
        session_id: str,
        tenant_id: str,
        agent_id: str,
        worker_id: str,
        reason: str = "NORMAL_COMPLETION",
        mark_failed: bool = False,
    ) -> Dict[str, Any]:
        """Atomically terminates session ownership and decrements worker active_sessions once."""
        target_state = "FAILED" if mark_failed else "TERMINATED"
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT agent_id, worker_id, lifecycle_state, fencing_generation, termination_reason, terminated_at
                FROM agent_session_ownership
                WHERE session_id = %s
                FOR UPDATE;
                """,
                (session_id,),
            )
            s_row = cur.fetchone()
            if not s_row:
                raise SessionOwnershipError(f"Session '{session_id}' not found for tenant '{tenant_id}'.")
            if s_row[0] != agent_id or s_row[1] != worker_id:
                raise SessionOwnershipError(f"Worker '{worker_id}' does not own session '{session_id}'.")
            if s_row[2] in ("TERMINATED", "FAILED", "RECLAIMED"):
                return {
                    "session_id": session_id,
                    "lifecycle_state": s_row[2],
                    "fencing_generation": int(s_row[3]),
                    "already_released": True,
                }
            cur.execute(
                """
                UPDATE agent_session_ownership
                SET lifecycle_state = %s,
                    termination_reason = %s,
                    terminated_at = EXTRACT(EPOCH FROM clock_timestamp()),
                    updated_at = EXTRACT(EPOCH FROM clock_timestamp())
                WHERE session_id = %s;
                """,
                (target_state, reason, session_id),
            )
            cur.execute(
                """
                UPDATE runtime_workers
                SET active_sessions = GREATEST(0, active_sessions - 1),
                    version = version + 1,
                    updated_at = EXTRACT(EPOCH FROM clock_timestamp())
                WHERE worker_id = %s;
                """,
                (worker_id,),
            )
        return {
            "session_id": session_id,
            "lifecycle_state": target_state,
            "fencing_generation": int(s_row[3]),
            "already_released": False,
        }

    def reconcile_stale_workers_and_sessions(
        self,
        *,
        tenant_id: Optional[str] = None,
        worker_grace_sec: float = 5.0,
        maintenance_actor: str = "worker_reconciler",
    ) -> Dict[str, Any]:
        """
        Marks expired workers UNHEALTHY and reconciles their abandoned RESERVED/ACTIVE sessions
        with bumped fencing_generation. Never touches sessions on HEALTHY workers.
        """
        if worker_grace_sec < 0:
            raise WorkerRegistryError("worker_grace_sec must be non-negative.")
        ctx_mgr = self.tenant_context(tenant_id) if tenant_id is not None else self.privileged_service_context(maintenance_actor)
        reconciled_workers: List[str] = []
        reconciled_sessions: List[str] = []

        with ctx_mgr as cur:
            cur.execute(
                """
                SELECT worker_id, tenant_id, runtime_instance_id, lifecycle_state, version
                FROM runtime_workers
                WHERE lifecycle_state IN ('HEALTHY', 'DRAINING')
                  AND lease_expires_at < (EXTRACT(EPOCH FROM clock_timestamp()) - %s)
                FOR UPDATE SKIP LOCKED;
                """,
                (float(worker_grace_sec),),
            )
            w_rows = cur.fetchall()
            for w_row in w_rows:
                if isinstance(w_row, dict):
                    wid, w_tenant, w_inst, w_state, w_ver = (
                        w_row["worker_id"], w_row["tenant_id"], w_row["runtime_instance_id"], w_row["lifecycle_state"], w_row["version"]
                    )
                else:
                    wid, w_tenant, w_inst, w_state, w_ver = w_row

                cur.execute(
                    """
                    UPDATE runtime_workers
                    SET lifecycle_state = 'UNHEALTHY',
                        active_sessions = 0,
                        version = version + 1,
                        updated_at = EXTRACT(EPOCH FROM clock_timestamp())
                    WHERE worker_id = %s
                    RETURNING version;
                    """,
                    (wid,),
                )
                upd_w = cur.fetchone()
                new_ver = upd_w["version"] if isinstance(upd_w, dict) else upd_w[0]
                reconciled_workers.append(wid)

                cur.execute(
                    """
                    UPDATE agent_session_ownership
                    SET lifecycle_state = CASE WHEN lifecycle_state = 'RESERVED' THEN 'RECLAIMED' ELSE 'FAILED' END,
                        fencing_generation = fencing_generation + 1,
                        reclaimed_at = EXTRACT(EPOCH FROM clock_timestamp()),
                        reclaimed_by = %s,
                        termination_reason = 'WORKER_HEARTBEAT_EXPIRED',
                        terminated_at = COALESCE(terminated_at, EXTRACT(EPOCH FROM clock_timestamp())),
                        updated_at = EXTRACT(EPOCH FROM clock_timestamp())
                    WHERE worker_id = %s AND tenant_id = %s AND lifecycle_state IN ('RESERVED', 'ACTIVE')
                    RETURNING session_id;
                    """,
                    (maintenance_actor, wid, w_tenant),
                )
                for s_row in cur.fetchall():
                    reconciled_sessions.append(s_row["session_id"] if isinstance(s_row, dict) else s_row[0])

                self._record_worker_audit(
                    cur,
                    tenant_id=w_tenant,
                    worker_id=wid,
                    runtime_instance_id=w_inst,
                    actor_id=maintenance_actor,
                    operation="RECONCILE_UNHEALTHY",
                    version=int(new_ver),
                    details={"from_state": w_state, "reconciled_sessions": list(reconciled_sessions)},
                )

            cur.execute(
                """
                INSERT INTO nexus_maintenance_audit_log
                (service_name, operation, target_tenant_id, records_affected, status, details, executed_at)
                VALUES (%s, %s, %s, %s, %s, %s, EXTRACT(EPOCH FROM clock_timestamp()));
                """,
                (
                    maintenance_actor,
                    "reconcile_stale_workers_and_sessions",
                    tenant_id,
                    len(reconciled_workers),
                    "SUCCESS",
                    json.dumps({"reconciled_workers": reconciled_workers, "reconciled_sessions": reconciled_sessions}),
                ),
            )
        return {"reconciled_workers": reconciled_workers, "reconciled_sessions": reconciled_sessions}

    def list_workers(self, tenant_id: str) -> List[Dict[str, Any]]:
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT worker_id, tenant_id, runtime_instance_id, lifecycle_state, capabilities,
                       max_capacity, active_sessions, version, last_heartbeat_at, lease_expires_at,
                       registered_at, shutdown_at, updated_at
                FROM runtime_workers
                ORDER BY worker_id ASC;
                """
            )
            cols = [d[0] for d in cur.description]
            return [self._row_to_worker_dict(cols, r) for r in cur.fetchall()]

    def get_runtime_orchestration_status(self, tenant_id: str) -> Dict[str, Any]:
        workers = self.list_workers(tenant_id)
        counts = {"HEALTHY": 0, "DRAINING": 0, "UNHEALTHY": 0, "STOPPED": 0}
        total_cap = 0
        total_active = 0
        for w in workers:
            st = w["lifecycle_state"]
            counts[st] = counts.get(st, 0) + 1
            if st in ("HEALTHY", "DRAINING"):
                total_cap += int(w["max_capacity"])
            total_active += int(w["active_sessions"])
        utilization = round((total_active / total_cap) * 100.0, 2) if total_cap > 0 else 0.0
        return {
            "tenant_id": tenant_id,
            "registered_workers": len(workers),
            "state_counts": counts,
            "total_capacity": total_cap,
            "active_sessions": total_active,
            "utilization_pct": utilization,
            "workers": workers,
        }

    # -----------------------------------------------------------------------
    # Persistent Voice Session Turns, Events, & History
    # -----------------------------------------------------------------------

    @staticmethod
    def _session_advisory_lock_key(tenant_id: str, session_id: str) -> int:
        digest = hashlib.sha256(f"text_turn:{tenant_id}:{session_id}".encode("utf-8")).digest()
        return int.from_bytes(digest[:8], "big", signed=True)

    def acquire_session_turn_lock(
        self,
        *,
        tenant_id: str,
        session_id: str,
        cancel_event: Optional[threading.Event] = None,
        conn_holder: Optional[Dict[str, Any]] = None,
    ) -> Any:
        """Acquires a process-independent PostgreSQL session-level advisory lock (no open transaction)."""
        lock_key = self._session_advisory_lock_key(tenant_id, session_id)
        conn = psycopg.connect(self.pg_uri, autocommit=True)
        if conn_holder is not None:
            conn_holder["conn"] = conn
        acquired = False
        try:
            if cancel_event is not None and cancel_event.is_set():
                conn.close()
                return None
            conn.execute("SELECT pg_advisory_lock(%s);", (lock_key,))
            acquired = True
            if cancel_event is not None and cancel_event.is_set():
                try:
                    conn.execute("SELECT pg_advisory_unlock(%s);", (lock_key,))
                finally:
                    conn.close()
                return None
            return conn
        except Exception:
            if acquired:
                try:
                    conn.execute("SELECT pg_advisory_unlock(%s);", (lock_key,))
                except Exception:
                    pass
            try:
                conn.close()
            except Exception:
                pass
            raise

    def release_session_turn_lock(self, conn: Any, *, tenant_id: str, session_id: str) -> None:
        """Releases the PostgreSQL session-level advisory lock and closes its dedicated connection."""
        if conn is None:
            return
        lock_key = self._session_advisory_lock_key(tenant_id, session_id)
        try:
            conn.execute("SELECT pg_advisory_unlock(%s);", (lock_key,))
        finally:
            conn.close()

    def append_voice_turn(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        session_id: str,
        idempotency_key: str,
        role: str,
        content: str,
        tool_execution_id: Optional[str] = None,
        tool_result: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Idempotently persists a PII/secret-redacted conversation turn under tenant RLS."""
        from src.core.security import VoiceSecurityValidator
        redacted_content, _ = VoiceSecurityValidator.redact_pii(content or "")
        safe_tool_res = redact_agent_payload(tool_result) if tool_result is not None else None
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                "SELECT 1 FROM agent_session_ownership WHERE session_id = %s FOR UPDATE;",
                (session_id,),
            )
            cur.execute(
                """
                SELECT turn_id, seq_no, role, content, tool_execution_id, tool_result, created_at
                FROM voice_session_turns
                WHERE session_id = %s AND idempotency_key = %s;
                """,
                (session_id, idempotency_key),
            )
            existing = cur.fetchone()
            if existing is not None:
                return {
                    "turn_id": int(existing[0]),
                    "seq_no": int(existing[1]),
                    "role": existing[2],
                    "content": existing[3],
                    "tool_execution_id": existing[4],
                    "tool_result": existing[5],
                    "created_at": float(existing[6]),
                    "deduplicated": True,
                }
            cur.execute(
                "SELECT COALESCE(MAX(seq_no), 0) + 1 FROM voice_session_turns WHERE session_id = %s;",
                (session_id,),
            )
            next_seq = int(cur.fetchone()[0])
            cur.execute(
                """
                INSERT INTO voice_session_turns
                (tenant_id, agent_id, session_id, idempotency_key, seq_no, role, content,
                 tool_execution_id, tool_result, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, EXTRACT(EPOCH FROM clock_timestamp()))
                ON CONFLICT (tenant_id, session_id, idempotency_key) DO NOTHING
                RETURNING turn_id, created_at;
                """,
                (
                    tenant_id,
                    agent_id,
                    session_id,
                    idempotency_key,
                    next_seq,
                    role,
                    redacted_content,
                    tool_execution_id,
                    json.dumps(safe_tool_res) if safe_tool_res is not None else None,
                ),
            )
            row = cur.fetchone()
            if not row:
                cur.execute(
                    "SELECT turn_id, seq_no, created_at FROM voice_session_turns WHERE session_id = %s AND idempotency_key = %s;",
                    (session_id, idempotency_key),
                )
                r2 = cur.fetchone()
                return {
                    "turn_id": int(r2[0]),
                    "seq_no": int(r2[1]),
                    "role": role,
                    "content": redacted_content,
                    "tool_execution_id": tool_execution_id,
                    "tool_result": safe_tool_res,
                    "created_at": float(r2[2]),
                    "deduplicated": True,
                }
        return {
            "turn_id": int(row[0]),
            "seq_no": next_seq,
            "role": role,
            "content": redacted_content,
            "tool_execution_id": tool_execution_id,
            "tool_result": safe_tool_res,
            "created_at": float(row[1]),
            "deduplicated": False,
        }

    def append_voice_event(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        session_id: str,
        idempotency_key: str,
        event_type: str,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Idempotently persists a redacted voice session lifecycle/runtime event under tenant RLS."""
        safe_payload = redact_agent_payload(payload or {})
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                INSERT INTO voice_session_events
                (tenant_id, agent_id, session_id, idempotency_key, event_type, payload, created_at)
                VALUES (%s, %s, %s, %s, %s, %s::jsonb, EXTRACT(EPOCH FROM clock_timestamp()))
                ON CONFLICT (tenant_id, session_id, idempotency_key) DO NOTHING
                RETURNING event_id, created_at;
                """,
                (tenant_id, agent_id, session_id, idempotency_key, event_type, json.dumps(safe_payload)),
            )
            row = cur.fetchone()
            if not row:
                cur.execute(
                    "SELECT event_id, created_at FROM voice_session_events WHERE session_id = %s AND idempotency_key = %s;",
                    (session_id, idempotency_key),
                )
                r2 = cur.fetchone()
                return {
                    "event_id": int(r2[0]),
                    "event_type": event_type,
                    "payload": safe_payload,
                    "created_at": float(r2[1]),
                    "deduplicated": True,
                }
        return {
            "event_id": int(row[0]),
            "event_type": event_type,
            "payload": safe_payload,
            "created_at": float(row[1]),
            "deduplicated": False,
        }

    def get_voice_session_history(self, *, tenant_id: str, session_id: str) -> Optional[Dict[str, Any]]:
        """Returns tenant-scoped session ownership, ordered turns, events, and usage summary."""
        ownership = self.get_agent_session_ownership(session_id=session_id, tenant_id=tenant_id)
        if ownership is None:
            return None
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT turn_id, seq_no, role, content, tool_execution_id, tool_result, created_at
                FROM voice_session_turns
                WHERE session_id = %s
                ORDER BY seq_no ASC, turn_id ASC;
                """,
                (session_id,),
            )
            turns = [
                {
                    "turn_id": int(r[0]),
                    "seq_no": int(r[1]),
                    "role": r[2],
                    "content": r[3],
                    "tool_execution_id": r[4],
                    "tool_result": redact_agent_payload(r[5]) if r[5] is not None else None,
                    "created_at": float(r[6]),
                }
                for r in cur.fetchall()
            ]
            cur.execute(
                """
                SELECT event_id, event_type, payload, created_at
                FROM voice_session_events
                WHERE session_id = %s
                ORDER BY event_id ASC;
                """,
                (session_id,),
            )
            events = [
                {
                    "event_id": int(r[0]),
                    "event_type": r[1],
                    "payload": redact_agent_payload(r[2]),
                    "created_at": float(r[3]),
                }
                for r in cur.fetchall()
            ]
        return {
            "session": ownership,
            "turns": turns,
            "events": events,
        }

    def list_text_sessions(
        self,
        *,
        tenant_id: str,
        limit: int = 20,
        offset: int = 0,
        include_ended: bool = True,
    ) -> Dict[str, Any]:
        """Lists tenant-scoped text sessions deterministically without N+1 queries under RLS."""
        bounded_limit = max(1, min(int(limit), 100))
        bounded_offset = max(0, int(offset))
        state_filter = "" if include_ended else "AND o.lifecycle_state IN ('RESERVED', 'ACTIVE')"
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                f"""
                SELECT
                    o.session_id,
                    o.tenant_id,
                    o.agent_id,
                    COALESCE(a.name, o.agent_id) AS agent_name,
                    COALESCE(a.enabled, FALSE) AS agent_enabled,
                    COALESCE(a.revoked, FALSE) AS agent_revoked,
                    o.lifecycle_state,
                    o.created_at,
                    o.updated_at,
                    o.terminated_at,
                    COALESCE(MAX(t.created_at), o.updated_at, o.created_at) AS last_activity_at,
                    COUNT(t.turn_id)::INT AS turn_count
                FROM agent_session_ownership o
                LEFT JOIN control_agents a
                    ON a.tenant_id = o.tenant_id AND a.agent_id = o.agent_id
                LEFT JOIN voice_session_turns t
                    ON t.tenant_id = o.tenant_id AND t.session_id = o.session_id
                WHERE o.worker_id = 'text-control-plane'
                  {state_filter}
                GROUP BY
                    o.session_id, o.tenant_id, o.agent_id, a.name, a.enabled, a.revoked,
                    o.lifecycle_state, o.created_at, o.updated_at, o.terminated_at
                ORDER BY COALESCE(MAX(t.created_at), o.updated_at, o.created_at) DESC, o.session_id DESC
                LIMIT %s OFFSET %s;
                """,
                (bounded_limit + 1, bounded_offset),
            )
            rows = cur.fetchall()
            has_more = len(rows) > bounded_limit
            page_rows = rows[:bounded_limit]
            sessions = [
                {
                    "session_id": r[0],
                    "agent_id": r[2],
                    "agent_name": r[3],
                    "agent_enabled": bool(r[4]),
                    "agent_revoked": bool(r[5]),
                    "lifecycle_state": r[6],
                    "created_at": float(r[7]),
                    "updated_at": float(r[8]),
                    "terminated_at": float(r[9]) if r[9] is not None else None,
                    "last_activity_at": float(r[10]),
                    "turn_count": int(r[11]),
                }
                for r in page_rows
            ]
        return {
            "sessions": sessions,
            "limit": bounded_limit,
            "offset": bounded_offset,
            "has_more": has_more,
        }

    def reserve_agent_session(
        self,
        *,
        session_id: str,
        tenant_id: str,
        agent_id: str,
        worker_id: str,
        require_active_agent: bool = False,
        lease_ttl_sec: float = 30.0,
        claim_existing_reserved: bool = False,
    ) -> Dict[str, Any]:
        """Atomically reserves unique distributed ownership for a session_id using PostgreSQL time."""
        clean_sid = (session_id or "").strip()
        clean_tenant = (tenant_id or "").strip()
        clean_agent = (agent_id or "").strip()
        clean_worker = (worker_id or "").strip()
        if not clean_sid or not clean_tenant or not clean_agent or not clean_worker:
            raise SessionOwnershipError("session_id, tenant_id, agent_id, and worker_id must all be non-empty.")
        if lease_ttl_sec <= 0:
            raise SessionOwnershipError("lease_ttl_sec must be strictly positive.")

        try:
            with self.tenant_context(clean_tenant) as cur:
                cur.execute(
                    "SELECT enabled, revoked FROM control_agents WHERE agent_id = %s FOR SHARE;",
                    (clean_agent,),
                )
                agent_row = cur.fetchone()
                if require_active_agent and not agent_row:
                    raise SessionOwnershipError(f"Agent '{clean_agent}' is not registered for tenant '{clean_tenant}'.")
                if agent_row is not None and (bool(agent_row[1]) or not bool(agent_row[0])):
                    raise SessionOwnershipError(f"Agent '{clean_agent}' is disabled/revoked for tenant '{clean_tenant}'.")

                cur.execute(
                    """
                    SELECT tenant_id, agent_id, worker_id, lifecycle_state, fencing_generation,
                           lease_expires_at, last_heartbeat_at, created_at, updated_at,
                           EXTRACT(EPOCH FROM clock_timestamp()) AS db_now
                    FROM agent_session_ownership
                    WHERE session_id = %s
                    FOR UPDATE;
                    """,
                    (clean_sid,),
                )
                existing = cur.fetchone()
                if existing is not None:
                    ex_tenant, ex_agent, ex_worker, ex_state, ex_gen, ex_exp, ex_hb, ex_cr, ex_upd, db_now = existing
                    if (
                        claim_existing_reserved
                        and ex_tenant == clean_tenant
                        and ex_agent == clean_agent
                        and ex_worker == clean_worker
                        and ex_state == "RESERVED"
                        and float(ex_exp or 0.0) >= float(db_now)
                    ):
                        return {
                            "session_id": clean_sid,
                            "tenant_id": clean_tenant,
                            "agent_id": clean_agent,
                            "worker_id": clean_worker,
                            "lifecycle_state": "RESERVED",
                            "fencing_generation": int(ex_gen),
                            "lease_expires_at": float(ex_exp),
                            "last_heartbeat_at": float(ex_hb),
                            "created_at": float(ex_cr),
                            "updated_at": float(ex_upd),
                        }
                    raise SessionOwnershipError(
                        f"Session '{clean_sid}' already exists in state '{ex_state}' "
                        f"(owner='{ex_worker}') and cannot be reserved."
                    )

                cur.execute(
                    """
                    INSERT INTO agent_session_ownership
                    (session_id, tenant_id, agent_id, worker_id, lifecycle_state, fencing_generation,
                     lease_expires_at, last_heartbeat_at, created_at, updated_at)
                    VALUES (
                        %s, %s, %s, %s, 'RESERVED', 1,
                        EXTRACT(EPOCH FROM clock_timestamp()) + %s,
                        EXTRACT(EPOCH FROM clock_timestamp()),
                        EXTRACT(EPOCH FROM clock_timestamp()),
                        EXTRACT(EPOCH FROM clock_timestamp())
                    )
                    RETURNING lease_expires_at, last_heartbeat_at, created_at, updated_at;
                    """,
                    (clean_sid, clean_tenant, clean_agent, clean_worker, float(lease_ttl_sec)),
                )
                ts_row = cur.fetchone()
        except SessionOwnershipError:
            raise
        except Exception as exc:
            if psycopg is not None and isinstance(exc, psycopg.errors.UniqueViolation):
                raise SessionOwnershipError(
                    f"Session '{clean_sid}' is already owned by another tenant or worker."
                ) from exc
            raise SessionOwnershipError(f"Failed to reserve session ownership: {redact_exception_message(exc)}") from exc

        return {
            "session_id": clean_sid,
            "tenant_id": clean_tenant,
            "agent_id": clean_agent,
            "worker_id": clean_worker,
            "lifecycle_state": "RESERVED",
            "fencing_generation": 1,
            "lease_expires_at": float(ts_row[0]),
            "last_heartbeat_at": float(ts_row[1]),
            "created_at": float(ts_row[2]),
            "updated_at": float(ts_row[3]),
        }

    def renew_agent_session_lease(
        self,
        *,
        session_id: str,
        tenant_id: str,
        agent_id: str,
        worker_id: str,
        expected_generation: int,
        lease_ttl_sec: float = 30.0,
    ) -> Dict[str, Any]:
        """Conditionally renews reservation/active lease using PostgreSQL clock_timestamp()."""
        clean_sid = (session_id or "").strip()
        clean_tenant = (tenant_id or "").strip()
        clean_agent = (agent_id or "").strip()
        clean_worker = (worker_id or "").strip()
        if not clean_sid or not clean_tenant or not clean_agent or not clean_worker:
            raise SessionOwnershipError("session_id, tenant_id, agent_id, and worker_id must all be non-empty.")
        if lease_ttl_sec <= 0:
            raise SessionOwnershipError("lease_ttl_sec must be strictly positive.")

        with self.tenant_context(clean_tenant) as cur:
            cur.execute(
                """
                SELECT agent_id, worker_id, lifecycle_state, fencing_generation, lease_expires_at,
                       EXTRACT(EPOCH FROM clock_timestamp()) AS db_now
                FROM agent_session_ownership
                WHERE session_id = %s
                FOR UPDATE;
                """,
                (clean_sid,),
            )
            row = cur.fetchone()
            if not row:
                raise SessionOwnershipError(f"No session ownership record found for '{clean_sid}'.")
            if row[0] != clean_agent or row[1] != clean_worker:
                raise SessionOwnershipError(f"Session '{clean_sid}' ownership mismatch during lease renewal.")
            if row[2] not in ("RESERVED", "ACTIVE"):
                raise SessionOwnershipError(f"Session '{clean_sid}' cannot renew lease in state '{row[2]}'.")
            if int(row[3]) != int(expected_generation):
                raise SessionOwnershipError(
                    f"Session '{clean_sid}' fencing generation mismatch (expected={expected_generation}, actual={row[3]})."
                )
            lease_exp = float(row[4] or 0.0)
            db_now = float(row[5])
            if lease_exp <= 0 or lease_exp < db_now:
                raise SessionOwnershipError(f"Session '{clean_sid}' lease already expired and cannot be renewed.")

            cur.execute(
                """
                UPDATE agent_session_ownership
                SET last_heartbeat_at = EXTRACT(EPOCH FROM clock_timestamp()),
                    lease_expires_at = EXTRACT(EPOCH FROM clock_timestamp()) + %s,
                    updated_at = EXTRACT(EPOCH FROM clock_timestamp())
                WHERE session_id = %s
                RETURNING lease_expires_at, last_heartbeat_at, updated_at;
                """,
                (float(lease_ttl_sec), clean_sid),
            )
            ts_row = cur.fetchone()
        return {
            "session_id": clean_sid,
            "tenant_id": clean_tenant,
            "agent_id": clean_agent,
            "worker_id": clean_worker,
            "lifecycle_state": row[2],
            "fencing_generation": int(expected_generation),
            "lease_expires_at": float(ts_row[0]),
            "last_heartbeat_at": float(ts_row[1]),
            "updated_at": float(ts_row[2]),
        }

    def activate_agent_session(
        self,
        *,
        session_id: str,
        tenant_id: str,
        agent_id: str,
        worker_id: str,
        expected_generation: int = 1,
        require_active_agent: bool = False,
    ) -> Dict[str, Any]:
        """Transitions RESERVED -> ACTIVE atomically while verifying lease, generation, and active agent."""
        clean_sid = (session_id or "").strip()
        clean_tenant = (tenant_id or "").strip()
        clean_agent = (agent_id or "").strip()
        clean_worker = (worker_id or "").strip()
        with self.tenant_context(clean_tenant) as cur:
            cur.execute(
                "SELECT enabled, revoked FROM control_agents WHERE agent_id = %s FOR SHARE;",
                (clean_agent,),
            )
            agent_row = cur.fetchone()
            if require_active_agent and not agent_row:
                raise SessionOwnershipError(f"Agent '{clean_agent}' is not registered for tenant '{clean_tenant}'.")
            if agent_row is not None and (bool(agent_row[1]) or not bool(agent_row[0])):
                raise SessionOwnershipError(f"Agent '{clean_agent}' was disabled/revoked before session activation.")

            cur.execute(
                """
                SELECT agent_id, worker_id, lifecycle_state, fencing_generation, lease_expires_at,
                       EXTRACT(EPOCH FROM clock_timestamp()) AS db_now
                FROM agent_session_ownership
                WHERE session_id = %s
                FOR UPDATE;
                """,
                (clean_sid,),
            )
            row = cur.fetchone()
            if not row:
                raise SessionOwnershipError(f"No session ownership reservation found for '{clean_sid}'.")
            if row[0] != clean_agent or row[1] != clean_worker:
                raise SessionOwnershipError(f"Session '{clean_sid}' ownership mismatch (expected worker '{clean_worker}', got '{row[1]}').")
            if row[2] != "RESERVED":
                raise SessionOwnershipError(f"Session '{clean_sid}' cannot activate from state '{row[2]}'.")
            if int(row[3]) != int(expected_generation):
                raise SessionOwnershipError(f"Session '{clean_sid}' fencing generation mismatch.")
            if float(row[4] or 0.0) < float(row[5]):
                raise SessionOwnershipError(f"Session '{clean_sid}' reservation lease expired before activation.")

            cur.execute(
                """
                UPDATE agent_session_ownership
                SET lifecycle_state = 'ACTIVE',
                    last_heartbeat_at = EXTRACT(EPOCH FROM clock_timestamp()),
                    updated_at = EXTRACT(EPOCH FROM clock_timestamp())
                WHERE session_id = %s
                RETURNING updated_at;
                """,
                (clean_sid,),
            )
            upd = cur.fetchone()
        return {
            "session_id": clean_sid,
            "tenant_id": clean_tenant,
            "agent_id": clean_agent,
            "worker_id": clean_worker,
            "lifecycle_state": "ACTIVE",
            "fencing_generation": int(expected_generation),
            "updated_at": float(upd[0]),
        }

    def verify_agent_session_ownership(
        self,
        *,
        session_id: str,
        tenant_id: str,
        agent_id: str,
        worker_id: str,
        expected_generation: Optional[int] = None,
    ) -> bool:
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT agent_id, worker_id, lifecycle_state, fencing_generation
                FROM agent_session_ownership
                WHERE session_id = %s;
                """,
                (session_id,),
            )
            row = cur.fetchone()
            if not row:
                return False
            if row[0] != agent_id or row[1] != worker_id:
                return False
            if row[2] not in ("RESERVED", "ACTIVE"):
                return False
            if expected_generation is not None and int(row[3]) != int(expected_generation):
                return False
            return True

    def terminate_agent_session(
        self,
        *,
        session_id: str,
        tenant_id: str,
        agent_id: str,
        worker_id: str,
        reason: str = "NORMAL_COMPLETION",
        mark_failed: bool = False,
    ) -> Dict[str, Any]:
        """Idempotently transitions RESERVED/ACTIVE session ownership to TERMINATED or FAILED."""
        clean_sid = (session_id or "").strip()
        target_state = "FAILED" if mark_failed else "TERMINATED"
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT agent_id, worker_id, lifecycle_state, fencing_generation, termination_reason, terminated_at
                FROM agent_session_ownership
                WHERE session_id = %s
                FOR UPDATE;
                """,
                (clean_sid,),
            )
            row = cur.fetchone()
            if not row:
                raise SessionOwnershipError(f"Session '{clean_sid}' not found for tenant '{tenant_id}'.")
            if row[0] != agent_id or row[1] != worker_id:
                raise SessionOwnershipError(f"Worker '{worker_id}' does not own session '{clean_sid}'.")
            if row[2] in ("TERMINATED", "FAILED", "RECLAIMED"):
                return {
                    "session_id": clean_sid,
                    "tenant_id": tenant_id,
                    "agent_id": agent_id,
                    "worker_id": worker_id,
                    "lifecycle_state": row[2],
                    "fencing_generation": int(row[3]),
                    "termination_reason": row[4],
                    "terminated_at": row[5],
                }
            cur.execute(
                """
                UPDATE agent_session_ownership
                SET lifecycle_state = %s,
                    termination_reason = %s,
                    terminated_at = EXTRACT(EPOCH FROM clock_timestamp()),
                    updated_at = EXTRACT(EPOCH FROM clock_timestamp())
                WHERE session_id = %s
                RETURNING terminated_at;
                """,
                (target_state, reason, clean_sid),
            )
            term_row = cur.fetchone()
        return {
            "session_id": clean_sid,
            "tenant_id": tenant_id,
            "agent_id": agent_id,
            "worker_id": worker_id,
            "lifecycle_state": target_state,
            "fencing_generation": int(row[3]),
            "termination_reason": reason,
            "terminated_at": float(term_row[0]),
        }

    def get_agent_session_ownership(self, *, session_id: str, tenant_id: str) -> Optional[Dict[str, Any]]:
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT session_id, tenant_id, agent_id, worker_id, lifecycle_state,
                       fencing_generation, lease_expires_at, last_heartbeat_at,
                       reclaimed_at, reclaimed_by, termination_reason,
                       dispatch_state, dispatch_id,
                       cleanup_state, cleanup_room, cleanup_owner,
                       cleanup_lease_expires_at, cleanup_attempts,
                       cleanup_next_retry_at, cleanup_last_error,
                       created_at, updated_at, terminated_at
                FROM agent_session_ownership
                WHERE session_id = %s;
                """,
                (session_id,),
            )
            row = cur.fetchone()
            if not row:
                return None
            cols = [d[0] for d in cur.description]
            return dict(zip(cols, row))

    def begin_session_dispatch(
        self,
        *,
        tenant_id: str,
        session_id: str,
        agent_id: str,
        worker_id: str,
        expected_generation: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Atomically claims exclusive DISPATCHING state on a RESERVED session under FOR UPDATE lock."""
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT agent_id, worker_id, lifecycle_state, fencing_generation, dispatch_state, dispatch_id
                FROM agent_session_ownership
                WHERE session_id = %s
                FOR UPDATE;
                """,
                (session_id,),
            )
            row = cur.fetchone()
            if not row:
                raise SessionOwnershipError(f"Session '{session_id}' has no ownership reservation for tenant '{tenant_id}'.")
            r_agent, r_worker, r_state, r_gen, d_state, d_id = row
            if r_agent != agent_id:
                raise SessionOwnershipError(f"Session '{session_id}' agent mismatch (expected '{r_agent}', got '{agent_id}').")
            if r_worker != worker_id:
                raise SessionOwnershipError(f"Session '{session_id}' worker mismatch (expected '{r_worker}', got '{worker_id}').")
            if r_state != "RESERVED":
                raise SessionOwnershipError(f"Session '{session_id}' cannot be dispatched in state '{r_state}'.")
            if expected_generation is not None and int(r_gen) != int(expected_generation):
                raise SessionOwnershipError(f"Session '{session_id}' fencing generation mismatch.")

            cur.execute("SELECT enabled, revoked FROM control_agents WHERE agent_id = %s FOR SHARE;", (agent_id,))
            a_row = cur.fetchone()
            if not a_row or bool(a_row[1]) or not bool(a_row[0]):
                raise SessionOwnershipError(f"Agent '{agent_id}' is missing, disabled, or revoked for tenant '{tenant_id}'.")

            if d_state == "DISPATCHED" and d_id:
                return {"already_dispatched": True, "dispatch_id": d_id, "fencing_generation": int(r_gen)}
            if d_state == "DISPATCHING":
                raise SessionOwnershipError(f"Concurrent dispatch already in progress for session '{session_id}'.")

            cur.execute(
                "UPDATE agent_session_ownership SET dispatch_state = 'DISPATCHING', updated_at = EXTRACT(EPOCH FROM clock_timestamp()) WHERE session_id = %s;",
                (session_id,),
            )
            return {"already_dispatched": False, "dispatch_id": None, "fencing_generation": int(r_gen)}

    def complete_session_dispatch(
        self,
        *,
        tenant_id: str,
        session_id: str,
        worker_id: str,
        expected_generation: int,
        dispatch_id: Optional[str] = None,
        failed: bool = False,
    ) -> Dict[str, Any]:
        """Finalizes DISPATCHED or FAILED state, failing closed if session was terminated/fenced mid-flight."""
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT worker_id, lifecycle_state, fencing_generation
                FROM agent_session_ownership
                WHERE session_id = %s
                FOR UPDATE;
                """,
                (session_id,),
            )
            row = cur.fetchone()
            if not row:
                raise SessionOwnershipError(f"Session '{session_id}' missing during dispatch completion.")
            r_worker, r_state, r_gen = row
            if r_worker != worker_id or int(r_gen) != int(expected_generation) or r_state != "RESERVED":
                cur.execute(
                    "UPDATE agent_session_ownership SET dispatch_state = 'FAILED', updated_at = EXTRACT(EPOCH FROM clock_timestamp()) WHERE session_id = %s;",
                    (session_id,),
                )
                raise SessionOwnershipError(
                    f"Session '{session_id}' terminated or fenced during dispatch (state='{r_state}', gen={r_gen})."
                )
            next_d_state = "FAILED" if failed else "DISPATCHED"
            cur.execute(
                """
                UPDATE agent_session_ownership
                SET dispatch_state = %s,
                    dispatch_id = COALESCE(%s, dispatch_id),
                    updated_at = EXTRACT(EPOCH FROM clock_timestamp())
                WHERE session_id = %s;
                """,
                (next_d_state, dispatch_id, session_id),
            )
            return {"dispatch_state": next_d_state, "dispatch_id": dispatch_id}

    def schedule_livekit_cleanup(
        self,
        *,
        tenant_id: str,
        session_id: str,
        cleanup_room: str,
        dispatch_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Marks a terminated/failed session as needing durable LiveKit cleanup."""
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT cleanup_state, cleanup_room
                FROM agent_session_ownership
                WHERE session_id = %s
                FOR UPDATE;
                """,
                (session_id,),
            )
            row = cur.fetchone()
            if not row:
                raise SessionOwnershipError(f"Session '{session_id}' not found for tenant '{tenant_id}'.")
            c_state, existing_room = row
            if c_state == "COMPLETED":
                return {"cleanup_state": "COMPLETED", "cleanup_room": existing_room}
            if existing_room and existing_room != cleanup_room:
                raise SessionOwnershipError(
                    f"Session '{session_id}' cleanup room mismatch (expected '{existing_room}', got '{cleanup_room}')."
                )
            if c_state == "NONE":
                cur.execute(
                    """
                    UPDATE agent_session_ownership
                    SET cleanup_state = 'PENDING',
                        cleanup_room = COALESCE(cleanup_room, %s),
                        dispatch_id = COALESCE(%s, dispatch_id),
                        updated_at = EXTRACT(EPOCH FROM clock_timestamp())
                    WHERE session_id = %s;
                    """,
                    (cleanup_room, dispatch_id, session_id),
                )
                return {"cleanup_state": "PENDING", "cleanup_room": cleanup_room}
            return {"cleanup_state": c_state, "cleanup_room": existing_room or cleanup_room}

    def claim_livekit_cleanup(
        self,
        *,
        tenant_id: str,
        session_id: str,
        cleanup_owner: str,
        lease_ttl_sec: float = 15.0,
        max_attempts: int = 5,
    ) -> Dict[str, Any]:
        """Atomically claims exclusive IN_PROGRESS cleanup ownership using PostgreSQL time."""
        clean_owner = (cleanup_owner or "").strip()
        if not clean_owner:
            raise SessionOwnershipError("cleanup_owner must be non-empty.")
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT lifecycle_state, fencing_generation, dispatch_id,
                       cleanup_state, cleanup_room, cleanup_owner, cleanup_lease_expires_at,
                       cleanup_attempts, cleanup_next_retry_at,
                       EXTRACT(EPOCH FROM clock_timestamp()) AS db_now
                FROM agent_session_ownership
                WHERE session_id = %s
                FOR UPDATE;
                """,
                (session_id,),
            )
            row = cur.fetchone()
            if not row:
                return {"claimed": False, "reason": "NOT_FOUND"}
            l_state, f_gen, d_id, c_state, c_room, c_owner, c_exp, c_att, c_next, db_now = row
            if l_state not in ("TERMINATED", "FAILED", "RECLAIMED"):
                return {"claimed": False, "reason": f"INVALID_LIFECYCLE:{l_state}"}
            if c_state in ("COMPLETED", "PERMANENT_FAILURE"):
                return {"claimed": False, "reason": c_state}
            if c_state == "IN_PROGRESS" and c_exp is not None and float(c_exp) >= float(db_now):
                return {"claimed": False, "reason": "IN_PROGRESS_BY_OTHER", "cleanup_owner": c_owner}
            if c_state == "FAILED_RETRYABLE" and c_next is not None and float(c_next) > float(db_now):
                return {"claimed": False, "reason": "BACKOFF_ACTIVE"}
            if int(c_att or 0) >= int(max_attempts):
                cur.execute(
                    "UPDATE agent_session_ownership SET cleanup_state = 'PERMANENT_FAILURE', updated_at = EXTRACT(EPOCH FROM clock_timestamp()) WHERE session_id = %s;",
                    (session_id,),
                )
                return {"claimed": False, "reason": "PERMANENT_FAILURE"}

            next_attempt = int(c_att or 0) + 1
            cur.execute(
                """
                UPDATE agent_session_ownership
                SET cleanup_state = 'IN_PROGRESS',
                    cleanup_owner = %s,
                    cleanup_lease_expires_at = EXTRACT(EPOCH FROM clock_timestamp()) + %s,
                    cleanup_attempts = %s,
                    updated_at = EXTRACT(EPOCH FROM clock_timestamp())
                WHERE session_id = %s;
                """,
                (clean_owner, float(lease_ttl_sec), next_attempt, session_id),
            )
            return {
                "claimed": True,
                "session_id": session_id,
                "tenant_id": tenant_id,
                "cleanup_room": c_room,
                "dispatch_id": d_id,
                "fencing_generation": int(f_gen),
                "attempt": next_attempt,
            }

    def complete_livekit_cleanup(
        self,
        *,
        tenant_id: str,
        session_id: str,
        cleanup_owner: str,
        success: bool,
        error: Optional[str] = None,
        backoff_sec: float = 1.0,
        max_attempts: int = 5,
    ) -> Dict[str, Any]:
        """Finalizes COMPLETED, FAILED_RETRYABLE, or PERMANENT_FAILURE if caller still owns the cleanup lease."""
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT cleanup_state, cleanup_owner, cleanup_attempts
                FROM agent_session_ownership
                WHERE session_id = %s
                FOR UPDATE;
                """,
                (session_id,),
            )
            row = cur.fetchone()
            if not row:
                raise SessionOwnershipError(f"Session '{session_id}' not found.")
            c_state, c_owner, c_att = row
            if c_state != "IN_PROGRESS" or c_owner != cleanup_owner:
                raise SessionOwnershipError(
                    f"Stale cleanup owner '{cleanup_owner}' cannot finalize cleanup for '{session_id}' (owner='{c_owner}', state='{c_state}')."
                )
            if success:
                cur.execute(
                    """
                    UPDATE agent_session_ownership
                    SET cleanup_state = 'COMPLETED',
                        cleanup_lease_expires_at = NULL,
                        cleanup_next_retry_at = NULL,
                        cleanup_last_error = NULL,
                        updated_at = EXTRACT(EPOCH FROM clock_timestamp())
                    WHERE session_id = %s;
                    """,
                    (session_id,),
                )
                return {"cleanup_state": "COMPLETED", "attempts": int(c_att)}

            is_perm = int(c_att) >= int(max_attempts)
            next_state = "PERMANENT_FAILURE" if is_perm else "FAILED_RETRYABLE"
            delay = float(backoff_sec) * (2 ** max(0, int(c_att) - 1))
            cur.execute(
                """
                UPDATE agent_session_ownership
                SET cleanup_state = %s,
                    cleanup_lease_expires_at = NULL,
                    cleanup_next_retry_at = CASE WHEN %s THEN NULL ELSE EXTRACT(EPOCH FROM clock_timestamp()) + %s END,
                    cleanup_last_error = %s,
                    updated_at = EXTRACT(EPOCH FROM clock_timestamp())
                WHERE session_id = %s;
                """,
                (next_state, is_perm, delay, (error or "cleanup_failed")[:512], session_id),
            )
            return {"cleanup_state": next_state, "attempts": int(c_att), "last_error": error}

    def list_abandoned_livekit_cleanups(
        self,
        *,
        tenant_id: Optional[str] = None,
        batch_size: int = 50,
    ) -> List[Dict[str, Any]]:
        """Discovers abandoned or retryable LiveKit cleanups using nexus_maintenance or tenant_context."""
        ctx_mgr = self.tenant_context(tenant_id) if tenant_id is not None else self.privileged_service_context("livekit_cleanup_reaper")
        with ctx_mgr as cur:
            cur.execute(
                """
                SELECT session_id, tenant_id, agent_id, cleanup_room, dispatch_id,
                       cleanup_state, cleanup_attempts, fencing_generation
                FROM agent_session_ownership
                WHERE lifecycle_state IN ('TERMINATED', 'FAILED', 'RECLAIMED')
                  AND (
                    (cleanup_state IN ('PENDING', 'FAILED_RETRYABLE') AND COALESCE(cleanup_next_retry_at, 0) <= EXTRACT(EPOCH FROM clock_timestamp()))
                    OR (cleanup_state = 'IN_PROGRESS' AND cleanup_lease_expires_at < EXTRACT(EPOCH FROM clock_timestamp()))
                  )
                ORDER BY updated_at ASC
                LIMIT %s;
                """,
                (int(batch_size),),
            )
            cols = [d[0] for d in cur.description]
            return [dict(r) if isinstance(r, dict) else dict(zip(cols, r)) for r in cur.fetchall()]

    # =========================================================================
    # Durable OpenRouter Budget Reservations & Audit Log (Step 2E)
    # =========================================================================

    @staticmethod
    def _row_to_dict(cur: Any, row: Any) -> Optional[Dict[str, Any]]:
        if row is None:
            return None
        if isinstance(row, dict):
            return dict(row)
        cols = [d[0] for d in cur.description]
        return dict(zip(cols, row))

    @staticmethod
    def _insert_openrouter_audit_event(
        cur: Any,
        *,
        reservation_id: str,
        tenant_id: str,
        request_id: str,
        event_type: str,
        from_status: Optional[str],
        to_status: str,
        amount_usd: Optional[float],
        actor_id: str,
        details: Dict[str, Any],
        now_ts: float,
    ) -> None:
        cur.execute(
            """
            INSERT INTO openrouter_budget_audit_log (
                reservation_id, tenant_id, request_id, event_type,
                from_status, to_status, amount_usd, actor_id, details_json, created_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
            """,
            (
                reservation_id,
                tenant_id,
                request_id,
                event_type,
                from_status,
                to_status,
                amount_usd,
                actor_id,
                json.dumps(details, sort_keys=True),
                float(now_ts),
            ),
        )

    def create_openrouter_budget_reservation(
        self,
        *,
        tenant_id: str,
        session_id: str,
        provider: str,
        model_id: str,
        credential_mode: str,
        request_id: str,
        reserved_amount_usd: float,
        currency: str = "USD",
        pricing_tier: Optional[str] = None,
        ttl_sec: float = 300.0,
        reservation_id: Optional[str] = None,
        actor_id: str = "runtime",
        max_total_spend_usd: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Atomically create or idempotently return a durable OpenRouter budget reservation."""
        if not tenant_id or not request_id:
            raise ValueError("tenant_id and request_id are required")
        amt = float(reserved_amount_usd)
        if amt < 0 or amt != amt:
            raise ValueError("reserved_amount_usd must be finite and non-negative")

        now_ts = time.time()
        expires_at = now_ts + max(1.0, float(ttl_sec))
        res_id = reservation_id or f"or_res_{secrets.token_hex(12)}"

        with self.tenant_context(tenant_id) as cur:
            if max_total_spend_usd is not None:
                cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s));", (tenant_id,))
            cur.execute(
                """
                SELECT reservation_id, tenant_id, session_id, provider, model_id,
                       credential_mode, request_id, reserved_amount_usd, confirmed_cost_usd,
                       currency, status, pricing_tier, settlement_reason, raw_usage_json,
                       reconciled_by, reconciled_at, expires_at, created_at, updated_at
                FROM openrouter_budget_reservations
                WHERE tenant_id = %s AND request_id = %s
                FOR UPDATE;
                """,
                (tenant_id, request_id),
            )
            existing = self._row_to_dict(cur, cur.fetchone())
            if existing is not None:
                existing["idempotent_replay"] = True
                return existing

            if max_total_spend_usd is not None:
                cur.execute(
                    """
                    SELECT COALESCE(SUM(
                        CASE
                            WHEN status IN ('RESERVED', 'UNKNOWN') THEN reserved_amount_usd
                            WHEN status IN ('SETTLED', 'RECONCILED_CONFIRMED') THEN COALESCE(confirmed_cost_usd, 0.0)
                            ELSE 0.0
                        END
                    ), 0.0) AS total_committed_usd
                    FROM openrouter_budget_reservations
                    WHERE tenant_id = %s;
                    """,
                    (tenant_id,),
                )
                c_row = cur.fetchone()
                committed = float((c_row["total_committed_usd"] if isinstance(c_row, dict) else c_row[0]) or 0.0)
                if committed + amt > float(max_total_spend_usd) + 1e-12:
                    raise ModelPersistenceError(
                        f"Durable OpenRouter budget exceeded for tenant={tenant_id!r}: "
                        f"committed={committed:.6f} + reserve={amt:.6f} > limit={float(max_total_spend_usd):.6f}"
                    )

            cur.execute(
                """
                INSERT INTO openrouter_budget_reservations (
                    reservation_id, tenant_id, session_id, provider, model_id,
                    credential_mode, request_id, reserved_amount_usd, confirmed_cost_usd,
                    currency, status, pricing_tier, settlement_reason, raw_usage_json,
                    reconciled_by, reconciled_at, expires_at, created_at, updated_at
                ) VALUES (
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, NULL,
                    %s, 'RESERVED', %s, NULL, NULL,
                    NULL, NULL, %s, %s, %s
                )
                RETURNING reservation_id, tenant_id, session_id, provider, model_id,
                          credential_mode, request_id, reserved_amount_usd, confirmed_cost_usd,
                          currency, status, pricing_tier, settlement_reason, raw_usage_json,
                          reconciled_by, reconciled_at, expires_at, created_at, updated_at;
                """,
                (
                    res_id,
                    tenant_id,
                    session_id,
                    provider,
                    model_id,
                    credential_mode,
                    request_id,
                    amt,
                    currency,
                    pricing_tier,
                    expires_at,
                    now_ts,
                    now_ts,
                ),
            )
            created = self._row_to_dict(cur, cur.fetchone())
            self._insert_openrouter_audit_event(
                cur,
                reservation_id=res_id,
                tenant_id=tenant_id,
                request_id=request_id,
                event_type="RESERVED",
                from_status=None,
                to_status="RESERVED",
                amount_usd=amt,
                actor_id=actor_id,
                details={"session_id": session_id, "provider": provider, "model_id": model_id, "currency": currency},
                now_ts=now_ts,
            )
            created["idempotent_replay"] = False
            return created

    def settle_openrouter_budget_reservation(
        self,
        *,
        tenant_id: str,
        request_id: str,
        target_status: str,
        confirmed_cost_usd: Optional[float] = None,
        settlement_reason: Optional[str] = None,
        raw_usage_json: Optional[str] = None,
        actor_id: str = "runtime",
    ) -> Dict[str, Any]:
        """Atomically transition a RESERVED OpenRouter reservation to SETTLED, UNKNOWN, or FAILED_BEFORE_DISPATCH."""
        allowed_targets = {"SETTLED", "UNKNOWN", "FAILED_BEFORE_DISPATCH"}
        if target_status not in allowed_targets:
            raise ValueError(f"Unsupported target_status {target_status!r}; expected one of {sorted(allowed_targets)}")
        if confirmed_cost_usd is not None:
            cost_val = float(confirmed_cost_usd)
            if cost_val < 0 or cost_val != cost_val:
                raise ValueError("confirmed_cost_usd must be finite and non-negative")
        else:
            cost_val = None

        now_ts = time.time()
        terminal_or_settled = {"SETTLED", "FAILED_BEFORE_DISPATCH", "RECONCILED_ZERO", "RECONCILED_CONFIRMED"}

        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT reservation_id, tenant_id, session_id, provider, model_id,
                       credential_mode, request_id, reserved_amount_usd, confirmed_cost_usd,
                       currency, status, pricing_tier, settlement_reason, raw_usage_json,
                       reconciled_by, reconciled_at, expires_at, created_at, updated_at
                FROM openrouter_budget_reservations
                WHERE tenant_id = %s AND request_id = %s
                FOR UPDATE;
                """,
                (tenant_id, request_id),
            )
            row = self._row_to_dict(cur, cur.fetchone())
            if row is None:
                raise ModelPersistenceError(
                    f"OpenRouter budget reservation not found for tenant={tenant_id!r}, request_id={request_id!r}"
                )

            current_status = row["status"]
            if current_status in terminal_or_settled or (current_status == "UNKNOWN" and target_status == "UNKNOWN"):
                row["idempotent_replay"] = True
                return row
            if current_status == "UNKNOWN":
                raise InvalidStateTransitionError(
                    f"Ambiguous UNKNOWN reservation {request_id!r} cannot transition to {target_status!r} without reconciliation"
                )
            if current_status != "RESERVED":
                raise InvalidStateTransitionError(
                    f"Cannot settle reservation {request_id!r} from status {current_status!r} to {target_status!r}"
                )

            cur.execute(
                """
                UPDATE openrouter_budget_reservations
                SET status = %s,
                    confirmed_cost_usd = %s,
                    settlement_reason = %s,
                    raw_usage_json = %s,
                    updated_at = %s
                WHERE reservation_id = %s
                RETURNING reservation_id, tenant_id, session_id, provider, model_id,
                          credential_mode, request_id, reserved_amount_usd, confirmed_cost_usd,
                          currency, status, pricing_tier, settlement_reason, raw_usage_json,
                          reconciled_by, reconciled_at, expires_at, created_at, updated_at;
                """,
                (
                    target_status,
                    cost_val,
                    settlement_reason,
                    raw_usage_json,
                    now_ts,
                    row["reservation_id"],
                ),
            )
            updated = self._row_to_dict(cur, cur.fetchone())
            self._insert_openrouter_audit_event(
                cur,
                reservation_id=row["reservation_id"],
                tenant_id=tenant_id,
                request_id=request_id,
                event_type=target_status,
                from_status=current_status,
                to_status=target_status,
                amount_usd=cost_val if cost_val is not None else float(row["reserved_amount_usd"]),
                actor_id=actor_id,
                details={"reason": settlement_reason or ""},
                now_ts=now_ts,
            )
            updated["idempotent_replay"] = False
            return updated


    def _record_rejected_reconciliation_audit(
        self,
        *,
        tenant_id: str,
        request_id: str,
        operator_id: str,
        reason: str,
        error_detail: str,
    ) -> None:
        """Persist a RECONCILE_REJECTED audit entry without altering the UNKNOWN reservation state."""
        now_ts = time.time()
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT reservation_id, status
                FROM openrouter_budget_reservations
                WHERE tenant_id = %s AND request_id = %s
                FOR UPDATE;
                """,
                (tenant_id, request_id),
            )
            row = self._row_to_dict(cur, cur.fetchone())
            if row is not None:
                self._insert_openrouter_audit_event(
                    cur,
                    reservation_id=row["reservation_id"],
                    tenant_id=tenant_id,
                    request_id=request_id,
                    event_type="RECONCILE_REJECTED",
                    from_status=row["status"],
                    to_status=row["status"],
                    amount_usd=None,
                    actor_id=operator_id,
                    details={"reason": reason, "error": error_detail},
                    now_ts=now_ts,
                )

    def reconcile_openrouter_budget_reservation(
        self,
        *,
        tenant_id: str,
        request_id: str,
        operator_id: str,
        authoritative_zero_usage: bool = False,
        confirmed_cost_usd: Optional[float] = None,
        reason: str = "",
        raw_usage_json: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Reconcile an ambiguous UNKNOWN reservation only with explicit authoritative evidence."""
        if not operator_id:
            raise ValueError("operator_id is required")

        # Validate explicit evidence before mutating state; audit rejections fail-closed.
        evidence_error: Optional[str] = None
        if authoritative_zero_usage and confirmed_cost_usd is not None:
            evidence_error = "Conflicting reconciliation evidence: cannot supply both authoritative_zero_usage and confirmed_cost_usd"
        elif not authoritative_zero_usage:
            if confirmed_cost_usd is None:
                evidence_error = "Missing reconciliation evidence: require authoritative_zero_usage=True or finite non-negative confirmed_cost_usd"
            else:
                try:
                    c_val = float(confirmed_cost_usd)
                    if c_val < 0 or c_val != c_val or c_val == float("inf"):
                        evidence_error = "Malformed confirmed_cost_usd: must be finite and non-negative"
                except (TypeError, ValueError):
                    evidence_error = "Malformed confirmed_cost_usd: not a valid number"

        if evidence_error is not None:
            self._record_rejected_reconciliation_audit(
                tenant_id=tenant_id,
                request_id=request_id,
                operator_id=operator_id,
                reason=reason,
                error_detail=evidence_error,
            )
            raise ValueError(evidence_error)

        now_ts = time.time()
        target_status = "RECONCILED_ZERO" if authoritative_zero_usage else "RECONCILED_CONFIRMED"
        final_cost = 0.0 if authoritative_zero_usage else float(confirmed_cost_usd)

        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT reservation_id, tenant_id, session_id, provider, model_id,
                       credential_mode, request_id, reserved_amount_usd, confirmed_cost_usd,
                       currency, status, pricing_tier, settlement_reason, raw_usage_json,
                       reconciled_by, reconciled_at, expires_at, created_at, updated_at
                FROM openrouter_budget_reservations
                WHERE tenant_id = %s AND request_id = %s
                FOR UPDATE;
                """,
                (tenant_id, request_id),
            )
            row = self._row_to_dict(cur, cur.fetchone())
            if row is None:
                raise ModelPersistenceError(
                    f"OpenRouter budget reservation not found for tenant={tenant_id!r}, request_id={request_id!r}"
                )

            current_status = row["status"]
            if current_status in {"RECONCILED_ZERO", "RECONCILED_CONFIRMED"}:
                row["idempotent_replay"] = True
                return row
            if current_status != "UNKNOWN":
                raise InvalidStateTransitionError(
                    f"Cannot reconcile reservation {request_id!r} in status {current_status!r}; expected 'UNKNOWN'"
                )

            cur.execute(
                """
                UPDATE openrouter_budget_reservations
                SET status = %s,
                    confirmed_cost_usd = %s,
                    settlement_reason = %s,
                    raw_usage_json = COALESCE(%s, raw_usage_json),
                    reconciled_by = %s,
                    reconciled_at = %s,
                    updated_at = %s
                WHERE reservation_id = %s
                RETURNING reservation_id, tenant_id, session_id, provider, model_id,
                          credential_mode, request_id, reserved_amount_usd, confirmed_cost_usd,
                          currency, status, pricing_tier, settlement_reason, raw_usage_json,
                          reconciled_by, reconciled_at, expires_at, created_at, updated_at;
                """,
                (
                    target_status,
                    final_cost,
                    reason or target_status,
                    raw_usage_json,
                    operator_id,
                    now_ts,
                    now_ts,
                    row["reservation_id"],
                ),
            )
            updated = self._row_to_dict(cur, cur.fetchone())
            self._insert_openrouter_audit_event(
                cur,
                reservation_id=row["reservation_id"],
                tenant_id=tenant_id,
                request_id=request_id,
                event_type=target_status,
                from_status=current_status,
                to_status=target_status,
                amount_usd=final_cost,
                actor_id=operator_id,
                details={"reason": reason, "authoritative_zero_usage": authoritative_zero_usage},
                now_ts=now_ts,
            )
            updated["idempotent_replay"] = False
            return updated


    def get_openrouter_budget_reservation(
        self,
        *,
        tenant_id: str,
        request_id: str,
    ) -> Optional[Dict[str, Any]]:
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT reservation_id, tenant_id, session_id, provider, model_id,
                       credential_mode, request_id, reserved_amount_usd, confirmed_cost_usd,
                       currency, status, pricing_tier, settlement_reason, raw_usage_json,
                       reconciled_by, reconciled_at, expires_at, created_at, updated_at
                FROM openrouter_budget_reservations
                WHERE tenant_id = %s AND request_id = %s;
                """,
                (tenant_id, request_id),
            )
            return self._row_to_dict(cur, cur.fetchone())

    def list_openrouter_budget_reservations(
        self,
        *,
        tenant_id: str,
        status: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        with self.tenant_context(tenant_id) as cur:
            if status is not None:
                cur.execute(
                    """
                    SELECT reservation_id, tenant_id, session_id, provider, model_id,
                           credential_mode, request_id, reserved_amount_usd, confirmed_cost_usd,
                           currency, status, pricing_tier, settlement_reason, raw_usage_json,
                           reconciled_by, reconciled_at, expires_at, created_at, updated_at
                    FROM openrouter_budget_reservations
                    WHERE tenant_id = %s AND status = %s
                    ORDER BY created_at DESC
                    LIMIT %s;
                    """,
                    (tenant_id, status, int(limit)),
                )
            else:
                cur.execute(
                    """
                    SELECT reservation_id, tenant_id, session_id, provider, model_id,
                           credential_mode, request_id, reserved_amount_usd, confirmed_cost_usd,
                           currency, status, pricing_tier, settlement_reason, raw_usage_json,
                           reconciled_by, reconciled_at, expires_at, created_at, updated_at
                    FROM openrouter_budget_reservations
                    WHERE tenant_id = %s
                    ORDER BY created_at DESC
                    LIMIT %s;
                    """,
                    (tenant_id, int(limit)),
                )
            cols = [d[0] for d in cur.description]
            return [dict(r) if isinstance(r, dict) else dict(zip(cols, r)) for r in cur.fetchall()]

    def list_openrouter_budget_audit_log(
        self,
        *,
        tenant_id: str,
        request_id: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        with self.tenant_context(tenant_id) as cur:
            if request_id is not None:
                cur.execute(
                    """
                    SELECT audit_id, reservation_id, tenant_id, request_id, event_type,
                           from_status, to_status, amount_usd, actor_id, details_json, created_at
                    FROM openrouter_budget_audit_log
                    WHERE tenant_id = %s AND request_id = %s
                    ORDER BY audit_id ASC
                    LIMIT %s;
                    """,
                    (tenant_id, request_id, int(limit)),
                )
            else:
                cur.execute(
                    """
                    SELECT audit_id, reservation_id, tenant_id, request_id, event_type,
                           from_status, to_status, amount_usd, actor_id, details_json, created_at
                    FROM openrouter_budget_audit_log
                    WHERE tenant_id = %s
                    ORDER BY audit_id ASC
                    LIMIT %s;
                    """,
                    (tenant_id, int(limit)),
                )
            cols = [d[0] for d in cur.description]
            return [dict(r) if isinstance(r, dict) else dict(zip(cols, r)) for r in cur.fetchall()]

    def expire_non_ambiguous_openrouter_reservations(
        self,
        *,
        tenant_id: Optional[str] = None,
        now_ts: Optional[float] = None,
        actor_id: str = "maintenance",
    ) -> Dict[str, Any]:
        """
        Expire timed-out RESERVED reservations only.
        INVARIANT: Ambiguous UNKNOWN reservations are NEVER expired or released without explicit evidence.
        """
        cutoff = float(now_ts) if now_ts is not None else time.time()
        ctx_mgr = (
            self.tenant_context(tenant_id)
            if tenant_id is not None
            else self.privileged_service_context("openrouter_reservation_expiry")
        )
        expired_ids: List[str] = []
        with ctx_mgr as cur:
            cur.execute(
                """
                SELECT reservation_id, tenant_id, request_id, reserved_amount_usd
                FROM openrouter_budget_reservations
                WHERE status = 'RESERVED'
                  AND expires_at <= %s
                FOR UPDATE SKIP LOCKED;
                """,
                (cutoff,),
            )
            cols = [d[0] for d in cur.description]
            rows = [dict(r) if isinstance(r, dict) else dict(zip(cols, r)) for r in cur.fetchall()]
            for row in rows:
                cur.execute(
                    """
                    UPDATE openrouter_budget_reservations
                    SET status = 'EXPIRED',
                        settlement_reason = 'RESERVATION_EXPIRED',
                        updated_at = %s
                    WHERE reservation_id = %s;
                    """,
                    (cutoff, row["reservation_id"]),
                )
                self._insert_openrouter_audit_event(
                    cur,
                    reservation_id=row["reservation_id"],
                    tenant_id=row["tenant_id"],
                    request_id=row["request_id"],
                    event_type="EXPIRED",
                    from_status="RESERVED",
                    to_status="EXPIRED",
                    amount_usd=0.0,
                    actor_id=actor_id,
                    details={"cutoff": cutoff},
                    now_ts=cutoff,
                )
                expired_ids.append(row["request_id"])
        return {"expired_count": len(expired_ids), "expired_request_ids": expired_ids}

    def get_openrouter_held_spend_usd(self, *, tenant_id: str) -> float:
        """
        Return active held spend (RESERVED + UNKNOWN) for a tenant.
        Settled, expired, failed-before-dispatch, and reconciled reservations are excluded.
        """
        if not tenant_id or not str(tenant_id).strip():
            raise ValueError("tenant_id is required for get_openrouter_held_spend_usd")
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT COALESCE(SUM(reserved_amount_usd), 0.0) AS total_held_usd
                FROM openrouter_budget_reservations
                WHERE tenant_id = %s
                  AND status IN ('RESERVED', 'UNKNOWN');
                """,
                (tenant_id,),
            )
            row = cur.fetchone()
            val = row["total_held_usd"] if isinstance(row, dict) else row[0]
            return float(val or 0.0)

    def get_openrouter_total_spend_usd(self, *, tenant_id: str) -> float:
        """Return total committed spend (active RESERVED/UNKNOWN + finalized SETTLED/RECONCILED_CONFIRMED) for a tenant."""
        if not tenant_id or not str(tenant_id).strip():
            raise ValueError("tenant_id is required for get_openrouter_total_spend_usd")
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT COALESCE(SUM(
                    CASE
                        WHEN status IN ('RESERVED', 'UNKNOWN') THEN reserved_amount_usd
                        WHEN status IN ('SETTLED', 'RECONCILED_CONFIRMED') THEN COALESCE(confirmed_cost_usd, 0.0)
                        ELSE 0.0
                    END
                ), 0.0) AS total_spend_usd
                FROM openrouter_budget_reservations
                WHERE tenant_id = %s;
                """,
                (tenant_id,),
            )
            row = cur.fetchone()
            val = row["total_spend_usd"] if isinstance(row, dict) else row[0]
            return float(val or 0.0)

    def reclaim_abandoned_reservations(
        self,
        *,
        tenant_id: Optional[str] = None,
        grace_period_sec: float = 5.0,
        batch_size: Optional[int] = None,
        statement_timeout_ms: int = 5000,
        maintenance_actor: str = "session_reservation_reaper",
    ) -> List[Dict[str, Any]]:
        """
        Atomically reclaims expired RESERVED session ownership leases using PostgreSQL time,
        bumping fencing_generation so stale workers can never activate or renew.
        ACTIVE sessions are never reclaimed. Fails closed on invalid args or DB errors.
        """
        if grace_period_sec < 0:
            raise SessionOwnershipError("grace_period_sec must be non-negative.")
        if batch_size is not None and batch_size <= 0:
            raise SessionOwnershipError("batch_size must be strictly positive when specified.")
        if statement_timeout_ms <= 0:
            raise SessionOwnershipError("statement_timeout_ms must be strictly positive.")
        clean_actor = (maintenance_actor or "").strip()
        if not clean_actor:
            raise SessionOwnershipError("maintenance_actor must be non-empty.")

        ctx_mgr = (
            self.tenant_context(tenant_id)
            if tenant_id is not None
            else self.privileged_service_context(clean_actor)
        )
        with ctx_mgr as cur:
            return _execute_reclaim_abandoned_reservations(
                cur,
                tenant_id=tenant_id,
                grace_period_sec=grace_period_sec,
                batch_size=batch_size,
                statement_timeout_ms=statement_timeout_ms,
                maintenance_actor=clean_actor,
            )["reclaimed"]

    def upsert_model_config(self, tenant_id: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
        now = time.time()
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                INSERT INTO control_model_configs
                (tenant_id, model_id, credential_mode, fallback_models, enabled, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, model_id) DO UPDATE SET
                    credential_mode = EXCLUDED.credential_mode,
                    fallback_models = EXCLUDED.fallback_models,
                    enabled = EXCLUDED.enabled,
                    updated_at = EXCLUDED.updated_at;
                """,
                (
                    tenant_id,
                    cfg["model_id"],
                    cfg["credential_mode"],
                    json.dumps(cfg.get("fallback_models", [])),
                    bool(cfg.get("enabled", True)),
                    now,
                ),
            )
        return {**cfg, "tenant_id": tenant_id, "updated_at": now}

    def list_model_configs(self, tenant_id: str) -> List[Dict[str, Any]]:
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                "SELECT tenant_id, model_id, credential_mode, fallback_models, enabled, updated_at FROM control_model_configs ORDER BY model_id ASC;"
            )
            cols = [d[0] for d in cur.description]
            return [dict(r) if isinstance(r, dict) else dict(zip(cols, r)) for r in cur.fetchall()]

    # -----------------------------------------------------------------------
    # Task 2: Usage Ledger & Metering under RLS (OpenRouter Attribution)
    # -----------------------------------------------------------------------

    def record_usage(
        self,
        tenant_id: str,
        model_id: str,
        provider: str,
        prompt_tokens: int,
        cached_tokens: int,
        completion_tokens: int,
        cost_usd: float,
        agent_id: Optional[str] = None,
        credential_mode: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> bool:
        """
        Records metered usage strictly under transaction-scoped tenant context.
        Duplicate `request_id` inserts for the same tenant are prevented idempotently.
        """
        total_tokens = prompt_tokens + completion_tokens
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                INSERT INTO model_usage_ledger
                (tenant_id, model_id, provider, agent_id, credential_mode, request_id,
                 prompt_tokens, cached_tokens, completion_tokens, total_tokens, cost_usd, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, request_id) WHERE request_id IS NOT NULL DO NOTHING;
                """,
                (
                    tenant_id,
                    model_id,
                    provider,
                    agent_id,
                    credential_mode,
                    request_id,
                    prompt_tokens,
                    cached_tokens,
                    completion_tokens,
                    total_tokens,
                    cost_usd,
                    time.time(),
                ),
            )
            return cur.rowcount > 0

    def query_tenant_usage(self, tenant_id: str) -> List[Dict[str, Any]]:
        """Queries usage ledger strictly scoped by RLS policy."""
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT id, tenant_id, model_id, provider, agent_id, credential_mode, request_id,
                       prompt_tokens, cached_tokens, completion_tokens, total_tokens, cost_usd, created_at
                FROM model_usage_ledger
                ORDER BY id ASC;
                """
            )
            cols = [desc[0] for desc in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]


    # -----------------------------------------------------------------------
    # Protected Platform Central OpenRouter Credential Management (DEC-009)
    # -----------------------------------------------------------------------

    PLATFORM_CENTRAL_TENANT_ID = "__nexus_central__"

    def health_check(self) -> bool:
        """Actively verifies Postgres runtime connectivity."""
        try:
            with self._checkout_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1 AS ok;")
                    row = cur.fetchone()
                    if row is None:
                        return False
                    val = row["ok"] if isinstance(row, dict) else row[0]
                    return val == 1
        except Exception:
            return False

    def store_central_openrouter_credential(
        self, raw_api_key: str, bootstrap_actor: str = "platform_bootstrap"
    ) -> None:
        """
        Stores the platform central OpenRouter API key encrypted with `nexcred:v2` AAD
        under dedicated central tenant namespace (`__nexus_central__`) and audits the write.
        """
        if not raw_api_key or not raw_api_key.strip():
            raise ValueError("Central OpenRouter API key must be non-empty.")
        self.store_tenant_credential(
            self.PLATFORM_CENTRAL_TENANT_ID,
            "openrouter",
            raw_api_key.strip(),
        )
        try:
            with self.tenant_context(self.PLATFORM_CENTRAL_TENANT_ID) as cur:
                cur.execute(
                    """
                    INSERT INTO nexus_maintenance_audit_log
                    (service_name, operation, target_tenant_id, records_affected, status, details, executed_at)
                    VALUES (%s, %s, %s, 1, 'SUCCESS', %s, %s);
                    """,
                    (
                        "central_credential_vault",
                        "store_central_openrouter_credential",
                        self.PLATFORM_CENTRAL_TENANT_ID,
                        json.dumps({"actor": bootstrap_actor, "provider": "openrouter"}),
                        time.time(),
                    ),
                )
        except Exception:
            logger.warning("Audit log write skipped during central OpenRouter credential store.")

    def get_central_openrouter_credential(
        self, requesting_tenant_id: str, reason: str = "central_inference"
    ) -> Optional[str]:
        """
        Retrieves the protected encrypted central OpenRouter API key after verifying a valid
        requesting tenant context and recording an access audit trail without exposing secrets.
        """
        clean_tenant = (requesting_tenant_id or "").strip()
        if not clean_tenant:
            raise ValueError("Valid requesting_tenant_id is required to access central OpenRouter credential.")
        secret = self.get_tenant_credential(self.PLATFORM_CENTRAL_TENANT_ID, "openrouter")
        if secret:
            logger.info(
                "AUDIT: CENTRAL OpenRouter credential accessed for tenant='%s' reason='%s'.",
                clean_tenant,
                reason,
            )
        return secret

    def bootstrap_central_openrouter_credential_from_env(
        self, env_var: str = "NEXUS_BOOTSTRAP_OPENROUTER_CENTRAL_API_KEY"
    ) -> bool:
        """Out-of-band bootstrap helper encrypting raw bootstrap env key into PostgreSQL."""
        raw = (os.environ.get(env_var) or "").strip()
        if not raw:
            return False
        self.store_central_openrouter_credential(raw, bootstrap_actor="env_bootstrap_cli")
        return True


    # -----------------------------------------------------------------------
    # Stage 3D.7: Tenant-Scoped Operational Summary (Read-Only, Redacted)
    # -----------------------------------------------------------------------

    @staticmethod
    def _redact_ops_text(text: str) -> str:
        import re
        from src.core.db_config import redact_exception_message

        cleaned = redact_exception_message(text)
        cleaned = re.sub(r"Bearer\s+[A-Za-z0-9._\-]+", "Bearer [REDACTED]", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\bsk-[A-Za-z0-9_\-]{8,}", "[REDACTED_KEY]", cleaned)
        cleaned = re.sub(r"\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+", "[REDACTED_JWT]", cleaned)
        return cleaned

    def get_operational_summary(
        self,
        tenant_id: str,
        *,
        include_usage: bool = False,
        include_maintenance: bool = False,
    ) -> Dict[str, Any]:
        """
        Returns a strictly tenant-scoped, redacted operational summary under RLS.
        Distinguishes unavailable sections from zero counts and never exposes secrets,
        JWTs, encrypted arguments, or raw tool payloads.
        """
        clean_tenant = (tenant_id or "").strip()
        if not clean_tenant:
            raise ModelPersistenceError("tenant_id is required for operational summary.")

        with self.tenant_context(clean_tenant) as cur:
            # 1. Agent counts
            cur.execute(
                """
                SELECT
                    COUNT(*)::INT AS total,
                    COUNT(*) FILTER (WHERE enabled = TRUE AND revoked = FALSE)::INT AS enabled,
                    COUNT(*) FILTER (WHERE enabled = FALSE AND revoked = FALSE)::INT AS disabled,
                    COUNT(*) FILTER (WHERE revoked = TRUE)::INT AS revoked
                FROM control_agents;
                """
            )
            ar = cur.fetchone()
            agents_summary = {
                "available": True,
                "total": int(ar[0]),
                "enabled": int(ar[1]),
                "disabled": int(ar[2]),
                "revoked": int(ar[3]),
            }

            # 2. Session counts
            cur.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE lifecycle_state IN ('RESERVED', 'ACTIVE'))::INT AS active,
                    COUNT(*) FILTER (WHERE lifecycle_state = 'TERMINATED')::INT AS completed,
                    COUNT(*) FILTER (WHERE lifecycle_state IN ('FAILED', 'RECLAIMED'))::INT AS failed_or_reclaimed,
                    COUNT(*)::INT AS total
                FROM agent_session_ownership;
                """
            )
            sr = cur.fetchone()
            sessions_counts = {
                "available": True,
                "active": int(sr[0]),
                "completed": int(sr[1]),
                "failed_or_reclaimed": int(sr[2]),
                "total": int(sr[3]),
            }

            # 3. Tool execution & approval counts
            cur.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE status = 'PENDING_APPROVAL')::INT AS pending_approval,
                    COUNT(*) FILTER (WHERE status = 'PENDING' AND requires_human_approval = TRUE)::INT AS pending_execution,
                    COUNT(*) FILTER (WHERE status = 'EXECUTING')::INT AS executing,
                    COUNT(*) FILTER (WHERE status = 'COMMITTED')::INT AS committed,
                    COUNT(*) FILTER (WHERE status = 'FAILED')::INT AS failed,
                    COUNT(*) FILTER (WHERE status = 'UNKNOWN' OR reconciliation_required = TRUE)::INT AS unknown,
                    COUNT(*) FILTER (WHERE status = 'EXPIRED')::INT AS expired,
                    COUNT(*) FILTER (WHERE status = 'REJECTED')::INT AS rejected,
                    COUNT(*)::INT AS total
                FROM model_tool_executions;
                """
            )
            tr = cur.fetchone()
            executions_summary = {
                "available": True,
                "pending_approval": int(tr[0]),
                "pending_execution": int(tr[1]),
                "executing": int(tr[2]),
                "committed": int(tr[3]),
                "failed": int(tr[4]),
                "unknown": int(tr[5]),
                "expired": int(tr[6]),
                "rejected": int(tr[7]),
                "total": int(tr[8]),
            }

            # Pending approvals & UNKNOWN executions (metadata only, never encrypted_arguments or raw args)
            cur.execute(
                """
                SELECT tool_execution_id, tool_name, status, session_id, agent_id,
                       requested_by, approved_by, approval_expires_at, updated_at
                FROM model_tool_executions
                WHERE status = 'PENDING_APPROVAL'
                   OR (status = 'PENDING' AND requires_human_approval = TRUE)
                ORDER BY updated_at DESC
                LIMIT 20;
                """
            )
            pending_approvals = [
                {
                    "tool_execution_id": r[0],
                    "tool_name": r[1],
                    "status": r[2],
                    "session_id": r[3],
                    "agent_id": r[4],
                    "requested_by": r[5],
                    "approved_by": r[6],
                    "approval_expires_at": float(r[7]) if r[7] is not None else None,
                    "updated_at": float(r[8]) if r[8] is not None else None,
                }
                for r in cur.fetchall()
            ]

            cur.execute(
                """
                SELECT tool_execution_id, tool_name, status, session_id, agent_id,
                       error_details, reconciliation_required, updated_at
                FROM model_tool_executions
                WHERE status = 'UNKNOWN' OR reconciliation_required = TRUE
                ORDER BY updated_at DESC
                LIMIT 20;
                """
            )
            unknown_executions = [
                {
                    "tool_execution_id": r[0],
                    "tool_name": r[1],
                    "status": r[2],
                    "session_id": r[3],
                    "agent_id": r[4],
                    "error_message": self._redact_ops_text(str(r[5])) if r[5] else None,
                    "reconciliation_required": bool(r[6]),
                    "updated_at": float(r[7]) if r[7] is not None else None,
                }
                for r in cur.fetchall()
            ]

            # 4. Usage & cost (only if caller has usage:read)
            if include_usage:
                cur.execute(
                    """
                    SELECT provider, model_id,
                           COUNT(*)::INT AS requests,
                           COALESCE(SUM(prompt_tokens), 0)::BIGINT AS prompt_tokens,
                           COALESCE(SUM(cached_tokens), 0)::BIGINT AS cached_tokens,
                           COALESCE(SUM(completion_tokens), 0)::BIGINT AS completion_tokens,
                           COALESCE(SUM(total_tokens), 0)::BIGINT AS total_tokens,
                           COALESCE(SUM(cost_usd), 0.0)::DOUBLE PRECISION AS recorded_cost_usd
                    FROM model_usage_ledger
                    GROUP BY provider, model_id
                    ORDER BY requests DESC, model_id ASC;
                    """
                )
                by_provider_model = [
                    {
                        "provider": r[0],
                        "model_id": r[1],
                        "requests": int(r[2]),
                        "prompt_tokens": int(r[3]),
                        "cached_tokens": int(r[4]),
                        "completion_tokens": int(r[5]),
                        "total_tokens": int(r[6]),
                        "recorded_cost_usd": round(float(r[7]), 8),
                    }
                    for r in cur.fetchall()
                ]

                cur.execute(
                    """
                    SELECT COALESCE(agent_id, 'unattributed') AS agent_id,
                           COUNT(*)::INT AS requests,
                           COALESCE(SUM(total_tokens), 0)::BIGINT AS total_tokens,
                           COALESCE(SUM(cost_usd), 0.0)::DOUBLE PRECISION AS recorded_cost_usd
                    FROM model_usage_ledger
                    GROUP BY COALESCE(agent_id, 'unattributed')
                    ORDER BY requests DESC, agent_id ASC;
                    """
                )
                by_agent = [
                    {
                        "agent_id": r[0],
                        "requests": int(r[1]),
                        "total_tokens": int(r[2]),
                        "recorded_cost_usd": round(float(r[3]), 8),
                    }
                    for r in cur.fetchall()
                ]

                cur.execute(
                    """
                    SELECT
                        COUNT(*) FILTER (WHERE status IN ('FAILED', 'EXPIRED', 'RELEASED'))::INT AS failed_or_incomplete,
                        COUNT(*) FILTER (WHERE status IN ('UNKNOWN', 'RESERVED'))::INT AS unknown_or_unreconciled,
                        COUNT(*) FILTER (
                            WHERE status IN ('UNKNOWN', 'FAILED')
                               OR (status = 'SETTLED' AND confirmed_cost_usd IS NULL)
                        )::INT AS missing_usage_records
                    FROM openrouter_budget_reservations;
                    """
                )
                br = cur.fetchone()
                usage_summary = {
                    "available": True,
                    "total_requests": sum(m["requests"] for m in by_provider_model),
                    "total_prompt_tokens": sum(m["prompt_tokens"] for m in by_provider_model),
                    "total_cached_tokens": sum(m["cached_tokens"] for m in by_provider_model),
                    "total_completion_tokens": sum(m["completion_tokens"] for m in by_provider_model),
                    "total_tokens": sum(m["total_tokens"] for m in by_provider_model),
                    "recorded_cost_usd": round(sum(m["recorded_cost_usd"] for m in by_provider_model), 8),
                    "failed_or_incomplete_reservations": int(br[0]),
                    "unknown_or_unreconciled_reservations": int(br[1]),
                    "missing_usage_records": int(br[2]),
                    "by_provider_model": by_provider_model,
                    "by_agent": by_agent,
                }
            else:
                usage_summary = {
                    "available": False,
                    "reason": "Missing usage:read permission.",
                }

            # 5. Recent operational errors (redacted, bounded, correlation IDs)
            recent_errors: List[Dict[str, Any]] = []
            cur.execute(
                """
                SELECT tool_execution_id, tool_name, status, session_id, agent_id, error_details, updated_at
                FROM model_tool_executions
                WHERE status IN ('FAILED', 'UNKNOWN', 'EXPIRED', 'REJECTED')
                ORDER BY updated_at DESC
                LIMIT 15;
                """
            )
            for r in cur.fetchall():
                recent_errors.append(
                    {
                        "category": "tool_execution",
                        "correlation_id": r[0],
                        "status": r[2],
                        "summary": f"{r[1]} ({r[2]})" + (f": {self._redact_ops_text(str(r[5]))}" if r[5] else ""),
                        "session_id": r[3],
                        "agent_id": r[4],
                        "timestamp": float(r[6]) if r[6] is not None else None,
                    }
                )

            cur.execute(
                """
                SELECT worker_id, operation, details, created_at
                FROM runtime_worker_audit_events
                WHERE operation IN ('RECONCILE_UNHEALTHY', 'HEARTBEAT_EXPIRED', 'ERROR')
                ORDER BY created_at DESC
                LIMIT 10;
                """
            )
            for r in cur.fetchall():
                recent_errors.append(
                    {
                        "category": "worker_health",
                        "correlation_id": r[0],
                        "status": r[1],
                        "summary": self._redact_ops_text(json.dumps(redact_agent_payload(r[2] or {}))),
                        "timestamp": float(r[3]) if r[3] is not None else None,
                    }
                )

            cur.execute(
                """
                SELECT session_id, agent_id, event_type, payload, created_at
                FROM voice_session_events
                WHERE event_type IN ('turn_failed', 'auth_failed', 'provider_failed', 'tool_failed')
                ORDER BY created_at DESC
                LIMIT 10;
                """
            )
            for r in cur.fetchall():
                recent_errors.append(
                    {
                        "category": "runtime_event",
                        "correlation_id": r[0],
                        "status": r[2],
                        "agent_id": r[1],
                        "summary": self._redact_ops_text(json.dumps(redact_agent_payload(r[3] or {}))),
                        "timestamp": float(r[4]) if r[4] is not None else None,
                    }
                )

            if include_maintenance:
                cur.execute(
                    """
                    SELECT event_id, operation, status, details, created_at
                    FROM nexus_maintenance_audit_log
                    WHERE status != 'SUCCESS'
                    ORDER BY created_at DESC
                    LIMIT 10;
                    """
                )
                for r in cur.fetchall():
                    recent_errors.append(
                        {
                            "category": "maintenance",
                            "correlation_id": str(r[0]),
                            "status": f"{r[1]}:{r[2]}",
                            "summary": self._redact_ops_text(json.dumps(redact_agent_payload(r[3] or {}))),
                            "timestamp": float(r[4]) if r[4] is not None else None,
                        }
                    )

            recent_errors.sort(key=lambda e: float(e.get("timestamp") or 0.0), reverse=True)
            recent_errors = recent_errors[:25]

            # 6. Tenant onboarding readiness (metadata only, zero secrets)
            cur.execute(
                "SELECT provider, updated_at FROM model_tenant_credentials ORDER BY provider ASC;"
            )
            configured_providers = [
                {"provider": r[0], "updated_at": float(r[1])}
                for r in cur.fetchall()
            ]
            cur.execute(
                "SELECT model_id, credential_mode, enabled FROM control_model_configs ORDER BY model_id ASC;"
            )
            configured_models = [
                {"model_id": r[0], "credential_mode": r[1], "enabled": bool(r[2])}
                for r in cur.fetchall()
            ]

        workers_status = self.get_runtime_orchestration_status(clean_tenant)
        workers_status["available"] = True
        recent_sessions = self.list_text_sessions(tenant_id=clean_tenant, limit=10, offset=0, include_ended=True)

        readiness_warnings: List[str] = []
        if not configured_models:
            readiness_warnings.append("No tenant model configurations found; configure at least one model before creating agents.")
        if not configured_providers:
            readiness_warnings.append("No tenant provider credentials stored; TENANT-mode agents require a provider credential.")
        if agents_summary["total"] == 0:
            readiness_warnings.append("No agents registered for this tenant; create an agent in /agents.")
        elif agents_summary["enabled"] == 0:
            readiness_warnings.append("No enabled agents; enable an agent in /agents before starting conversations.")

        return {
            "tenant_id": clean_tenant,
            "agents": agents_summary,
            "sessions": {**sessions_counts, "recent": recent_sessions.get("sessions", [])},
            "executions": {
                **executions_summary,
                "pending_approvals": pending_approvals,
                "unknown_executions": unknown_executions,
            },
            "workers": workers_status,
            "usage": usage_summary,
            "errors": recent_errors,
            "onboarding": {
                "configured_providers": configured_providers,
                "configured_models": configured_models,
                "has_enabled_agent": agents_summary["enabled"] > 0,
                "warnings": readiness_warnings,
            },
            "backup": {
                "available": False,
                "last_backup_at": None,
                "verification_status": "UNAVAILABLE",
                "last_restore_test_at": None,
                "warnings": [
                    "Backup and restore verification history is not persisted in PostgreSQL; verify external Terraform/cloud backup automation."
                ],
            },
        }



def _execute_reclaim_abandoned_reservations(
    cur: Any,
    *,
    tenant_id: Optional[str],
    grace_period_sec: float,
    batch_size: Optional[int],
    statement_timeout_ms: int,
    maintenance_actor: str,
) -> Dict[str, Any]:
    """Shared transactional reclamation helper for both PostgresModelRepository and MaintenanceRunner."""
    cur.execute(f"SET LOCAL statement_timeout = {int(statement_timeout_ms)};")
    limit_sql = " LIMIT %s" if batch_size is not None else ""
    params: Tuple[Any, ...] = (
        (float(grace_period_sec), int(batch_size))
        if batch_size is not None
        else (float(grace_period_sec),)
    )
    cur.execute(
        f"""
        SELECT session_id, tenant_id, agent_id, worker_id, fencing_generation, lease_expires_at
        FROM agent_session_ownership
        WHERE lifecycle_state = 'RESERVED'
          AND lease_expires_at > 0
          AND lease_expires_at < (EXTRACT(EPOCH FROM clock_timestamp()) - %s)
        ORDER BY lease_expires_at ASC
        FOR UPDATE SKIP LOCKED{limit_sql};
        """,
        params,
    )
    rows = cur.fetchall()
    examined = len(rows)
    reclaimed: List[Dict[str, Any]] = []
    skipped = 0

    for row in rows:
        if isinstance(row, dict):
            sid = row["session_id"]
            r_tenant = row["tenant_id"]
            r_agent = row["agent_id"]
            r_worker = row["worker_id"]
            old_gen = row["fencing_generation"]
            old_exp = row["lease_expires_at"]
        else:
            sid, r_tenant, r_agent, r_worker, old_gen, old_exp = row
        cur.execute(
            """
            UPDATE agent_session_ownership
            SET lifecycle_state = 'RECLAIMED',
                fencing_generation = fencing_generation + 1,
                reclaimed_at = EXTRACT(EPOCH FROM clock_timestamp()),
                reclaimed_by = %s,
                termination_reason = 'ABANDONED_RESERVATION_RECLAIMED',
                updated_at = EXTRACT(EPOCH FROM clock_timestamp())
            WHERE session_id = %s AND lifecycle_state = 'RESERVED' AND fencing_generation = %s
            RETURNING fencing_generation, reclaimed_at;
            """,
            (maintenance_actor, sid, int(old_gen)),
        )
        upd = cur.fetchone()
        if upd:
            new_gen = upd["fencing_generation"] if isinstance(upd, dict) else upd[0]
            rec_at = upd["reclaimed_at"] if isinstance(upd, dict) else upd[1]
            reclaimed.append(
                {
                    "session_id": sid,
                    "tenant_id": r_tenant,
                    "agent_id": r_agent,
                    "worker_id": r_worker,
                    "old_generation": int(old_gen),
                    "new_generation": int(new_gen),
                    "reclaimed_at": float(rec_at),
                    "reclaimed_by": maintenance_actor,
                    "previous_lease_expires_at": float(old_exp),
                }
            )
        else:
            skipped += 1

    cur.execute(
        """
        INSERT INTO nexus_maintenance_audit_log
        (service_name, operation, target_tenant_id, records_affected, status, details, executed_at)
        VALUES (%s, %s, %s, %s, %s, %s, EXTRACT(EPOCH FROM clock_timestamp()));
        """,
        (
            maintenance_actor,
            "reclaim_abandoned_reservations",
            tenant_id,
            len(reclaimed),
            "SUCCESS",
            json.dumps(
                {
                    "grace_period_sec": float(grace_period_sec),
                    "batch_size": batch_size,
                    "examined_count": examined,
                    "reclaimed_count": len(reclaimed),
                    "skipped_count": skipped,
                    "reclaimed_sessions": [r["session_id"] for r in reclaimed],
                }
            ),
        ),
    )
    return {
        "examined_count": examined,
        "reclaimed_count": len(reclaimed),
        "skipped_count": skipped,
        "reclaimed": reclaimed,
    }




class PostgresMaintenanceCleanupRepository(PostgresModelRepository):
    """
    Least-privilege maintenance repository enforcing `nexus_maintenance` identity
    for distributed LiveKit cleanup discovery, claiming, and completion.
    """

    def __init__(self, db_uri: str) -> None:
        if psycopg is None:
            raise ImportError("psycopg is required for PostgresMaintenanceCleanupRepository")
        self.pg_uri = db_uri
        self.maintenance_pg_uri = db_uri
        self.redacted_uri = redact_db_url(db_uri)
        self.app_role = "nexus_maintenance"
        self.authenticator = None
        self.use_pool = False
        self._pool = None
        self.crypto = None
        self.assert_runtime_identity()

    def assert_runtime_identity(self) -> None:
        """Verifies the connection authenticates strictly as nexus_maintenance."""
        with self._get_connection() as conn:
            verify_maintenance_identity(conn)
            with conn.cursor() as cur:
                cur.execute("SELECT current_user, session_user;")
                row = cur.fetchone()
                c_user = row[0] if not isinstance(row, dict) else row["current_user"]
                s_user = row[1] if not isinstance(row, dict) else row["session_user"]
                if c_user != "nexus_maintenance" or s_user != "nexus_maintenance":
                    raise MaintenanceAuthorizationError(
                        f"PostgresMaintenanceCleanupRepository requires 'nexus_maintenance' role, got '{c_user}'."
                    )
            self.app_role = "nexus_maintenance"

    def reconcile_openrouter_budget_reservation_as_maintenance(
        self,
        *,
        tenant_id: str,
        request_id: str,
        operator_id: str,
        authoritative_zero_usage: bool = False,
        confirmed_cost_usd: Optional[float] = None,
        reason: str = "",
        raw_usage_json: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Reconcile an ambiguous UNKNOWN OpenRouter reservation strictly under the
        `nexus_maintenance` role with explicit authoritative evidence and immutable auditing.
        """
        if not tenant_id or not request_id or not operator_id:
            raise ValueError("tenant_id, request_id, and operator_id are required")

        evidence_error: Optional[str] = None
        if authoritative_zero_usage and confirmed_cost_usd is not None:
            evidence_error = "Conflicting reconciliation evidence: cannot supply both authoritative_zero_usage and confirmed_cost_usd"
        elif not authoritative_zero_usage:
            if confirmed_cost_usd is None:
                evidence_error = "Missing reconciliation evidence: require authoritative_zero_usage=True or finite non-negative confirmed_cost_usd"
            else:
                try:
                    c_val = float(confirmed_cost_usd)
                    if c_val < 0 or c_val != c_val or c_val == float("inf"):
                        evidence_error = "Malformed confirmed_cost_usd: must be finite and non-negative"
                except (TypeError, ValueError):
                    evidence_error = "Malformed confirmed_cost_usd: not a valid number"

        if evidence_error is not None:
            now_ts = time.time()
            with self.privileged_service_context("openrouter_maintenance_reconcile_reject") as cur:
                cur.execute(
                    """
                    SELECT reservation_id, status
                    FROM openrouter_budget_reservations
                    WHERE tenant_id = %s AND request_id = %s
                    FOR UPDATE;
                    """,
                    (tenant_id, request_id),
                )
                row = self._row_to_dict(cur, cur.fetchone())
                if row is not None:
                    self._insert_openrouter_audit_event(
                        cur,
                        reservation_id=row["reservation_id"],
                        tenant_id=tenant_id,
                        request_id=request_id,
                        event_type="RECONCILE_REJECTED",
                        from_status=row["status"],
                        to_status=row["status"],
                        amount_usd=None,
                        actor_id=operator_id,
                        details={"reason": reason, "error": evidence_error, "role": "nexus_maintenance"},
                        now_ts=now_ts,
                    )
            raise ValueError(evidence_error)

        now_ts = time.time()
        target_status = "RECONCILED_ZERO" if authoritative_zero_usage else "RECONCILED_CONFIRMED"
        final_cost = 0.0 if authoritative_zero_usage else float(confirmed_cost_usd)

        with self.privileged_service_context("openrouter_maintenance_reconcile") as cur:
            cur.execute(
                """
                SELECT reservation_id, tenant_id, session_id, provider, model_id,
                       credential_mode, request_id, reserved_amount_usd, confirmed_cost_usd,
                       currency, status, pricing_tier, settlement_reason, raw_usage_json,
                       reconciled_by, reconciled_at, expires_at, created_at, updated_at
                FROM openrouter_budget_reservations
                WHERE tenant_id = %s AND request_id = %s
                FOR UPDATE;
                """,
                (tenant_id, request_id),
            )
            row = self._row_to_dict(cur, cur.fetchone())
            if row is None:
                raise ModelPersistenceError(
                    f"OpenRouter budget reservation not found for tenant={tenant_id!r}, request_id={request_id!r}"
                )
            current_status = row["status"]
            if current_status in {"RECONCILED_ZERO", "RECONCILED_CONFIRMED"}:
                row["idempotent_replay"] = True
                return row
            if current_status != "UNKNOWN":
                raise InvalidStateTransitionError(
                    f"Cannot reconcile reservation {request_id!r} in status {current_status!r}; expected 'UNKNOWN'"
                )

            cur.execute(
                """
                UPDATE openrouter_budget_reservations
                SET status = %s,
                    confirmed_cost_usd = %s,
                    settlement_reason = %s,
                    raw_usage_json = COALESCE(%s, raw_usage_json),
                    reconciled_by = %s,
                    reconciled_at = %s,
                    updated_at = %s
                WHERE reservation_id = %s
                RETURNING reservation_id, tenant_id, session_id, provider, model_id,
                          credential_mode, request_id, reserved_amount_usd, confirmed_cost_usd,
                          currency, status, pricing_tier, settlement_reason, raw_usage_json,
                          reconciled_by, reconciled_at, expires_at, created_at, updated_at;
                """,
                (
                    target_status,
                    final_cost,
                    reason or target_status,
                    raw_usage_json,
                    operator_id,
                    now_ts,
                    now_ts,
                    row["reservation_id"],
                ),
            )
            updated = self._row_to_dict(cur, cur.fetchone())
            self._insert_openrouter_audit_event(
                cur,
                reservation_id=row["reservation_id"],
                tenant_id=tenant_id,
                request_id=request_id,
                event_type=target_status,
                from_status="UNKNOWN",
                to_status=target_status,
                amount_usd=final_cost,
                actor_id=operator_id,
                details={"reason": reason, "authoritative_zero_usage": authoritative_zero_usage, "role": "nexus_maintenance"},
                now_ts=now_ts,
            )
            updated["idempotent_replay"] = False
            return updated

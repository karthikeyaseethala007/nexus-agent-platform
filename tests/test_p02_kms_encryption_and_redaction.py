"""
Phase 3B.2 P0.2 Tests — Provider-Neutral KMS, OCI Vault KMS (Mocked Clients),
v2 Canonical AAD, DEC-004 Temporary Audited v1 Dual-Read, Multi-KEK Restart Continuity,
Resumable KEK Rotation, Telephony Credential Encryption, and Telemetry Scrubbing.

Zero live OCI requests; Postgres integration runs strictly in isolated DB `nexus_phase3b2_test`
so existing `nexus_telephony` v1 records remain untouched.
"""

from __future__ import annotations

import base64
import logging
import os
import secrets
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from src.core.kms import (
    KMSConfigurationError,
    KMSUnavailableError,
    LocalDevKMSProvider,
    OCIVaultKMSProvider,
)
from src.core.model_persistence import (
    CredentialContext,
    EnvelopeEncryptionEngine,
    InvalidKeyError,
    LegacyCiphertextRejectedError,
    PostgresModelRepository,
    TamperedCredentialError,
)
from src.core.observability import TelemetrySpan, scrub_sensitive_string
from src.core.schema_migrations import apply_schema_migrations
from src.telephony.persistence import PostgresTelephonyRepository

try:
    import psycopg
except ImportError:
    psycopg = None  # type: ignore

ISO_TEST_DB = "nexus_phase3b2_test"


def _isolated_urls():
    return (
        f"host=127.0.0.1 port=5433 user=nexus_app dbname={ISO_TEST_DB}",
        f"host=127.0.0.1 port=5433 user=nexus_admin dbname={ISO_TEST_DB}",
        f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={ISO_TEST_DB}",
    )


@pytest.fixture(scope="module")
def isolated_pg_repos():
    if psycopg is None:
        pytest.skip("psycopg not installed")
    runtime_url, admin_url, maint_url = _isolated_urls()
    try:
        with psycopg.connect("host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres", autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM pg_database WHERE datname = %s;", (ISO_TEST_DB,))
                if not cur.fetchone():
                    cur.execute(f'CREATE DATABASE "{ISO_TEST_DB}";')
        apply_schema_migrations(admin_url)
        with psycopg.connect(admin_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    TRUNCATE TABLE
                        nexus_kek_rotation_jobs,
                        nexus_kek_versions,
                        model_usage_ledger,
                        model_tool_executions,
                        model_tenant_credentials,
                        model_tenant_keys,
                        telephony_tenant_credentials,
                        telephony_call_sessions,
                        telephony_idempotency_records,
                        telephony_recipient_locks,
                        telephony_webhook_events,
                        control_agents,
                        control_model_configs,
                        nexus_maintenance_audit_log
                    RESTART IDENTITY;
                    """
                )
    except Exception as exc:
        pytest.skip(f"Isolated local PostgreSQL test DB unavailable: {exc}")
    return runtime_url, admin_url, maint_url


@pytest.mark.unit
def test_local_dev_kms_blocked_in_staging_and_prod(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "staging")
    with pytest.raises(KMSConfigurationError, match="staging or production"):
        LocalDevKMSProvider(root_keys_by_version={"dev-kms-v1": b"k" * 32})

    monkeypatch.delenv("ENVIRONMENT")
    monkeypatch.setenv("NEXUS_ENV", "production")
    with pytest.raises(KMSConfigurationError):
        LocalDevKMSProvider(root_keys_by_version={"dev-kms-v1": b"k" * 32})


@pytest.mark.unit
def test_local_dev_kms_lifecycle_and_outage_fail_closed():
    kms = LocalDevKMSProvider(root_keys_by_version={"dev-kms-v1": secrets.token_bytes(32)})
    assert kms.health_check() is True

    gdk = kms.generate_data_key(encryption_context={"tenant_id": "t1"})
    assert len(gdk.plaintext_key) == 32
    assert kms.unwrap_key(gdk.wrapped_key, encryption_context={"tenant_id": "t1"}) == gdk.plaintext_key

    # Encryption context tampering fails
    with pytest.raises(KMSUnavailableError):
        kms.unwrap_key(gdk.wrapped_key, encryption_context={"tenant_id": "t2"})

    v2 = kms.rotate_key()
    assert v2 == "dev-kms-v2"
    wrapped_v2 = kms.wrap_key(b"z" * 32)
    assert kms.unwrap_key(wrapped_v2.wrapped_key) == b"z" * 32
    assert kms.unwrap_key(gdk.wrapped_key, encryption_context={"tenant_id": "t1"}) == gdk.plaintext_key

    # Outage fails closed
    kms.is_online = False
    assert kms.health_check() is False
    with pytest.raises(KMSUnavailableError):
        kms.unwrap_key(wrapped_v2.wrapped_key)


@pytest.mark.unit
def test_oci_vault_kms_adapter_contract_with_mocked_clients():
    secret_aes = AESGCM(b"oci_mock_vault_master_key_32byt!")

    class FakeOCICryptoClient:
        def encrypt(self, details):
            pt = base64.b64decode(details.plaintext)
            aad = repr(sorted((details.associated_data or {}).items())).encode()
            nonce = b"\x11" * 12
            blob = base64.b64encode(nonce + secret_aes.encrypt(nonce, pt, aad)).decode()
            return SimpleNamespace(data=SimpleNamespace(ciphertext=blob, key_version_id="ocid1.keyversion.v1"))

        def decrypt(self, details):
            raw = base64.b64decode(details.ciphertext)
            aad = repr(sorted((details.associated_data or {}).items())).encode()
            pt = secret_aes.decrypt(raw[:12], raw[12:], aad)
            return SimpleNamespace(data=SimpleNamespace(plaintext=base64.b64encode(pt).decode()))

        def generate_data_encryption_key(self, details):
            dek = secrets.token_bytes(32)
            enc = self.encrypt(SimpleNamespace(plaintext=base64.b64encode(dek).decode(), associated_data=details.associated_data))
            return SimpleNamespace(
                data=SimpleNamespace(
                    plaintext=base64.b64encode(dek).decode(),
                    ciphertext=enc.data.ciphertext,
                    key_version_id="ocid1.keyversion.v1",
                )
            )

    class FakeOCIMgmtClient:
        def __init__(self):
            self.ver = "ocid1.keyversion.v1"
            self.online = True

        def get_key(self, key_id):
            if not self.online:
                raise ConnectionError("OCI Vault timeout")
            return SimpleNamespace(data=SimpleNamespace(current_key_version=self.ver))

        def create_key_version(self, key_id):
            self.ver = "ocid1.keyversion.v2"
            return SimpleNamespace(data=SimpleNamespace(id=self.ver))

    mgmt = FakeOCIMgmtClient()
    oci_kms = OCIVaultKMSProvider(
        key_id="ocid1.key.oc1.iad.nexus",
        crypto_client=FakeOCICryptoClient(),
        management_client=mgmt,
    )
    assert oci_kms.health_check() is True
    assert oci_kms.get_key_version() == "ocid1.keyversion.v1"

    gdk = oci_kms.generate_data_key(encryption_context={"tenant": "t1"})
    assert oci_kms.unwrap_key(gdk.wrapped_key, encryption_context={"tenant": "t1"}) == gdk.plaintext_key
    assert oci_kms.rotate_key() == "ocid1.keyversion.v2"

    mgmt.online = False
    assert oci_kms.health_check() is False
    with pytest.raises(KMSUnavailableError):
        oci_kms.get_key_version()


@pytest.mark.unit
def test_v2_aad_cross_context_swap_rejected_and_dec004_audited_v1_dual_read(caplog):
    engine = EnvelopeEncryptionEngine(master_kek=b"kek_32_bytes_secret_material_01!", kek_version="v1")
    dek = engine.generate_tenant_dek()

    ctx_t1_openrouter = CredentialContext(tenant_id="tenant-1", domain="model", provider="openrouter", field="api_key")
    ct_v2 = engine.encrypt_credential("sk-or-v1-secret-abc", dek, context=ctx_t1_openrouter)
    assert ct_v2.startswith("nexcred:v2:")

    # Canonical AAD prevents swapping tenant, domain, provider, or field
    for wrong_ctx in (
        CredentialContext(tenant_id="tenant-2", domain="model", provider="openrouter", field="api_key"),
        CredentialContext(tenant_id="tenant-1", domain="telephony", provider="openrouter", field="api_key"),
        CredentialContext(tenant_id="tenant-1", domain="model", provider="openai", field="api_key"),
        CredentialContext(tenant_id="tenant-1", domain="model", provider="openrouter", field="auth_token"),
    ):
        with pytest.raises(TamperedCredentialError):
            engine.decrypt_credential(ct_v2, dek, context=wrong_ctx)

    # Synthetic legacy nexcred:v1 ciphertext (aad=None) works ONLY in audited temporary dual-read mode
    nonce = b"\x22" * 12
    legacy_ct = AESGCM(dek).encrypt(nonce, b"legacy-v1-secret-value", None)
    legacy_bundle = f"nexcred:v1:{base64.b64encode(nonce).decode()}:{base64.b64encode(legacy_ct).decode()}"

    with caplog.at_level(logging.WARNING, logger="nexus.model_persistence"):
        plain, was_v1 = engine.decrypt_credential_with_status(legacy_bundle, dek, context=ctx_t1_openrouter, allow_legacy_v1_read=True)
    assert plain == "legacy-v1-secret-value"
    assert was_v1 is True
    assert any("Reading legacy nexcred:v1 ciphertext" in r.message for r in caplog.records)

    with pytest.raises(LegacyCiphertextRejectedError):
        engine.decrypt_credential(legacy_bundle, dek, context=ctx_t1_openrouter, allow_legacy_v1_read=False)


@pytest.mark.unit
def test_telemetry_span_scrubs_dsn_password_keys_and_reasoning_details():
    span = TelemetrySpan("openrouter.call")
    span.set_attribute("database_dsn", "postgresql://nexus_app:SuperSecretPass99@db.internal:5432/nexus")
    span.set_attribute("reasoning_details", [{"type": "reasoning.encrypted", "data": "sensitive_cot"}])
    span.set_attribute("raw_provider_error", {"authorization": "Bearer sk-or-v1-abc1234567890", "msg": "err"})
    span.add_event("retry", {"api_key": "sk-or-v1-xyz9876543210", "http_url": "https://user:pw@example.com?token=secret1"})
    span.record_exception(RuntimeError("Auth failed for postgresql://nexus_app:Secret123@pg:5432/db bearer sk-or-v1-aaabbbccc111"))

    dumped = str(span.to_dict())
    for forbidden in ("SuperSecretPass99", "sensitive_cot", "sk-or-v1-", "Secret123", "secret1", "user:pw"):
        assert forbidden not in dumped
    assert "sk-or-v1-" not in scrub_sensitive_string("Bearer sk-or-v1-tokenvalue12345")


@pytest.mark.integration
def test_multi_kek_restart_continuity_and_resumable_rotation_in_isolated_db(isolated_pg_repos):
    runtime_url, admin_url, maint_url = isolated_pg_repos
    kms = LocalDevKMSProvider(root_keys_by_version={"kms-r1": secrets.token_bytes(32)}, active_version="kms-r1")

    kek_v1 = secrets.token_bytes(32)
    kek_v2 = secrets.token_bytes(32)
    w_kek_v1 = kms.wrap_key(kek_v1).wrapped_key

    repo = PostgresModelRepository(
        runtime_url,
        master_kek=kek_v1,
        kek_version="v1",
        kms_provider=kms,
        wrapped_master_kek=w_kek_v1,
        maintenance_pg_uri=maint_url,
    )
    repo.register_kek_version("v1", "local_dev", kms.default_key_id, w_kek_v1, status="ACTIVE", maintenance_uri=maint_url)

    repo.store_tenant_credential("iso-t1", "openrouter", "sk-or-tenant-1-secret")
    repo.store_tenant_credential("iso-t2", "openrouter", "sk-or-tenant-2-secret")

    # Simulate interrupted rotation after 1 tenant, then resume cleanly
    w_kek_v2 = kms.wrap_key(kek_v2).wrapped_key
    repo.register_kek_version("v2", "local_dev", kms.default_key_id, w_kek_v2, status="ACTIVE", maintenance_uri=maint_url)

    with pytest.raises(RuntimeError, match="Simulated mid-rotation interruption"):
        repo.rotate_master_kek_resumable(
            job_id="rot-job-01",
            old_version="v1",
            new_version="v2",
            new_kek=kek_v2,
            maintenance_uri=maint_url,
            batch_size=1,
            fail_after_count=1,
        )

    resumed = repo.rotate_master_kek_resumable(
        job_id="rot-job-01",
        old_version="v1",
        new_version="v2",
        new_kek=kek_v2,
        maintenance_uri=maint_url,
        batch_size=1,
    )
    assert resumed["status"] == "COMPLETED"
    assert resumed["re_wrapped_count"] == 2
    repo.close()

    # Restart simulation: bootstrap all KEK versions strictly from DB via KMS without master_kek arg
    restarted = PostgresModelRepository(
        runtime_url,
        kms_provider=kms,
        bootstrap_keks_from_db=True,
        maintenance_pg_uri=maint_url,
    )
    assert restarted.get_tenant_credential("iso-t1", "openrouter") == "sk-or-tenant-1-secret"
    assert restarted.get_tenant_credential("iso-t2", "openrouter") == "sk-or-tenant-2-secret"

    # Revoking active KEK blocks decryption cleanly
    restarted.revoke_kek_version_in_db("v2", maintenance_uri=maint_url)
    with pytest.raises(InvalidKeyError, match="revoked"):
        restarted.get_tenant_credential("iso-t1", "openrouter")
    restarted.close()


@pytest.mark.integration
def test_telephony_credentials_encrypted_v2_with_rls_and_no_plaintext_api_key(isolated_pg_repos):
    runtime_url, admin_url, maint_url = isolated_pg_repos
    kek = secrets.token_bytes(32)
    t_repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, master_kek=kek, kek_version="v1")

    t_repo.store_telephony_credential(
        tenant_id="tel-tenant-a",
        carrier="exotel",
        account_sid="exo_sid_a",
        auth_token="exotel-auth-secret-alpha",
        api_key="exotel-api-key-alpha",
        caller_id="08045678900",
    )

    loaded = t_repo.get_telephony_credential("tel-tenant-a", "exotel")
    assert loaded is not None
    assert loaded["auth_token"] == "exotel-auth-secret-alpha"
    assert loaded["api_key"] == "exotel-api-key-alpha"
    assert loaded["key_schema_version"] == "v2"

    # Cross-tenant RLS denies tenant B
    assert t_repo.get_telephony_credential("tel-tenant-b", "exotel") is None

    # Verify legacy plaintext `api_key` column is NULL in PostgreSQL and stored fields are nexcred:v2
    with psycopg.connect(admin_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT auth_token_encrypted, api_key, api_key_encrypted, wrapped_dek FROM telephony_tenant_credentials WHERE tenant_id='tel-tenant-a';"
            )
            row = cur.fetchone()
            assert row[0].startswith("nexcred:v2:")
            assert row[1] is None
            assert row[2].startswith("nexcred:v2:")
            assert row[3].startswith("nexenv:v1:")

    meta = t_repo.get_telephony_credential_metadata("tel-tenant-a", "exotel")
    assert meta["has_api_key"] is True
    assert "exotel-auth-secret-alpha" not in str(meta)
    t_repo.close()

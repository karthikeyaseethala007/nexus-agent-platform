"""
Offline Unit Tests for Stage 3I.2 Secure Original Configuration Recovery.

All OCI Vault / KMS calls are strictly mocked in-memory. No live OCI calls,
no database/Redis startup, and no plaintext secret persistence.
"""

from __future__ import annotations

import base64
import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.core.config_recovery import (
    ConfigurationRecoveryError,
    OCIVaultSecretProvider,
    RecoveryStatus,
    SecretReference,
    build_readiness_report,
    discover_oci_auth,
    discover_secret_references,
    main as recovery_main,
    recover_runtime_environment,
    redact_secret_text,
)


class FakeOCIServiceError(Exception):
    def __init__(self, status: int, code: str, message: str = "error") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def _make_bundle(secret_value: str) -> SimpleNamespace:
    encoded = base64.b64encode(secret_value.encode("utf-8")).decode("ascii")
    return SimpleNamespace(
        data=SimpleNamespace(
            secret_bundle_content=SimpleNamespace(content=encoded),
        )
    )


def _make_secret_meta(state: str = "ACTIVE") -> SimpleNamespace:
    return SimpleNamespace(data=SimpleNamespace(lifecycle_state=state))


def _strict_base_env() -> dict[str, str]:
    return {
        "NEXUS_ENV": "production",
        "NEXUS_OIDC_ISSUER": "https://auth.example.com/realms/nexus",
        "NEXUS_OIDC_JWKS_URL": "https://auth.example.com/realms/nexus/protocol/openid-connect/certs",
        "NEXUS_OIDC_AUDIENCE": "nexus-api",
        "NEXUS_OIDC_TENANT_CLAIM": "tenant_id",
        "NEXUS_OIDC_ALLOWED_ALGORITHMS": "RS256",
        "NEXUS_KMS_BACKEND": "oci_vault",
        "NEXUS_OCI_KMS_KEY_ID": "ocid1.key.oc1.ap-hyderabad-1.testkey",
        "NEXUS_OCI_KMS_CRYPTO_ENDPOINT": "https://vault-crypto.kms.ap-hyderabad-1.oraclecloud.com",
        "NEXUS_OCI_KMS_MGMT_ENDPOINT": "https://vault-mgmt.kms.ap-hyderabad-1.oraclecloud.com",
        "NEXUS_OCI_KMS_AUTH_MODE": "instance_principal",
        "NEXUS_MODEL_EXECUTION_MODE": "LIVE_ONLY",
        "LIVEKIT_URL": "wss://rtc.example.com",
        "LIVEKIT_API_KEY": "lk_test_key_value",
        "LIVEKIT_API_SECRET": "lk_super_secret_value_at_least_32_chars_long",
        "LIVEKIT_AGENT_NAME": "nexus-voice-worker",
    }


def test_successful_secret_resolution_and_runtime_injection_no_file_written(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    secret_map = {
        "ocid1.vaultsecret.oc1..db_runtime": "postgresql://nexus_app:s3cr3tAppPass!@pgbouncer:6432/nexus_telephony?sslmode=require",
        "ocid1.vaultsecret.oc1..redis": "rediss://:r3d1sSecret!@redis:6379/0",
        "ocid1.vaultsecret.oc1..stream": "stream-hmac-secret-at-least-32-characters-001",
        "ocid1.vaultsecret.oc1..metrics": "metrics-scrape-token-at-least-32-chars",
    }

    secrets_client = MagicMock()
    secrets_client.get_secret_bundle.side_effect = lambda ocid: _make_bundle(secret_map[ocid])
    vaults_client = MagicMock()
    vaults_client.list_secrets.return_value = SimpleNamespace(data=[])
    vaults_client.get_secret.return_value = _make_secret_meta("ACTIVE")

    provider = OCIVaultSecretProvider(
        auth_mode="instance_principal",
        secrets_client=secrets_client,
        vaults_client=vaults_client,
    )

    target_env = {
        **_strict_base_env(),
        "NEXUS_OCI_VAULT_ID": "ocid1.vault.oc1.ap-hyderabad-1.testvault",
        "NEXUS_OCI_SECRET_NEXUS_DB_RUNTIME_URL": "ocid1.vaultsecret.oc1..db_runtime",
        "NEXUS_OCI_SECRET_NEXUS_REDIS_URL": "ocid1.vaultsecret.oc1..redis",
        "NEXUS_OCI_SECRET_NEXUS_STREAM_TOKEN_SECRET": "ocid1.vaultsecret.oc1..stream",
        "NEXUS_OCI_SECRET_NEXUS_METRICS_AUTH_TOKEN": "ocid1.vaultsecret.oc1..metrics",
    }

    statuses = recover_runtime_environment(
        role="control_plane",
        target_env=target_env,
        secret_provider=provider,
        strict=True,
    )

    assert all(st == RecoveryStatus.READY for st in statuses.values())
    assert target_env["NEXUS_DB_RUNTIME_URL"] == secret_map["ocid1.vaultsecret.oc1..db_runtime"]
    assert target_env["NEXUS_REDIS_URL"] == secret_map["ocid1.vaultsecret.oc1..redis"]
    # Verify no plaintext files were persisted in working directory
    assert list(tmp_path.iterdir()) == []


def test_secret_resolution_by_name_and_vault_id():
    secrets_client = MagicMock()
    secrets_client.get_secret_bundle_by_name.return_value = _make_bundle("super-secret-stream-key-32-chars-minimum")
    vaults_client = MagicMock()

    provider = OCIVaultSecretProvider(
        auth_mode="instance_principal",
        secrets_client=secrets_client,
        vaults_client=vaults_client,
    )
    ref = SecretReference(
        env_var="NEXUS_STREAM_TOKEN_SECRET",
        secret_name="nexus_stream_token_secret",
        vault_id="ocid1.vault.oc1..test",
    )
    status, _ = provider.check_secret(ref)
    assert status == RecoveryStatus.READY
    assert provider.fetch_secret(ref) == "super-secret-stream-key-32-chars-minimum"


def test_missing_secret_references_fail_closed_in_strict_mode():
    target_env = _strict_base_env()
    results = discover_secret_references(["NEXUS_DB_RUNTIME_URL", "NEXUS_REDIS_URL"], env=target_env)
    assert [r.status for r in results] == [RecoveryStatus.MISSING, RecoveryStatus.MISSING]

    with pytest.raises(ConfigurationRecoveryError, match="Missing required secret"):
        recover_runtime_environment(role="control_plane", target_env=target_env, strict=True)


def test_oci_authentication_failure_reported_safely(tmp_path):
    missing_cfg = str(tmp_path / "nonexistent_oci_config")
    with pytest.raises(ConfigurationRecoveryError, match="OCI config file not found"):
        OCIVaultSecretProvider(auth_mode="config_file", config_file=missing_cfg)

    auth = discover_oci_auth(
        env={
            "NEXUS_OCI_KMS_AUTH_MODE": "config_file",
            "NEXUS_OCI_CONFIG_FILE": missing_cfg,
        }
    )
    assert auth.status == RecoveryStatus.INACCESSIBLE
    assert auth.auth_available is False


def test_vault_access_denied_classified_as_inaccessible():
    secrets_client = MagicMock()
    vaults_client = MagicMock()
    vaults_client.list_secrets.side_effect = FakeOCIServiceError(403, "NotAuthorizedOrNotFound", "denied")
    secrets_client.get_secret_bundle.side_effect = FakeOCIServiceError(403, "NotAuthorized", "denied")

    provider = OCIVaultSecretProvider(
        auth_mode="instance_principal",
        secrets_client=secrets_client,
        vaults_client=vaults_client,
    )

    v_status, _ = provider.check_vault_access("ocid1.vault.oc1..testvault")
    assert v_status == RecoveryStatus.INACCESSIBLE

    s_status, _ = provider.check_secret(
        SecretReference(env_var="NEXUS_REDIS_URL", secret_ocid="ocid1.vaultsecret.oc1..redis")
    )
    assert s_status == RecoveryStatus.INACCESSIBLE


@pytest.mark.parametrize("lifecycle_state", ["DISABLED", "PENDING_DELETION", "DELETED"])
def test_disabled_or_deleted_secrets_rejected(lifecycle_state):
    secrets_client = MagicMock()
    vaults_client = MagicMock()
    vaults_client.get_secret.return_value = _make_secret_meta(lifecycle_state)

    provider = OCIVaultSecretProvider(
        auth_mode="instance_principal",
        secrets_client=secrets_client,
        vaults_client=vaults_client,
    )
    ref = SecretReference(env_var="NEXUS_DB_RUNTIME_URL", secret_ocid="ocid1.vaultsecret.oc1..disabled")

    status, detail = provider.check_secret(ref)
    assert status == RecoveryStatus.DISABLED
    assert lifecycle_state in detail

    with pytest.raises(ConfigurationRecoveryError, match="disabled/deleted"):
        provider.fetch_secret(ref)


def test_kms_resolution_failure_and_local_dev_rejection_in_strict_mode():
    kms_provider = MagicMock()
    kms_provider.health_check.return_value = False

    report = build_readiness_report(env=_strict_base_env(), kms_provider=kms_provider)
    assert report["kms_and_central_credential"]["kms_status"] == RecoveryStatus.INACCESSIBLE.value

    bad_env = {**_strict_base_env(), "NEXUS_KMS_BACKEND": "local_dev"}
    bad_report = build_readiness_report(env=bad_env)
    assert bad_report["kms_and_central_credential"]["kms_status"] == RecoveryStatus.INVALID.value


def test_database_role_separation_enforced():
    for role in ("control_plane", "worker", "maintenance"):
        env = {
            **_strict_base_env(),
            "NEXUS_DB_MIGRATION_URL": "postgresql://nexus_admin:adminPass@pg:5432/nexus",
        }
        with pytest.raises(ConfigurationRecoveryError, match="NEXUS_DB_MIGRATION_URL must never be set"):
            recover_runtime_environment(role=role, target_env=env, strict=False)

    # Migration role explicitly permits NEXUS_DB_MIGRATION_URL
    mig_env = {"NEXUS_DB_MIGRATION_URL": "postgresql://nexus_admin:adminPass@pg:5432/nexus"}
    statuses = recover_runtime_environment(role="migration", target_env=mig_env, strict=False)
    assert statuses == {"NEXUS_DB_MIGRATION_URL": RecoveryStatus.READY}


def test_secret_redaction_in_logs_exceptions_and_readiness_output(capsys, monkeypatch):
    raw_dsn = "postgresql://nexus_app:UltraSecretDbPass99@db.internal:5432/nexus"
    raw_redis = "rediss://:UltraSecretRedisPass99@redis.internal:6379/0"
    raw_sk = "sk-or-v1-1234567890abcdef1234567890abcdef"
    raw_jwt = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiIxMjMifQ.signaturepart"
    raw_stream = "stream-secret-token-very-sensitive-32chars"

    redacted = redact_secret_text(f"{raw_dsn} {raw_redis} {raw_sk} {raw_jwt} Bearer {raw_stream}")
    for secret in ("UltraSecretDbPass99", "UltraSecretRedisPass99", raw_sk, raw_jwt, raw_stream):
        assert secret not in redacted

    monkeypatch.setenv("NEXUS_ENV", "production")
    monkeypatch.setenv("NEXUS_DB_RUNTIME_URL", raw_dsn)
    monkeypatch.setenv("NEXUS_REDIS_URL", raw_redis)
    monkeypatch.setenv("NEXUS_STREAM_TOKEN_SECRET", raw_stream)
    monkeypatch.setenv("OPENROUTER_API_KEY", raw_sk)

    rc = recovery_main(["readiness", "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    parsed = json.loads(out)
    assert parsed["database_and_redis"]["runtime_db"]["status"] == "READY"
    for secret in ("UltraSecretDbPass99", "UltraSecretRedisPass99", raw_sk, raw_stream):
        assert secret not in out


def test_no_insecure_fallback_when_production_config_incomplete():
    # HS256 OIDC algorithm must be marked INVALID in readiness and rejected in recovery
    bad_oidc_env = {
        **_strict_base_env(),
        "NEXUS_OIDC_ALLOWED_ALGORITHMS": "HS256",
        "NEXUS_DB_RUNTIME_URL": "postgresql://nexus_app:pass@pg:5432/nexus",
        "NEXUS_REDIS_URL": "rediss://:pass@redis:6379/0",
        "NEXUS_STREAM_TOKEN_SECRET": "stream-secret-at-least-32-characters-long",
        "NEXUS_METRICS_AUTH_TOKEN": "metrics-token-at-least-32-chars-long",
    }
    report = build_readiness_report(env=bad_oidc_env)
    assert report["oidc_jwks"]["status"] == RecoveryStatus.INVALID.value

    with pytest.raises(ConfigurationRecoveryError, match="Symmetric HS\\*"):
        recover_runtime_environment(role="control_plane", target_env=bad_oidc_env, strict=True)

"""
Offline Unit Tests for Stage 3I.4 Operator Handoff Manifest & Validation Workflow.

Tests complete/incomplete manifests, invalid OCID/reference formats, placeholder
detection, missing OIDC values, incorrect KMS references, runtime vs migration
credential separation, redaction, zero secret persistence, and offline OCI status.
"""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

from src.core.config_recovery import (
    DEFAULT_MANIFEST_PATH,
    OCIVaultSecretProvider,
    RecoveryStatus,
    generate_handoff_report,
    load_handoff_manifest,
    main as recovery_main,
    validate_handoff_manifest,
)


def _complete_manifest() -> dict:
    return {
        "manifest_version": "1.0",
        "deployment_identity": {
            "environment": "production",
            "service_name": "Nexus Agent Platform",
            "livekit_agent_name": "nexus-voice-worker",
        },
        "oci": {
            "region": "ap-hyderabad-1",
            "auth_mode": "instance_principal",
            "tenancy_ocid": "ocid1.tenancy.oc1..aaaaaaaa1234567890test",
            "compartment_ocid": "ocid1.compartment.oc1..aaaaaaaa1234567890test",
            "vault_display_name": "nexus-kms-vault",
            "vault_ocid": "ocid1.vault.oc1.ap-hyderabad-1.aaaaaaaa1234567890test",
            "kms_backend": "oci_vault",
            "kms_key_display_name": "nexus-master-root-kek",
            "kms_key_ocid": "ocid1.key.oc1.ap-hyderabad-1.aaaaaaaa1234567890test",
            "kms_crypto_endpoint": "https://vault-crypto.kms.ap-hyderabad-1.oraclecloud.com",
            "kms_mgmt_endpoint": "https://vault-mgmt.kms.ap-hyderabad-1.oraclecloud.com",
            "dynamic_group": "nexus-control-plane-dg",
            "required_iam_permissions": [
                "Allow dynamic-group nexus-control-plane-dg to use key-delegate in compartment id ocid1.compartment.oc1..test",
                "Allow dynamic-group nexus-control-plane-dg to read secret-bundles in compartment id ocid1.compartment.oc1..test",
            ],
        },
        "oidc": {
            "issuer": "https://auth.example.com/realms/nexus",
            "jwks_url": "https://auth.example.com/realms/nexus/protocol/openid-connect/certs",
            "audience": "nexus-api",
            "tenant_claim": "tenant_id",
            "allowed_algorithms": ["RS256"],
        },
        "database_roles": {
            "runtime": {
                "env_var": "NEXUS_DB_RUNTIME_URL",
                "db_role": "nexus_app",
                "vault_secret_ref": "ocid1.vaultsecret.oc1.ap-hyderabad-1.runtime1234567890",
                "storage": "oci_vault_only",
                "allowed_processes": ["control_plane", "worker"],
            },
            "maintenance": {
                "env_var": "NEXUS_DB_MAINTENANCE_URL",
                "db_role": "nexus_maintenance",
                "vault_secret_ref": "ocid1.vaultsecret.oc1.ap-hyderabad-1.maint1234567890",
                "storage": "oci_vault_only",
                "allowed_processes": ["maintenance"],
            },
            "migration": {
                "env_var": "NEXUS_DB_MIGRATION_URL",
                "db_role": "nexus_admin",
                "vault_secret_ref": "ocid1.vaultsecret.oc1.ap-hyderabad-1.migrat1234567890",
                "storage": "oci_vault_only",
                "out_of_band_only": True,
                "allowed_processes": ["migration"],
            },
        },
        "secret_references": {
            "NEXUS_REDIS_URL": {
                "required_in_strict": True,
                "vault_secret_ref": "ocid1.vaultsecret.oc1.ap-hyderabad-1.redis1234567890",
                "storage": "oci_vault_only",
            },
            "NEXUS_STREAM_TOKEN_SECRET": {
                "required_in_strict": True,
                "vault_secret_ref": "ocid1.vaultsecret.oc1.ap-hyderabad-1.stream1234567890",
                "storage": "oci_vault_only",
            },
            "NEXUS_METRICS_AUTH_TOKEN": {
                "required_in_strict": True,
                "vault_secret_ref": "ocid1.vaultsecret.oc1.ap-hyderabad-1.metrics1234567890",
                "storage": "oci_vault_only",
            },
            "central_openrouter_credential": {
                "storage": "postgresql_kms_encrypted",
                "tenant_id": "__nexus_central__",
                "provider": "openrouter",
            },
        },
        "livekit": {
            "enabled": True,
            "url": "wss://rtc.example.com",
            "api_key_secret_ref": "ocid1.vaultsecret.oc1.ap-hyderabad-1.lkkey1234567890",
            "api_secret_secret_ref": "ocid1.vaultsecret.oc1.ap-hyderabad-1.lksec1234567890",
            "storage": "oci_vault_only",
        },
    }


def test_complete_manifest_validates_offline_without_oci_auth():
    res = validate_handoff_manifest(_complete_manifest(), check_oci=False)
    assert res["status"] == RecoveryStatus.READY.value
    assert res["role_separation_ok"] is True
    assert res["missing_fields"] == []
    assert res["placeholder_fields"] == []
    assert res["invalid_fields"] == []
    assert res["oci_access"]["checked"] is False
    assert res["oci_access"]["status"] == RecoveryStatus.UNVERIFIED.value


def test_repo_manifest_template_detects_placeholders_without_oci_auth():
    manifest = load_handoff_manifest(DEFAULT_MANIFEST_PATH)
    report = generate_handoff_report(manifest, check_oci=False)
    assert report["status"] == RecoveryStatus.MISSING.value
    assert report["role_separation_ok"] is True
    assert "oci.vault_ocid" in report["placeholder_fields"]
    assert "oci.kms_key_ocid" in report["placeholder_fields"]
    assert "oidc.issuer" in report["placeholder_fields"]
    assert report["oci_access"]["status"] == RecoveryStatus.UNVERIFIED.value
    assert len(report["next_operator_actions"]) >= 1


def test_invalid_ocid_and_reference_formats_detected():
    m = _complete_manifest()
    m["oci"]["vault_ocid"] = "not-an-ocid"
    m["oci"]["kms_key_ocid"] = "ocid1.vault.oc1..wrongresourcetype123"
    m["database_roles"]["runtime"]["vault_secret_ref"] = "bad ref with spaces!"
    res = validate_handoff_manifest(m)
    assert res["status"] == RecoveryStatus.INVALID.value
    assert "oci.vault_ocid" in res["invalid_fields"]
    assert "oci.kms_key_ocid" in res["invalid_fields"]
    assert "database_roles.runtime.vault_secret_ref" in res["invalid_fields"]


def test_missing_oidc_values_and_insecure_algorithms_rejected():
    m = _complete_manifest()
    m["oidc"]["issuer"] = ""
    m["oidc"]["jwks_url"] = None
    m["oidc"]["allowed_algorithms"] = ["HS256"]
    res = validate_handoff_manifest(m)
    assert res["status"] == RecoveryStatus.INVALID.value
    assert "oidc.issuer" in res["missing_fields"]
    assert "oidc.jwks_url" in res["missing_fields"]
    assert any("oidc.allowed_algorithms" in f for f in res["invalid_fields"])


def test_incorrect_kms_references_rejected():
    m = _complete_manifest()
    m["oci"]["kms_backend"] = "local_dev"
    m["oci"]["kms_crypto_endpoint"] = "http://insecure.example.com"
    res = validate_handoff_manifest(m)
    assert res["status"] == RecoveryStatus.INVALID.value
    assert "oci.kms_backend" in res["invalid_fields"]
    assert "oci.kms_crypto_endpoint" in res["invalid_fields"]


def test_runtime_versus_migration_credential_separation_enforced():
    m = _complete_manifest()
    # Migration allowed in control_plane -> invalid
    m["database_roles"]["migration"]["allowed_processes"] = ["migration", "control_plane"]
    res = validate_handoff_manifest(m)
    assert res["status"] == RecoveryStatus.INVALID.value
    assert res["role_separation_ok"] is False

    m2 = _complete_manifest()
    # Runtime referencing migration var -> invalid
    m2["database_roles"]["runtime"]["env_var"] = "NEXUS_DB_MIGRATION_URL"
    res2 = validate_handoff_manifest(m2)
    assert res2["status"] == RecoveryStatus.INVALID.value
    assert res2["role_separation_ok"] is False


def test_plaintext_secret_in_manifest_rejected_and_redacted_in_handoff(tmp_path, capsys):
    m = _complete_manifest()
    leaked_dsn = "postgresql://nexus_app:LeakedPass99@db.internal:5432/nexus"
    m["database_roles"]["runtime"]["vault_secret_ref"] = leaked_dsn
    manifest_file = tmp_path / "bad-manifest.json"
    manifest_file.write_text(json.dumps(m), encoding="utf-8")

    rc = recovery_main(["validate-manifest", "--manifest", str(manifest_file), "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    parsed = json.loads(out)
    assert parsed["status"] == RecoveryStatus.INVALID.value
    assert any("plaintext secret prohibited" in f for f in parsed["invalid_fields"])
    assert "LeakedPass99" not in out


def test_no_secret_persistence_and_status_when_oci_unavailable(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NEXUS_OCI_CONFIG_FILE", str(tmp_path / "missing_oci_config"))
    m = _complete_manifest()
    m["oci"]["auth_mode"] = "config_file"

    report = generate_handoff_report(m, check_oci=True)
    assert report["oci_access"]["status"] == RecoveryStatus.INACCESSIBLE.value
    assert report["status"] == RecoveryStatus.INACCESSIBLE.value
    # Ensure no files were created in cwd
    assert list(tmp_path.iterdir()) == []


def test_oci_provider_reused_when_available():
    vaults_client = MagicMock()
    vaults_client.list_secrets.return_value = SimpleNamespace(data=[])
    secrets_client = MagicMock()
    provider = OCIVaultSecretProvider(
        auth_mode="instance_principal",
        secrets_client=secrets_client,
        vaults_client=vaults_client,
    )

    report = generate_handoff_report(_complete_manifest(), secret_provider=provider, check_oci=True)
    assert report["oci_access"]["status"] == RecoveryStatus.READY.value
    assert report["status"] == RecoveryStatus.READY.value

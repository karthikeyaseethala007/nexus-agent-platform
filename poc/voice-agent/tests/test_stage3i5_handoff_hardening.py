"""
Offline Unit Tests for Stage 3I.5 Recovery Status Semantics & Operator Handoff Hardening.
"""

from __future__ import annotations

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
from tests.test_stage3i4_operator_handoff import _complete_manifest


def test_valid_manifest_with_unresolved_placeholders_distinguishes_dimensions():
    manifest = load_handoff_manifest(DEFAULT_MANIFEST_PATH)
    report = generate_handoff_report(manifest, check_oci=False)
    dims = report["dimensions"]

    assert dims["manifest_validity"] == "VALID"
    assert dims["reference_completeness"] == "MISSING"
    assert dims["secret_source_access"] == "UNVERIFIED"
    assert dims["secret_retrieval_readiness"] == "BLOCKED"
    assert dims["runtime_readiness"] == "BLOCKED"
    assert "Manifest structure is VALID" in report["status_explanation"]
    assert report["iam_policy_verification"]["syntax_valid"] is True
    assert report["iam_policy_verification"]["applied_status"] == "UNVERIFIED"


def test_complete_manifest_without_oci_auth_is_blocked_for_runtime():
    report = generate_handoff_report(_complete_manifest(), check_oci=False)
    dims = report["dimensions"]

    assert dims["manifest_validity"] == "VALID"
    assert dims["reference_completeness"] == "READY"
    assert dims["secret_source_access"] == "UNVERIFIED"
    assert dims["secret_retrieval_readiness"] == "BLOCKED"
    assert dims["runtime_readiness"] == "BLOCKED"


def test_complete_manifest_with_accessible_oci_and_healthy_kms_is_ready():
    vaults_client = MagicMock()
    vaults_client.list_secrets.return_value = SimpleNamespace(data=[])
    provider = OCIVaultSecretProvider(
        auth_mode="instance_principal",
        secrets_client=MagicMock(),
        vaults_client=vaults_client,
    )
    kms_provider = MagicMock()
    kms_provider.health_check.return_value = True

    report = generate_handoff_report(
        _complete_manifest(),
        secret_provider=provider,
        kms_provider=kms_provider,
        check_oci=True,
    )
    dims = report["dimensions"]
    assert dims["manifest_validity"] == "VALID"
    assert dims["reference_completeness"] == "READY"
    assert dims["secret_source_access"] == "ACCESSIBLE"
    assert dims["secret_retrieval_readiness"] == "READY"
    assert dims["kms_readiness"] == "READY"
    assert dims["database_readiness"] == "READY"
    assert dims["runtime_readiness"] == "READY"


def test_incorrect_status_combinations_blocked_when_kms_fails():
    vaults_client = MagicMock()
    vaults_client.list_secrets.return_value = SimpleNamespace(data=[])
    provider = OCIVaultSecretProvider(
        auth_mode="instance_principal",
        secrets_client=MagicMock(),
        vaults_client=vaults_client,
    )
    kms_provider = MagicMock()
    kms_provider.health_check.return_value = False

    report = generate_handoff_report(
        _complete_manifest(),
        secret_provider=provider,
        kms_provider=kms_provider,
        check_oci=True,
    )
    dims = report["dimensions"]
    assert dims["secret_source_access"] == "ACCESSIBLE"
    assert dims["kms_readiness"] == "INACCESSIBLE"
    assert dims["runtime_readiness"] == "BLOCKED"


def test_missing_required_secret_reference_coverage_detected():
    m = _complete_manifest()
    del m["secret_references"]["NEXUS_METRICS_AUTH_TOKEN"]
    res = validate_handoff_manifest(m)

    cov = res["secret_reference_coverage"]
    assert cov["coverage_complete"] is False
    assert "NEXUS_METRICS_AUTH_TOKEN" in cov["missing_from_manifest"]
    assert "secret_coverage.NEXUS_METRICS_AUTH_TOKEN" in res["missing_fields"]
    assert res["dimensions"]["reference_completeness"] == "MISSING"
    assert res["dimensions"]["runtime_readiness"] == "BLOCKED"


def test_optional_provider_omissions_do_not_block_readiness():
    m = _complete_manifest()
    m["optional_providers"] = {
        "DEEPGRAM_API_KEY": {"required_in_strict": False, "vault_secret_ref": None},
        "GH_TOKEN": {"required_in_strict": False, "vault_secret_ref": None},
    }
    res = validate_handoff_manifest(m)
    assert res["dimensions"]["manifest_validity"] == "VALID"
    assert res["dimensions"]["reference_completeness"] == "READY"
    assert "DEEPGRAM_API_KEY" in res["secret_reference_coverage"]["optional_omitted"]
    assert "GH_TOKEN" in res["secret_reference_coverage"]["optional_omitted"]


def test_livekit_disabled_versus_enabled():
    m_disabled = _complete_manifest()
    m_disabled["livekit"] = {"enabled": False}
    res_disabled = validate_handoff_manifest(m_disabled)
    assert res_disabled["secret_reference_coverage"]["livekit_enabled"] is False
    assert res_disabled["secret_reference_coverage"]["coverage_complete"] is True
    assert res_disabled["dimensions"]["reference_completeness"] == "READY"

    m_enabled_missing = _complete_manifest()
    m_enabled_missing["livekit"] = {"enabled": True, "url": "", "api_key_secret_ref": None, "api_secret_secret_ref": None}
    res_enabled = validate_handoff_manifest(m_enabled_missing)
    assert res_enabled["secret_reference_coverage"]["livekit_enabled"] is True
    assert res_enabled["dimensions"]["reference_completeness"] == "MISSING"
    assert "livekit.url" in res_enabled["missing_fields"]


def test_migration_credentials_excluded_from_runtime_in_manifest():
    m = _complete_manifest()
    m["database_roles"]["migration"]["out_of_band_only"] = False
    res = validate_handoff_manifest(m)
    assert res["role_separation_ok"] is False
    assert res["dimensions"]["manifest_validity"] == "INVALID"
    assert res["dimensions"]["database_readiness"] == "INVALID"
    assert res["dimensions"]["runtime_readiness"] == "BLOCKED"


def test_redacted_owner_specific_handoff_output(capsys):
    rc = recovery_main(["validate-manifest", "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    report = json.loads(out)

    owner_checklist = report["owner_checklist"]
    assert len(owner_checklist["oci_administrator"]) >= 1
    assert len(owner_checklist["identity_provider_administrator"]) >= 1
    assert len(owner_checklist["database_administrator"]) >= 1
    assert len(owner_checklist["application_operator"]) >= 1
    assert "sk-" not in out
    assert "postgresql://" not in out

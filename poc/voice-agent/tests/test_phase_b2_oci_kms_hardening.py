"""
Offline regression tests for Phase B Priority 2B:
- NEXUS_OCI_CONFIG_FILE support & bounded timeout/retry_strategy in OCIVaultKMSProvider / OCIVaultSecretProvider
- OCID format & allowed_key_ids boundary enforcement
- No management-plane coupling in generate_data_key / wrap_key
- AAD / tampered payload fail-closed behavior with zero secret leakage
"""

from __future__ import annotations

import base64
from types import SimpleNamespace

import pytest

from src.core.config_recovery import OCIVaultSecretProvider
from src.core.kms import KMSConfigurationError, KMSUnavailableError, OCIVaultKMSProvider


def test_oci_kms_uses_nexus_oci_config_file_and_passes_timeout_and_retry(tmp_path, monkeypatch):
    cfg_path = tmp_path / "oci_test_config"
    cfg_path.write_text("[DEFAULT]\ntenancy=ocid1.tenancy.oc1..test\n", encoding="utf-8")
    monkeypatch.setenv("NEXUS_OCI_CONFIG_FILE", str(cfg_path))

    captured = {"crypto": [], "mgmt": []}

    class _FakeCryptoClient:
        def __init__(self, cfg, *, service_endpoint, timeout=None, retry_strategy=None):
            captured["crypto"].append({"service_endpoint": service_endpoint, "timeout": timeout, "retry_strategy": retry_strategy})

    class _FakeMgmtClient:
        def __init__(self, cfg, *, service_endpoint, timeout=None, retry_strategy=None):
            captured["mgmt"].append({"service_endpoint": service_endpoint, "timeout": timeout, "retry_strategy": retry_strategy})

    monkeypatch.setattr("src.core.kms.oci.config.from_file", lambda file_location, profile_name="DEFAULT": {"loaded": file_location})
    monkeypatch.setattr("src.core.kms.oci.key_management.KmsCryptoClient", _FakeCryptoClient)
    monkeypatch.setattr("src.core.kms.oci.key_management.KmsManagementClient", _FakeMgmtClient)

    OCIVaultKMSProvider(
        key_id="ocid1.key.oc1.ap-hyderabad-1.testkey",
        crypto_endpoint="https://vault-crypto.kms.ap-hyderabad-1.oraclecloud.com",
        management_endpoint="https://vault-mgmt.kms.ap-hyderabad-1.oraclecloud.com",
        auth_mode="config_file",
        timeout=(3.0, 12.0),
        max_retry_attempts=3,
    )
    assert len(captured["crypto"]) == 1
    assert captured["crypto"][0]["timeout"] == (3.0, 12.0)
    assert captured["crypto"][0]["retry_strategy"] is not None
    assert len(captured["mgmt"]) == 1
    assert captured["mgmt"][0]["timeout"] == (3.0, 12.0)
    assert captured["mgmt"][0]["retry_strategy"] is not None


def test_oci_kms_missing_config_file_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_OCI_CONFIG_FILE", str(tmp_path / "does_not_exist"))
    with pytest.raises(KMSConfigurationError, match="not found"):
        OCIVaultKMSProvider(
            key_id="ocid1.key.oc1.ap-hyderabad-1.testkey",
            crypto_endpoint="https://vault-crypto.kms.ap-hyderabad-1.oraclecloud.com",
            management_endpoint="https://vault-mgmt.kms.ap-hyderabad-1.oraclecloud.com",
            auth_mode="config_file",
        )


def test_oci_secret_provider_passes_timeout_and_retry(tmp_path, monkeypatch):
    cfg_path = tmp_path / "oci_sec_config"
    cfg_path.write_text("[DEFAULT]\n", encoding="utf-8")
    monkeypatch.setenv("NEXUS_OCI_CONFIG_FILE", str(cfg_path))

    captured = {}

    class _FakeSecretsClient:
        def __init__(self, cfg, **kwargs):
            captured["secrets"] = kwargs

    class _FakeVaultsClient:
        def __init__(self, cfg, **kwargs):
            captured["vaults"] = kwargs

    monkeypatch.setattr("src.core.config_recovery.oci.config.from_file", lambda file_location, profile_name="DEFAULT": {})
    monkeypatch.setattr("src.core.config_recovery.oci.secrets.SecretsClient", _FakeSecretsClient)
    monkeypatch.setattr("src.core.config_recovery.oci.vault.VaultsClient", _FakeVaultsClient)

    OCIVaultSecretProvider(auth_mode="config_file", timeout=(4.0, 10.0), max_retry_attempts=2)
    assert captured["secrets"]["timeout"] == (4.0, 10.0)
    assert captured["secrets"]["retry_strategy"] is not None
    assert captured["vaults"]["timeout"] == (4.0, 10.0)
    assert captured["vaults"]["retry_strategy"] is not None


def test_oci_kms_rejects_invalid_key_ids_and_enforces_boundary():
    class _NeverCalled:
        def __getattr__(self, name):
            raise AssertionError(f"Client method {name} should not be called for invalid key_id")

    with pytest.raises(KMSConfigurationError):
        OCIVaultKMSProvider(
            key_id="not-an-ocid",
            crypto_client=_NeverCalled(),
            management_client=_NeverCalled(),
        )

    prov = OCIVaultKMSProvider(
        key_id="ocid1.key.oc1.ap-hyderabad-1.primarykey",
        crypto_client=_NeverCalled(),
        management_client=_NeverCalled(),
        allowed_key_ids=["ocid1.key.oc1.ap-hyderabad-1.primarykey"],
    )
    with pytest.raises(KMSConfigurationError, match="Invalid OCI KMS key_id"):
        prov.wrap_key(b"0" * 32, key_id="bad key id")
    with pytest.raises(KMSConfigurationError, match="allowed_key_ids"):
        prov.unwrap_key(b"cipher", key_id="ocid1.key.oc1.ap-hyderabad-1.otherkey")


def test_oci_kms_crypto_ops_do_not_call_management_client_and_aad_fails_closed():
    mgmt_calls = []

    class _CryptoStub:
        def generate_data_encryption_key(self, details):
            assert details.associated_data == {"tenant": "t1"}
            return SimpleNamespace(
                data=SimpleNamespace(
                    plaintext=base64.b64encode(b"A" * 32).decode("ascii"),
                    ciphertext="wrapped-dek-1",
                    key_version_id=None,  # Absent in crypto response
                )
            )

        def encrypt(self, details):
            return SimpleNamespace(
                data=SimpleNamespace(
                    ciphertext=f"enc:{details.plaintext}:{sorted((details.associated_data or {}).items())}",
                    key_version_id=None,
                )
            )

        def decrypt(self, details):
            if "tampered" in details.ciphertext or details.associated_data != {"tenant": "t1"}:
                raise ValueError("AAD mismatch or tampered ciphertext")
            return SimpleNamespace(data=SimpleNamespace(plaintext=base64.b64encode(b"B" * 32).decode("ascii")))

    class _MgmtStub:
        def get_key(self, key_id):
            mgmt_calls.append(key_id)
            raise AssertionError("Management client must not be called by crypto ops")

    prov = OCIVaultKMSProvider(
        key_id="ocid1.key.oc1.ap-hyderabad-1.primarykey",
        crypto_client=_CryptoStub(),
        management_client=_MgmtStub(),
    )
    dek = prov.generate_data_key(encryption_context={"tenant": "t1"})
    assert dek.plaintext_key == b"A" * 32
    assert dek.key_version == "unknown"
    wrapped = prov.wrap_key(b"B" * 32, encryption_context={"tenant": "t1"})
    assert wrapped.key_version == "unknown"
    assert mgmt_calls == []

    assert prov.unwrap_key(wrapped.wrapped_key, encryption_context={"tenant": "t1"}) == b"B" * 32
    with pytest.raises(KMSUnavailableError):
        prov.unwrap_key(wrapped.wrapped_key, encryption_context={"tenant": "t2"})
    with pytest.raises(KMSUnavailableError):
        prov.unwrap_key(b"tampered", encryption_context={"tenant": "t1"})

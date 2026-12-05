"""
Tests for AES-256-GCM Envelope Encryption, Key Versioning, Rotation, and Tamper Detection.
Phase 3A.3.1 Security Remediation
"""

import os
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from src.core.model_persistence import (
    CredentialContext,
    EnvelopeEncryptionEngine,
    PostgresModelRepository,
    TamperedCredentialError,
    InvalidKeyError,
    KMSProvider,
    KMSUnavailableError,
    psycopg,
)

from src.core.db_config import get_runtime_db_url, get_migration_db_url

def _runtime_pg_uri() -> str:
    return get_runtime_db_url()


VALID_32B_KEY_V1 = b"nexus_master_kek_v1_32bytes_sec!"
VALID_32B_KEY_V2 = b"nexus_master_kek_v2_32bytes_rot!"


@pytest.mark.unit
def test_missing_master_kek_fails_closed(monkeypatch):
    """Requires NEXUS_MASTER_KEK at startup; fails closed if absent or empty."""
    monkeypatch.delenv("NEXUS_MASTER_KEK", raising=False)
    with pytest.raises(ValueError) as exc:
        EnvelopeEncryptionEngine(master_kek=None)
    assert "NEXUS_MASTER_KEK environment variable is required" in str(exc.value)

    monkeypatch.setenv("NEXUS_MASTER_KEK", "   ")
    with pytest.raises(ValueError) as exc2:
        EnvelopeEncryptionEngine(master_kek=None)
    assert "NEXUS_MASTER_KEK environment variable is required" in str(exc2.value)


@pytest.mark.unit
def test_invalid_length_master_kek_fails_closed():
    """Fails closed if the key is not exactly 32 bytes (256 bits)."""
    with pytest.raises(ValueError) as exc:
        EnvelopeEncryptionEngine(master_kek=b"too_short_16bytes!")
    assert "must be exactly 32 bytes" in str(exc.value)

    with pytest.raises(ValueError) as exc2:
        EnvelopeEncryptionEngine(master_kek=b"this_key_is_way_too_long_for_a_256_bit_aes_key_and_must_fail!")
    assert "must be exactly 32 bytes" in str(exc2.value)


@pytest.mark.unit
def test_aes_256_gcm_roundtrip():
    """Verifies standard AES-256-GCM authenticated encryption and decryption."""
    engine = EnvelopeEncryptionEngine(master_kek=VALID_32B_KEY_V1, kek_version="v1")
    dek = engine.generate_tenant_dek()
    assert len(dek) == 32

    # Wrap and unwrap DEK
    wrapped = engine.wrap_dek(dek)
    assert wrapped.startswith("nexenv:v1:")
    unwrapped = engine.unwrap_dek(wrapped)
    assert unwrapped == dek

    # Encrypt and decrypt credential using canonical v2 AAD (DEC-004 v2-only writes)
    ctx = CredentialContext(tenant_id="tenant-unit-1", domain="model", provider="anthropic", field="api_key")
    raw_key = "dummy_test_anthropic_credential_xyz123"
    enc = engine.encrypt_credential(raw_key, dek, context=ctx)
    assert enc.startswith("nexcred:v2:")
    dec = engine.decrypt_credential(enc, dek, context=ctx)
    assert dec == raw_key


@pytest.mark.unit
def test_tampered_ciphertext_detection():
    """Ensures tampering with ciphertext or auth tag raises TamperedCredentialError."""
    import base64

    engine = EnvelopeEncryptionEngine(master_kek=VALID_32B_KEY_V1)
    dek = engine.generate_tenant_dek()
    ctx = CredentialContext(tenant_id="tenant-unit-1", domain="model", provider="openai", field="api_key")
    raw_key = "sk-live-confidential-api-token"
    enc = engine.encrypt_credential(raw_key, dek, context=ctx)

    # Tamper with the credential payload
    parts = enc.split(":")
    ct_bytes = bytearray(base64.b64decode(parts[3]))
    ct_bytes[0] ^= 0xFF  # Flip bits in tag/ciphertext
    tampered_enc = f"{parts[0]}:{parts[1]}:{parts[2]}:{base64.b64encode(ct_bytes).decode()}"

    with pytest.raises(TamperedCredentialError) as exc:
        engine.decrypt_credential(tampered_enc, dek, context=ctx)
    assert "corrupted or tampered" in str(exc.value)

    # Tamper with wrapped DEK
    wrapped = engine.wrap_dek(dek)
    w_parts = wrapped.split(":")
    w_ct = bytearray(base64.b64decode(w_parts[3]))
    w_ct[-1] ^= 0x01
    tampered_wrapped = f"{w_parts[0]}:{w_parts[1]}:{w_parts[2]}:{base64.b64encode(w_ct).decode()}"

    with pytest.raises(TamperedCredentialError) as exc2:
        engine.unwrap_dek(tampered_wrapped)
    assert "corrupted or tampered" in str(exc2.value)


@pytest.mark.unit
def test_wrong_key_fails_decryption():
    """Attempting to unwrap or decrypt with the wrong key fails authentication."""
    engine_1 = EnvelopeEncryptionEngine(master_kek=VALID_32B_KEY_V1, kek_version="v1")
    engine_2 = EnvelopeEncryptionEngine(master_kek=VALID_32B_KEY_V2, kek_version="v1")  # Same version name, different key bytes

    dek = engine_1.generate_tenant_dek()
    wrapped = engine_1.wrap_dek(dek)

    with pytest.raises(TamperedCredentialError):
        engine_2.unwrap_dek(wrapped)


@pytest.mark.unit
def test_nonce_uniqueness():
    """Validates that a fresh CSPRNG nonce is generated for every single encryption."""
    engine = EnvelopeEncryptionEngine(master_kek=VALID_32B_KEY_V1)
    dek = engine.generate_tenant_dek()
    ctx = CredentialContext(tenant_id="tenant-unit-1", domain="model", provider="openrouter", field="api_key")

    seen_nonces = set()
    for _ in range(100):
        enc = engine.encrypt_credential("constant_test_payload", dek, context=ctx)
        nonce = enc.split(":")[2]
        assert nonce not in seen_nonces
        seen_nonces.add(nonce)

    assert len(seen_nonces) == 100


@pytest.mark.integration
def test_key_rotation_procedure():
    """
    Validates zero-downtime key rotation:
    1. Tenant DEKs wrapped under KEK v1.
    2. Master KEK rotated to v2.
    3. All tenant DEKs re-wrapped under v2.
    4. Stored credentials still decrypt cleanly without re-encrypting credentials.
    """
    if psycopg is None:
        pytest.skip("psycopg not available")

    tenant_id = "tenant_rotation_audit_001"
    repo = PostgresModelRepository(_runtime_pg_uri(), master_kek=VALID_32B_KEY_V1, kek_version="v1")
    # Clean up test tenant state under tenant context
    with repo.tenant_context(tenant_id) as cur:
        cur.execute("DELETE FROM model_tenant_credentials WHERE tenant_id = %s;", (tenant_id,))
        cur.execute("DELETE FROM model_tenant_keys WHERE tenant_id = %s;", (tenant_id,))

    secret_val = "sk-live-secret-before-rotation-999"
    repo.store_tenant_credential(tenant_id, "openai", secret_val)

    # Verify decrypt before rotation
    assert repo.get_tenant_credential(tenant_id, "openai") == secret_val

    # Rotate Master KEK to v2 for this tenant
    re_wrapped = repo.rotate_master_kek(old_version="v1", new_version="v2", new_kek=VALID_32B_KEY_V2, tenant_id=tenant_id)
    assert re_wrapped == 1

    # Verify decrypt after rotation using new KEK v2
    assert repo.get_tenant_credential(tenant_id, "openai") == secret_val


@pytest.mark.integration
def test_restart_persistence_with_valid_kek():
    """Verifies that repository restart with valid KEK can decrypt persisted credentials."""
    if psycopg is None:
        pytest.skip("psycopg not available")

    tenant_id = "tenant_restart_audit_002"
    runtime_uri = _runtime_pg_uri()
    repo_1 = PostgresModelRepository(runtime_uri, master_kek=VALID_32B_KEY_V1, kek_version="v1")

    secret_key = "sk-ant-restart-test-key-555"
    repo_1.store_tenant_credential(tenant_id, "anthropic", secret_key)
    del repo_1

    # Simulate process restart by creating a new repository instance
    repo_2 = PostgresModelRepository(runtime_uri, master_kek=VALID_32B_KEY_V1, kek_version="v1")
    decrypted = repo_2.get_tenant_credential(tenant_id, "anthropic")
    assert decrypted == secret_key


# ---------------------------------------------------------------------------
# KMS Envelope Encryption Tests (Cloud KMS Custody Simulation)
# ---------------------------------------------------------------------------

class SimulatedCloudKMS(KMSProvider):
    """Simulates Google Cloud KMS / AWS KMS envelope encryption service."""

    def __init__(self, is_online: bool = True):
        self.is_online = is_online
        self._kms_master_key = b"kms_hsm_root_secret_key_32bytes!"

    def wrap_kek(self, plaintext_kek: bytes, key_resource_id: str) -> bytes:
        if not self.is_online:
            raise RuntimeError("Cloud KMS unavailable (503 Service Unavailable / Network Timeout)")
        # KMS wraps KEK with AES-GCM under KMS root key
        aesgcm = AESGCM(self._kms_master_key)
        nonce = b"\xaa" * 12
        return nonce + aesgcm.encrypt(nonce, plaintext_kek, key_resource_id.encode("utf-8"))

    def unwrap_kek(self, wrapped_kek: bytes, key_resource_id: str) -> bytes:
        if not self.is_online:
            raise RuntimeError("Cloud KMS unavailable (503 Service Unavailable / Network Timeout)")
        nonce = wrapped_kek[:12]
        ct = wrapped_kek[12:]
        aesgcm = AESGCM(self._kms_master_key)
        return aesgcm.decrypt(nonce, ct, key_resource_id.encode("utf-8"))


@pytest.mark.unit
def test_kms_envelope_encryption_hierarchy():
    """
    Demonstrates 3-tier envelope encryption:
    Tier 1: Cloud KMS wraps root KEK (plain KEK never stored in Docker env or disk).
    Tier 2: KEK wraps tenant DEKs with version tag.
    Tier 3: Tenant DEK encrypts tenant credentials.
    """
    kms = SimulatedCloudKMS(is_online=True)
    raw_kek = VALID_32B_KEY_V1
    kms_key_id = "projects/nexus-prod/locations/global/keyRings/ring/cryptoKeys/kek-root"
    wrapped_kek = kms.wrap_kek(raw_kek, kms_key_id)

    # Initialize repository with KMS provider and wrapped KEK (NO plaintext KEK passed)
    engine = EnvelopeEncryptionEngine(
        kms_provider=kms,
        wrapped_master_kek=wrapped_kek,
        kms_key_resource_id=kms_key_id,
        kek_version="v1",
    )

    # Tenant DEK generated and wrapped
    tenant_dek = engine.generate_tenant_dek()
    wrapped_dek = engine.wrap_dek(tenant_dek, version="v1")
    assert wrapped_dek.startswith("nexenv:v1:")

    # Credential encrypted under DEK using v2 canonical AAD
    ctx = CredentialContext(tenant_id="tenant-unit-kms", domain="model", provider="openrouter", field="api_key")
    secret_credential = "dummy_test_kms_protected_token_777"
    enc_cred = engine.encrypt_credential(secret_credential, tenant_dek, context=ctx)
    assert enc_cred.startswith("nexcred:v2:")

    # Unwrapping and decryption
    unwrapped_dek = engine.unwrap_dek(wrapped_dek)
    assert unwrapped_dek == tenant_dek
    decrypted_cred = engine.decrypt_credential(enc_cred, unwrapped_dek, context=ctx)
    assert decrypted_cred == secret_credential


@pytest.mark.unit
def test_kms_outage_fails_closed():
    """
    Demonstrates that KMS outage fails closed immediately with KMSUnavailableError:
    Zero silent key generation, zero fallback keys, zero plaintext exposure.
    """
    offline_kms = SimulatedCloudKMS(is_online=False)
    wrapped_kek = b"\xaa" * 44  # dummy wrapped KEK
    kms_key_id = "projects/nexus-prod/locations/global/keyRings/ring/cryptoKeys/kek-root"

    with pytest.raises(KMSUnavailableError) as exc_info:
        EnvelopeEncryptionEngine(
            kms_provider=offline_kms,
            wrapped_master_kek=wrapped_kek,
            kms_key_resource_id=kms_key_id,
            kek_version="v1",
        )
    assert "Failing closed without fallback" in str(exc_info.value)

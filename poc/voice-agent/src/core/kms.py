"""
Provider-Neutral KMS Abstraction, Local Dev KMS Provider, and OCI Vault KMS Provider.
Phase 3B.2 P0.2 Implementation (DEC-002).

Security Contract:
- Zero hardcoded master keys or implicit fallback keys.
- LocalDevKMSProvider is permitted ONLY in explicit test/development environments;
  construction in staging/production raises KMSConfigurationError.
- OCIVaultKMSProvider integrates with Oracle Cloud Infrastructure Vault (KmsCryptoClient /
  KmsManagementClient) using injectable clients for offline/mocked testing (no live OCI calls).
- All KMS errors fail closed with KMSUnavailableError.
"""

from __future__ import annotations

import abc
import base64
import logging
import os
import re
import secrets
from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence, Tuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

try:
    import oci
except ImportError:
    oci = None  # type: ignore

logger = logging.getLogger("nexus.kms")


class KMSError(Exception):
    """Base error for KMS operations."""


class KMSConfigurationError(KMSError):
    """Raised when KMS configuration violates security policy or is incomplete."""


class KMSUnavailableError(KMSError):
    """Raised when an external KMS is unreachable, misbehaving, or revoked (fail closed)."""


@dataclass(frozen=True)
class GeneratedDataKey:
    plaintext_key: bytes
    wrapped_key: bytes
    key_version: str
    key_id: str


@dataclass(frozen=True)
class WrappedKeyResult:
    wrapped_key: bytes
    key_version: str
    key_id: str


class KMSProvider:
    """Provider-neutral Key Management Service interface."""

    def generate_data_key(
        self,
        key_id: Optional[str] = None,
        encryption_context: Optional[Dict[str, str]] = None,
    ) -> GeneratedDataKey:
        """Generates a fresh 32-byte key and returns both plaintext and KMS-wrapped ciphertext."""
        raise NotImplementedError

    def wrap_key(
        self,
        plaintext_key: bytes,
        key_id: Optional[str] = None,
        encryption_context: Optional[Dict[str, str]] = None,
    ) -> WrappedKeyResult:
        """Wraps plaintext key material under the KMS master key."""
        wrapped = self.wrap_kek(plaintext_key, key_id or "")
        return WrappedKeyResult(wrapped_key=wrapped, key_version="v1", key_id=key_id or "")

    def unwrap_key(
        self,
        wrapped_key: bytes,
        key_id: Optional[str] = None,
        key_version: Optional[str] = None,
        encryption_context: Optional[Dict[str, str]] = None,
    ) -> bytes:
        """Unwraps KMS-wrapped key material. Must fail closed on error or revocation."""
        return self.unwrap_kek(wrapped_key, key_id or "")

    def get_key_version(self, key_id: Optional[str] = None) -> str:
        """Returns the current active KMS key version identifier."""
        raise NotImplementedError

    def rotate_key(self, key_id: Optional[str] = None) -> str:
        """Creates/activates a new KMS master key version and returns its identifier."""
        raise NotImplementedError

    def health_check(self) -> bool:
        """Non-mutating availability check."""
        raise NotImplementedError

    # Legacy compatibility hooks preserved for Phase 3A.3.1 KEK wrap/unwrap adapters
    def wrap_kek(self, plaintext_kek: bytes, key_resource_id: str) -> bytes:
        raise NotImplementedError

    def unwrap_kek(self, wrapped_kek: bytes, key_resource_id: str) -> bytes:
        raise NotImplementedError


def _canonical_aad_bytes(key_id: str, encryption_context: Optional[Dict[str, str]]) -> bytes:
    if not encryption_context:
        return key_id.encode("utf-8")
    parts = [f"key_id={key_id}"] + [f"{k}={v}" for k, v in sorted(encryption_context.items())]
    return "|".join(parts).encode("utf-8")


class LocalDevKMSProvider(KMSProvider):
    """
    Explicit Local Development / Automated Test KMS Provider.
    Strictly forbidden in production or staging environments (fails closed).
    """

    def __init__(
        self,
        root_keys_by_version: Optional[Dict[str, bytes]] = None,
        active_version: str = "dev-kms-v1",
        default_key_id: str = "local-dev-master-key",
        is_online: bool = True,
    ):
        env = os.environ.get("ENVIRONMENT", "").strip().lower()
        nexus_env = os.environ.get("NEXUS_ENV", "").strip().lower()
        if env in ("production", "prod", "staging") or nexus_env in ("production", "prod", "staging"):
            raise KMSConfigurationError(
                "CRITICAL SECURITY BLOCK: LocalDevKMSProvider cannot be instantiated in staging or production."
            )

        self.default_key_id = default_key_id
        self.is_online = is_online
        self.revoked_versions: set[str] = set()

        if root_keys_by_version is not None:
            self._keys: Dict[str, bytes] = dict(root_keys_by_version)
            if active_version not in self._keys:
                raise KMSConfigurationError(f"Active version '{active_version}' missing from root_keys_by_version.")
            self._active_version = active_version
        else:
            env_key = os.environ.get("NEXUS_LOCAL_DEV_KMS_ROOT_KEY", "").strip()
            if not env_key:
                raise KMSConfigurationError(
                    "LocalDevKMSProvider requires explicit root_keys_by_version or NEXUS_LOCAL_DEV_KMS_ROOT_KEY "
                    "(hardcoded fallback keys are prohibited)."
                )
            raw = bytes.fromhex(env_key) if len(env_key) == 64 else base64.b64decode(env_key)
            if len(raw) != 32:
                raise KMSConfigurationError(f"Root KMS key must be 32 bytes, got {len(raw)}.")
            self._keys = {active_version: raw}
            self._active_version = active_version

        for ver, key_bytes in self._keys.items():
            if len(key_bytes) != 32:
                raise KMSConfigurationError(f"KMS key version '{ver}' must be 32 bytes.")

    def _require_online(self) -> None:
        if not self.is_online:
            raise KMSUnavailableError("LocalDevKMSProvider offline (simulated KMS outage; failing closed).")

    def generate_data_key(
        self,
        key_id: Optional[str] = None,
        encryption_context: Optional[Dict[str, str]] = None,
    ) -> GeneratedDataKey:
        self._require_online()
        dek = AESGCM.generate_key(bit_length=256)
        wrapped = self.wrap_key(dek, key_id=key_id, encryption_context=encryption_context)
        return GeneratedDataKey(
            plaintext_key=dek,
            wrapped_key=wrapped.wrapped_key,
            key_version=wrapped.key_version,
            key_id=wrapped.key_id,
        )

    def wrap_key(
        self,
        plaintext_key: bytes,
        key_id: Optional[str] = None,
        encryption_context: Optional[Dict[str, str]] = None,
    ) -> WrappedKeyResult:
        self._require_online()
        if self._active_version in self.revoked_versions:
            raise KMSUnavailableError(f"Active KMS version '{self._active_version}' is revoked.")
        target_id = key_id or self.default_key_id
        ver = self._active_version
        aesgcm = AESGCM(self._keys[ver])
        nonce = os.urandom(12)
        aad = _canonical_aad_bytes(target_id, encryption_context) + f"|ver={ver}".encode("utf-8")
        ct = aesgcm.encrypt(nonce, plaintext_key, aad)
        bundle = f"{ver}|".encode("utf-8") + nonce + ct
        return WrappedKeyResult(wrapped_key=bundle, key_version=ver, key_id=target_id)

    def unwrap_key(
        self,
        wrapped_key: bytes,
        key_id: Optional[str] = None,
        key_version: Optional[str] = None,
        encryption_context: Optional[Dict[str, str]] = None,
    ) -> bytes:
        self._require_online()
        target_id = key_id or self.default_key_id
        try:
            sep = wrapped_key.index(b"|")
            ver = wrapped_key[:sep].decode("utf-8")
            payload = wrapped_key[sep + 1:]
        except Exception as exc:
            raise KMSUnavailableError("Malformed KMS wrapped key payload.") from exc

        if key_version and key_version != ver:
            raise KMSUnavailableError(f"KMS key version mismatch: expected '{key_version}', blob uses '{ver}'.")
        if ver in self.revoked_versions:
            raise KMSUnavailableError(f"KMS key version '{ver}' has been revoked.")
        if ver not in self._keys:
            raise KMSUnavailableError(f"KMS key version '{ver}' unavailable in keystore.")
        if len(payload) < 28:
            raise KMSUnavailableError("Wrapped KMS ciphertext truncated.")

        nonce, ct = payload[:12], payload[12:]
        aad = _canonical_aad_bytes(target_id, encryption_context) + f"|ver={ver}".encode("utf-8")
        try:
            return AESGCM(self._keys[ver]).decrypt(nonce, ct, aad)
        except InvalidTag as exc:
            raise KMSUnavailableError("KMS unwrap authentication failed (InvalidTag).") from exc

    def get_key_version(self, key_id: Optional[str] = None) -> str:
        self._require_online()
        return self._active_version

    def rotate_key(self, key_id: Optional[str] = None) -> str:
        self._require_online()
        idx = len(self._keys) + 1
        new_ver = f"dev-kms-v{idx}"
        while new_ver in self._keys:
            idx += 1
            new_ver = f"dev-kms-v{idx}"
        self._keys[new_ver] = secrets.token_bytes(32)
        self._active_version = new_ver
        return new_ver

    def revoke_version(self, version: str) -> None:
        self.revoked_versions.add(version)

    def health_check(self) -> bool:
        return self.is_online and (self._active_version not in self.revoked_versions)

    def wrap_kek(self, plaintext_kek: bytes, key_resource_id: str) -> bytes:
        return self.wrap_key(plaintext_kek, key_id=key_resource_id).wrapped_key

    def unwrap_kek(self, wrapped_kek: bytes, key_resource_id: str) -> bytes:
        return self.unwrap_key(wrapped_kek, key_id=key_resource_id)


class OCIVaultKMSProvider(KMSProvider):
    """
    OCI Vault KMS Provider implementing DEC-002 behind KMSProvider.
    Accepts injectable `crypto_client` / `management_client` for local offline testing
    (live OCI requests are prohibited unless explicitly running in an authorized OCI environment).
    """

    _OCID_RE = re.compile(r"^ocid1\.[a-z0-9_-]+(?:\.[a-z0-9_.-]*){2,}$", re.IGNORECASE)

    def __init__(
        self,
        key_id: Optional[str] = None,
        crypto_endpoint: Optional[str] = None,
        management_endpoint: Optional[str] = None,
        auth_mode: Optional[str] = None,
        config_file: Optional[str] = None,
        profile: str = "DEFAULT",
        crypto_client: Optional[Any] = None,
        management_client: Optional[Any] = None,
        logging_context: Optional[Dict[str, str]] = None,
        timeout: Tuple[float, float] = (5.0, 15.0),
        max_retry_attempts: int = 3,
        allowed_key_ids: Optional[Sequence[str]] = None,
    ):
        self.key_id = (key_id or os.environ.get("NEXUS_OCI_KMS_KEY_ID") or "").strip()
        self.crypto_endpoint = (crypto_endpoint or os.environ.get("NEXUS_OCI_KMS_CRYPTO_ENDPOINT") or "").strip()
        self.management_endpoint = (management_endpoint or os.environ.get("NEXUS_OCI_KMS_MGMT_ENDPOINT") or "").strip()
        self.logging_context = logging_context or {"service": "nexus-agent-platform"}
        self.timeout = (float(timeout[0]), float(timeout[1]))
        self.max_retry_attempts = max(1, int(max_retry_attempts))
        self._allowed_key_ids = frozenset(k.strip() for k in allowed_key_ids if k and k.strip()) if allowed_key_ids is not None else None

        for legacy_var, legacy_val in os.environ.items():
            if (legacy_var.startswith("OCI_VAULT_") or legacy_var == "OCI_KMS_AUTH_MODE") and legacy_val.strip():
                raise KMSConfigurationError(
                    f"Legacy variable '{legacy_var}' is unsupported; use canonical NEXUS_OCI_KMS_* variables."
                )

        if not self.key_id or not self._OCID_RE.fullmatch(self.key_id):
            raise KMSConfigurationError(
                "Valid NEXUS_OCI_KMS_KEY_ID (OCID starting with 'ocid1.') is required for OCIVaultKMSProvider."
            )
        if self._allowed_key_ids is not None and self.key_id not in self._allowed_key_ids:
            raise KMSConfigurationError("Configured key_id is outside allowed_key_ids boundary.")

        if crypto_client is not None and management_client is not None:
            self._crypto_client = crypto_client
            self._mgmt_client = management_client
            return

        if oci is None:
            raise KMSConfigurationError("oci Python SDK is required for OCIVaultKMSProvider.")
        if not self.crypto_endpoint or not self.management_endpoint:
            raise KMSConfigurationError(
                "NEXUS_OCI_KMS_CRYPTO_ENDPOINT and NEXUS_OCI_KMS_MGMT_ENDPOINT are required when OCI SDK clients are constructed."
            )
        if not self.crypto_endpoint.startswith("https://") or not self.management_endpoint.startswith("https://"):
            raise KMSConfigurationError("NEXUS_OCI_KMS_CRYPTO_ENDPOINT and NEXUS_OCI_KMS_MGMT_ENDPOINT must use HTTPS.")

        mode = (
            auth_mode
            or os.environ.get("NEXUS_OCI_KMS_AUTH_MODE")
            or os.environ.get("NEXUS_OCI_AUTH_MODE")
            or "instance_principal"
        ).strip().lower()
        client_kwargs: Dict[str, Any] = {"timeout": self.timeout}
        retry_mod = getattr(oci, "retry", None)
        if retry_mod is not None and hasattr(retry_mod, "RetryStrategyBuilder"):
            client_kwargs["retry_strategy"] = retry_mod.RetryStrategyBuilder(
                max_attempts_check=True,
                max_attempts=self.max_retry_attempts,
                total_elapsed_time_check=True,
                total_elapsed_time_seconds=20,
                service_error_check=True,
            ).get_retry_strategy()
        try:
            if mode == "config_file":
                raw_cfg_file = (config_file or os.environ.get("NEXUS_OCI_CONFIG_FILE") or "~/.oci/config").strip()
                resolved_cfg_file = os.path.expanduser(raw_cfg_file)
                if not os.path.exists(resolved_cfg_file):
                    raise KMSConfigurationError(f"OCI config file not found at {resolved_cfg_file}.")
                cfg = oci.config.from_file(file_location=resolved_cfg_file, profile_name=profile)
                self._crypto_client = oci.key_management.KmsCryptoClient(
                    cfg, service_endpoint=self.crypto_endpoint, **client_kwargs
                )
                self._mgmt_client = oci.key_management.KmsManagementClient(
                    cfg, service_endpoint=self.management_endpoint, **client_kwargs
                )
            elif mode == "instance_principal":
                signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
                self._crypto_client = oci.key_management.KmsCryptoClient(
                    {}, signer=signer, service_endpoint=self.crypto_endpoint, **client_kwargs
                )
                self._mgmt_client = oci.key_management.KmsManagementClient(
                    {}, signer=signer, service_endpoint=self.management_endpoint, **client_kwargs
                )
            elif mode == "workload_identity":
                signer = oci.auth.signers.OkeWorkloadIdentityAuthenticationDetailsProvider()
                self._crypto_client = oci.key_management.KmsCryptoClient(
                    {}, signer=signer, service_endpoint=self.crypto_endpoint, **client_kwargs
                )
                self._mgmt_client = oci.key_management.KmsManagementClient(
                    {}, signer=signer, service_endpoint=self.management_endpoint, **client_kwargs
                )
            else:
                raise KMSConfigurationError(f"Unsupported OCI auth mode '{mode}'.")
        except KMSConfigurationError:
            raise
        except Exception as exc:
            raise KMSUnavailableError(f"Failed to initialize OCI Vault KMS clients: {type(exc).__name__}") from exc

    def _validate_key_id(self, key_id: Optional[str]) -> str:
        target = (key_id if key_id is not None else self.key_id).strip()
        if not target or not self._OCID_RE.fullmatch(target):
            raise KMSConfigurationError("Invalid OCI KMS key_id: valid 'ocid1.*' OCID is required.")
        if self._allowed_key_ids is not None and target not in self._allowed_key_ids:
            raise KMSConfigurationError("Requested OCI KMS key_id is outside allowed_key_ids boundary.")
        return target

    @staticmethod
    def _build_associated_data(encryption_context: Optional[Dict[str, str]]) -> Optional[Dict[str, str]]:
        if not encryption_context:
            return None
        return {str(k): str(v) for k, v in encryption_context.items()}

    def generate_data_key(
        self,
        key_id: Optional[str] = None,
        encryption_context: Optional[Dict[str, str]] = None,
    ) -> GeneratedDataKey:
        target_key = self._validate_key_id(key_id)
        try:
            if oci is not None:
                details = oci.key_management.models.GenerateKeyDetails(
                    key_id=target_key,
                    key_shape=oci.key_management.models.KeyShape(algorithm="AES", length=32),
                    include_plaintext_key=True,
                    associated_data=self._build_associated_data(encryption_context),
                    logging_context=self.logging_context,
                )
            else:
                details = {"key_id": target_key, "length": 32, "associated_data": encryption_context}
            resp = self._crypto_client.generate_data_encryption_key(details)
            data = resp.data
            plaintext = base64.b64decode(data.plaintext)
            wrapped = data.ciphertext.encode("utf-8") if isinstance(data.ciphertext, str) else bytes(data.ciphertext)
            ver = str(getattr(data, "key_version_id", None) or "unknown")
            return GeneratedDataKey(
                plaintext_key=plaintext,
                wrapped_key=wrapped,
                key_version=ver,
                key_id=target_key,
            )
        except Exception as exc:
            raise KMSUnavailableError(f"OCI Vault generate_data_key failed: {type(exc).__name__}") from exc

    def wrap_key(
        self,
        plaintext_key: bytes,
        key_id: Optional[str] = None,
        encryption_context: Optional[Dict[str, str]] = None,
    ) -> WrappedKeyResult:
        target_key = self._validate_key_id(key_id)
        try:
            b64_pt = base64.b64encode(plaintext_key).decode("ascii")
            details = oci.key_management.models.EncryptDataDetails(
                key_id=target_key,
                plaintext=b64_pt,
                associated_data=self._build_associated_data(encryption_context),
                logging_context=self.logging_context,
            )
            resp = self._crypto_client.encrypt(details)
            data = resp.data
            wrapped = data.ciphertext.encode("utf-8") if isinstance(data.ciphertext, str) else bytes(data.ciphertext)
            ver = str(getattr(data, "key_version_id", None) or "unknown")
            return WrappedKeyResult(wrapped_key=wrapped, key_version=ver, key_id=target_key)
        except Exception as exc:
            raise KMSUnavailableError(f"OCI Vault wrap_key failed: {type(exc).__name__}") from exc

    def unwrap_key(
        self,
        wrapped_key: bytes,
        key_id: Optional[str] = None,
        key_version: Optional[str] = None,
        encryption_context: Optional[Dict[str, str]] = None,
    ) -> bytes:
        target_key = self._validate_key_id(key_id)
        try:
            ct_str = wrapped_key.decode("utf-8") if isinstance(wrapped_key, (bytes, bytearray)) else str(wrapped_key)
            details = oci.key_management.models.DecryptDataDetails(
                key_id=target_key,
                ciphertext=ct_str,
                associated_data=self._build_associated_data(encryption_context),
                logging_context=self.logging_context,
                key_version_id=key_version,
            )
            resp = self._crypto_client.decrypt(details)
            return base64.b64decode(resp.data.plaintext)
        except Exception as exc:
            raise KMSUnavailableError(f"OCI Vault unwrap_key failed: {type(exc).__name__}") from exc

    def get_key_version(self, key_id: Optional[str] = None) -> str:
        target_key = self._validate_key_id(key_id)
        try:
            resp = self._mgmt_client.get_key(target_key)
            ver = getattr(resp.data, "current_key_version", None)
            if not ver:
                raise KMSUnavailableError("OCI Vault get_key returned empty current_key_version.")
            return str(ver)
        except KMSUnavailableError:
            raise
        except Exception as exc:
            raise KMSUnavailableError(f"OCI Vault get_key_version failed: {type(exc).__name__}") from exc

    def rotate_key(self, key_id: Optional[str] = None) -> str:
        target_key = self._validate_key_id(key_id)
        try:
            resp = self._mgmt_client.create_key_version(target_key)
            ver = getattr(resp.data, "id", None)
            if not ver:
                raise KMSUnavailableError("OCI Vault create_key_version returned empty version ID.")
            return str(ver)
        except KMSUnavailableError:
            raise
        except Exception as exc:
            raise KMSUnavailableError(f"OCI Vault rotate_key failed: {type(exc).__name__}") from exc

    def health_check(self) -> bool:
        try:
            return bool(self.get_key_version())
        except Exception:
            return False

    def wrap_kek(self, plaintext_kek: bytes, key_resource_id: str) -> bytes:
        return self.wrap_key(plaintext_kek, key_id=key_resource_id).wrapped_key

    def unwrap_kek(self, wrapped_kek: bytes, key_resource_id: str) -> bytes:
        return self.unwrap_key(wrapped_kek, key_id=key_resource_id)


def build_kms_provider_from_env(strict_mode: Optional[bool] = None) -> KMSProvider:
    """Selects KMS provider strictly from canonical NEXUS_KMS_BACKEND ('oci_vault' | 'oci' | 'local_dev')."""
    env = (os.environ.get("NEXUS_ENV") or os.environ.get("ENVIRONMENT") or "").strip().lower()
    env_strict = env in ("staging", "production", "prod")
    if strict_mode is False and env_strict:
        raise KMSConfigurationError("Cannot downgrade strict_mode=False when NEXUS_ENV requires staging/production.")
    is_strict = env_strict or bool(strict_mode)
    backend = (os.environ.get("NEXUS_KMS_BACKEND") or "").strip().lower()
    if not backend:
        raise KMSConfigurationError("NEXUS_KMS_BACKEND must be explicitly set ('oci_vault' in staging/prod, 'local_dev' in dev/test).")
    if backend in ("oci_vault", "oci"):
        return OCIVaultKMSProvider()
    if backend == "local_dev":
        if is_strict:
            raise KMSConfigurationError("NEXUS_KMS_BACKEND='local_dev' is prohibited in staging/production.")
        return LocalDevKMSProvider()
    raise KMSConfigurationError(f"Unsupported NEXUS_KMS_BACKEND '{backend}'.")

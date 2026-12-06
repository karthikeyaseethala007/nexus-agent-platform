"""
Secure Original Configuration Recovery & Readiness Utility.
Stage 3I.2 Implementation.

Provides operator-controlled secret-source discovery, runtime secret injection
via OCI Vault Secrets / OCI KMS, strict database role separation, and a safe
redacted readiness check CLI.

Security Invariants:
- Never generates replacement secrets or falls back to development auth in staging/prod.
- Never prints, logs, or persists secret values, DSNs, private keys, or tokens.
- Keeps runtime (nexus_app), maintenance (nexus_maintenance), and migration
  (nexus_admin) database credentials strictly separated.
- Preserves OIDC RS256 and OCI Vault KMS decryption requirements.
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, MutableMapping, Optional, Protocol, Sequence, Tuple

try:
    import oci
except ImportError:
    oci = None  # type: ignore

from src.core.config_schema import (
    ALLOWED_OCI_AUTH_MODES,
    ConfigurationError,
    get_nexus_env,
    is_strict_environment,
    load_and_validate_runtime_config,
)
from src.core.db_config import redact_db_url
from src.core.kms import KMSConfigurationError, KMSUnavailableError, OCIVaultKMSProvider

logger = logging.getLogger("nexus.config_recovery")


class RecoveryStatus(str, Enum):
    READY = "READY"
    MISSING = "MISSING"
    INACCESSIBLE = "INACCESSIBLE"
    DISABLED = "DISABLED"
    UNRESOLVED = "UNRESOLVED"
    UNVERIFIED = "UNVERIFIED"
    INVALID = "INVALID"


class ConfigurationRecoveryError(RuntimeError):
    """Raised when configuration recovery fails closed."""


_PLACEHOLDER_PATTERNS = (
    "change_me",
    "<inject_",
    "replace_with_",
    "exampleplaceholder",
    "your_password",
)

# Canonical secret environment variables by domain
RUNTIME_DB_VAR = "NEXUS_DB_RUNTIME_URL"
MAINTENANCE_DB_VAR = "NEXUS_DB_MAINTENANCE_URL"
MIGRATION_DB_VAR = "NEXUS_DB_MIGRATION_URL"

CONTROL_PLANE_SECRET_VARS: Tuple[str, ...] = (
    RUNTIME_DB_VAR,
    "NEXUS_REDIS_URL",
    "NEXUS_STREAM_TOKEN_SECRET",
    "NEXUS_METRICS_AUTH_TOKEN",
)

WORKER_SECRET_VARS: Tuple[str, ...] = (
    RUNTIME_DB_VAR,
    "NEXUS_REDIS_URL",
    "LIVEKIT_API_KEY",
    "LIVEKIT_API_SECRET",
)

MAINTENANCE_SECRET_VARS: Tuple[str, ...] = (
    MAINTENANCE_DB_VAR,
)

MIGRATION_SECRET_VARS: Tuple[str, ...] = (
    MIGRATION_DB_VAR,
)

LIVEKIT_SECRET_VARS: Tuple[str, ...] = (
    "LIVEKIT_URL",
    "LIVEKIT_API_KEY",
    "LIVEKIT_API_SECRET",
)

OPTIONAL_PROVIDER_VARS: Tuple[str, ...] = (
    "DEEPGRAM_API_KEY",
    "CARTESIA_API_KEY",
    "ELEVENLABS_API_KEY",
    "GH_TOKEN",
    "OPENAI_API_KEY",
)

NON_SECRET_CONFIG_VARS: Tuple[str, ...] = (
    "NEXUS_ENV",
    "NEXUS_OIDC_ISSUER",
    "NEXUS_OIDC_JWKS_URL",
    "NEXUS_OIDC_AUDIENCE",
    "NEXUS_KMS_BACKEND",
    "NEXUS_OCI_KMS_KEY_ID",
    "NEXUS_OCI_KMS_CRYPTO_ENDPOINT",
    "NEXUS_OCI_KMS_MGMT_ENDPOINT",
    "NEXUS_OCI_KMS_AUTH_MODE",
)


def redact_secret_text(text: Any, extra_secrets: Iterable[str] = ()) -> str:
    """Redacts DSNs, bearer tokens, API keys, JWTs, and any known secret values."""
    cleaned = redact_db_url(str(text))
    cleaned = re.sub(r"Bearer\s+[A-Za-z0-9._\-]+", "Bearer [REDACTED]", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\bsk-[A-Za-z0-9_\-]{8,}", "[REDACTED_KEY]", cleaned)
    cleaned = re.sub(r"\bgh[pousr]_[A-Za-z0-9_]{8,}", "[REDACTED_GH_TOKEN]", cleaned)
    cleaned = re.sub(r"\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+", "[REDACTED_JWT]", cleaned)
    cleaned = re.sub(r"(rediss?://[^:/\s]*:)([^@\s]+)(@)", r"\1***\3", cleaned, flags=re.IGNORECASE)
    for secret in extra_secrets:
        if secret and len(secret) >= 4:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def _looks_like_placeholder(value: Optional[str]) -> bool:
    if not value:
        return False
    lowered = value.strip().lower()
    return any(pat in lowered for pat in _PLACEHOLDER_PATTERNS)


@dataclass(frozen=True)
class SecretReference:
    """Reference to an original secret in OCI Vault or process environment."""

    env_var: str
    secret_ocid: Optional[str] = None
    secret_name: Optional[str] = None
    vault_id: Optional[str] = None


@dataclass(frozen=True)
class SecretDiscoveryResult:
    env_var: str
    status: RecoveryStatus
    source: str
    detail: str
    reference: Optional[SecretReference] = None


@dataclass(frozen=True)
class OCIAuthDiscovery:
    oci_sdk_installed: bool
    oci_cli_available: bool
    oci_config_file_present: bool
    auth_mode: str
    auth_available: bool
    vault_id_configured: bool
    vault_accessible: Optional[bool]
    status: RecoveryStatus
    detail: str


class SecretProvider(Protocol):
    """Interface for retrieving original secrets without persisting plaintext."""

    def check_vault_access(self, vault_id: str) -> Tuple[RecoveryStatus, str]:
        ...

    def check_secret(self, ref: SecretReference) -> Tuple[RecoveryStatus, str]:
        ...

    def fetch_secret(self, ref: SecretReference) -> str:
        ...


class OCIVaultSecretProvider:
    """
    Retrieves original secrets from OCI Vault Secrets using injectable OCI SDK clients
    or authenticated OCI signers (config_file, instance_principal, workload_identity).
    """

    _DISABLED_LIFECYCLE_STATES = frozenset({"DISABLED", "PENDING_DELETION", "DELETED", "SCHEDULING_DELETION", "CANCELLING_DELETION"})

    def __init__(
        self,
        *,
        auth_mode: Optional[str] = None,
        config_file: Optional[str] = None,
        profile: str = "DEFAULT",
        secrets_client: Optional[Any] = None,
        vaults_client: Optional[Any] = None,
        timeout: Tuple[float, float] = (5.0, 15.0),
        max_retry_attempts: int = 3,
    ) -> None:
        self.auth_mode = (
            auth_mode
            or os.environ.get("NEXUS_OCI_KMS_AUTH_MODE")
            or os.environ.get("NEXUS_OCI_AUTH_MODE")
            or "instance_principal"
        ).strip().lower()
        if self.auth_mode not in ALLOWED_OCI_AUTH_MODES:
            raise ConfigurationRecoveryError(f"Unsupported OCI auth mode '{self.auth_mode}'.")
        self.config_file = config_file or os.environ.get("NEXUS_OCI_CONFIG_FILE") or "~/.oci/config"
        self.profile = profile
        self.timeout = (float(timeout[0]), float(timeout[1]))
        self.max_retry_attempts = max(1, int(max_retry_attempts))
        self._secrets_client = secrets_client
        self._vaults_client = vaults_client

        if self._secrets_client is None or self._vaults_client is None:
            self._init_oci_clients()

    def _init_oci_clients(self) -> None:
        if oci is None:
            raise ConfigurationRecoveryError("oci Python SDK is not installed.")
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
            if self.auth_mode == "config_file":
                expanded = os.path.expanduser(self.config_file)
                if not os.path.exists(expanded):
                    raise ConfigurationRecoveryError(f"OCI config file not found at {expanded}.")
                cfg = oci.config.from_file(file_location=expanded, profile_name=self.profile)
                if self._secrets_client is None:
                    self._secrets_client = oci.secrets.SecretsClient(cfg, **client_kwargs)
                if self._vaults_client is None:
                    self._vaults_client = oci.vault.VaultsClient(cfg, **client_kwargs)
            elif self.auth_mode == "instance_principal":
                signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
                if self._secrets_client is None:
                    self._secrets_client = oci.secrets.SecretsClient({}, signer=signer, **client_kwargs)
                if self._vaults_client is None:
                    self._vaults_client = oci.vault.VaultsClient({}, signer=signer, **client_kwargs)
            elif self.auth_mode == "workload_identity":
                signer = oci.auth.signers.OkeWorkloadIdentityAuthenticationDetailsProvider()
                if self._secrets_client is None:
                    self._secrets_client = oci.secrets.SecretsClient({}, signer=signer, **client_kwargs)
                if self._vaults_client is None:
                    self._vaults_client = oci.vault.VaultsClient({}, signer=signer, **client_kwargs)
        except ConfigurationRecoveryError:
            raise
        except Exception as exc:
            raise ConfigurationRecoveryError(
                f"OCI authentication initialization failed ({self.auth_mode}): {redact_secret_text(exc)}"
            ) from exc

    @staticmethod
    def _classify_oci_error(exc: Exception) -> Tuple[RecoveryStatus, str]:
        status_code = getattr(exc, "status", None)
        code = str(getattr(exc, "code", "") or "")
        msg = redact_secret_text(exc)
        if status_code in (401, 403) or "NotAuthenticated" in code or "NotAuthorized" in code:
            return RecoveryStatus.INACCESSIBLE, f"OCI access denied ({status_code or code or type(exc).__name__})."
        if status_code == 404 or "NotFound" in code:
            return RecoveryStatus.MISSING, f"OCI secret or vault not found ({status_code or code})."
        if "disabled" in msg.lower() or "deleted" in msg.lower():
            return RecoveryStatus.DISABLED, "OCI secret is disabled or scheduled for deletion."
        return RecoveryStatus.INACCESSIBLE, f"OCI request failed ({type(exc).__name__})."

    def check_vault_access(self, vault_id: str) -> Tuple[RecoveryStatus, str]:
        if not vault_id or not vault_id.startswith("ocid1."):
            return RecoveryStatus.INVALID, "Vault OCID must start with 'ocid1.'."
        if self._vaults_client is None:
            return RecoveryStatus.UNVERIFIED, "VaultsClient not available."
        try:
            # Read-only metadata check: list_secrets with limit=1 verifies Vault access without fetching secret content.
            resp = self._vaults_client.list_secrets(vault_id=vault_id, limit=1)
            _ = getattr(resp, "data", None)
            return RecoveryStatus.READY, "OCI Vault accessible."
        except Exception as exc:
            return self._classify_oci_error(exc)

    def check_secret(self, ref: SecretReference) -> Tuple[RecoveryStatus, str]:
        if not ref.secret_ocid and not (ref.secret_name and ref.vault_id):
            return RecoveryStatus.MISSING, "No OCI secret OCID or (secret_name + vault_id) configured."
        try:
            if ref.secret_ocid:
                if not ref.secret_ocid.startswith("ocid1."):
                    return RecoveryStatus.INVALID, "Secret OCID must start with 'ocid1.'."
                if self._vaults_client is not None and hasattr(self._vaults_client, "get_secret"):
                    meta = self._vaults_client.get_secret(ref.secret_ocid)
                    state = str(getattr(getattr(meta, "data", None), "lifecycle_state", "") or "").upper()
                    if state in self._DISABLED_LIFECYCLE_STATES:
                        return RecoveryStatus.DISABLED, f"Secret lifecycle_state is {state}."
                resp = self._secrets_client.get_secret_bundle(ref.secret_ocid)
            else:
                resp = self._secrets_client.get_secret_bundle_by_name(
                    secret_name=ref.secret_name,
                    vault_id=ref.vault_id,
                )
            bundle = getattr(resp, "data", None)
            content_obj = getattr(bundle, "secret_bundle_content", None)
            raw_content = getattr(content_obj, "content", None)
            if not raw_content:
                return RecoveryStatus.UNRESOLVED, "Secret bundle returned empty content."
            return RecoveryStatus.READY, "Secret accessible in OCI Vault."
        except Exception as exc:
            return self._classify_oci_error(exc)

    def fetch_secret(self, ref: SecretReference) -> str:
        if not ref.secret_ocid and not (ref.secret_name and ref.vault_id):
            raise ConfigurationRecoveryError(f"Missing OCI secret reference for {ref.env_var}.")
        try:
            if ref.secret_ocid:
                if self._vaults_client is not None and hasattr(self._vaults_client, "get_secret"):
                    meta = self._vaults_client.get_secret(ref.secret_ocid)
                    state = str(getattr(getattr(meta, "data", None), "lifecycle_state", "") or "").upper()
                    if state in self._DISABLED_LIFECYCLE_STATES:
                        raise ConfigurationRecoveryError(
                            f"Secret for {ref.env_var} is disabled/deleted (lifecycle_state={state})."
                        )
                resp = self._secrets_client.get_secret_bundle(ref.secret_ocid)
            else:
                resp = self._secrets_client.get_secret_bundle_by_name(
                    secret_name=ref.secret_name,
                    vault_id=ref.vault_id,
                )
            bundle = getattr(resp, "data", None)
            content_obj = getattr(bundle, "secret_bundle_content", None)
            b64_content = getattr(content_obj, "content", None)
            if not b64_content:
                raise ConfigurationRecoveryError(f"Empty secret bundle content for {ref.env_var}.")
            decoded = base64.b64decode(b64_content).decode("utf-8").strip()
            if not decoded or _looks_like_placeholder(decoded):
                raise ConfigurationRecoveryError(f"Resolved secret for {ref.env_var} is empty or a placeholder.")
            return decoded
        except ConfigurationRecoveryError:
            raise
        except Exception as exc:
            status, detail = self._classify_oci_error(exc)
            raise ConfigurationRecoveryError(f"Failed to retrieve {ref.env_var} ({status.value}): {detail}") from exc


def parse_secret_references(env: Mapping[str, str]) -> Dict[str, SecretReference]:
    """
    Collects documented OCI Vault secret references from:
    - NEXUS_OCI_SECRET_REFS (JSON map of ENV_VAR -> OCID or secret name)
    - NEXUS_OCI_SECRET_<ENV_VAR> (OCID)
    - NEXUS_OCI_SECRET_NAME_<ENV_VAR> (secret name under NEXUS_OCI_VAULT_ID)
    """
    refs: Dict[str, SecretReference] = {}
    vault_id = (env.get("NEXUS_OCI_VAULT_ID") or "").strip() or None

    raw_json = (env.get("NEXUS_OCI_SECRET_REFS") or "").strip()
    if raw_json:
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise ConfigurationRecoveryError("NEXUS_OCI_SECRET_REFS must be valid JSON.") from exc
        if not isinstance(parsed, dict):
            raise ConfigurationRecoveryError("NEXUS_OCI_SECRET_REFS must be a JSON object.")
        for var_name, target in parsed.items():
            target_str = str(target or "").strip()
            if target_str.startswith("ocid1."):
                refs[str(var_name)] = SecretReference(env_var=str(var_name), secret_ocid=target_str, vault_id=vault_id)
            elif target_str:
                refs[str(var_name)] = SecretReference(env_var=str(var_name), secret_name=target_str, vault_id=vault_id)

    for key, val in env.items():
        cleaned = (val or "").strip()
        if not cleaned:
            continue
        if key.startswith("NEXUS_OCI_SECRET_NAME_"):
            var_name = key[len("NEXUS_OCI_SECRET_NAME_") :]
            refs[var_name] = SecretReference(env_var=var_name, secret_name=cleaned, vault_id=vault_id)
        elif key.startswith("NEXUS_OCI_SECRET_") and key not in ("NEXUS_OCI_SECRET_REFS",):
            var_name = key[len("NEXUS_OCI_SECRET_") :]
            refs[var_name] = SecretReference(env_var=var_name, secret_ocid=cleaned, vault_id=vault_id)

    return refs


def discover_oci_auth(
    env: Optional[Mapping[str, str]] = None,
    *,
    secret_provider: Optional[SecretProvider] = None,
) -> OCIAuthDiscovery:
    source_env = env if env is not None else os.environ
    auth_mode = (
        source_env.get("NEXUS_OCI_KMS_AUTH_MODE")
        or source_env.get("NEXUS_OCI_AUTH_MODE")
        or "instance_principal"
    ).strip().lower()
    config_path = os.path.expanduser(source_env.get("NEXUS_OCI_CONFIG_FILE") or "~/.oci/config")
    oci_cli_available = bool(shutil.which("oci"))
    oci_config_file_present = os.path.exists(config_path)
    oci_sdk_installed = oci is not None
    vault_id = (source_env.get("NEXUS_OCI_VAULT_ID") or "").strip() or None

    if auth_mode not in ALLOWED_OCI_AUTH_MODES:
        return OCIAuthDiscovery(
            oci_sdk_installed=oci_sdk_installed,
            oci_cli_available=oci_cli_available,
            oci_config_file_present=oci_config_file_present,
            auth_mode=auth_mode,
            auth_available=False,
            vault_id_configured=bool(vault_id),
            vault_accessible=None,
            status=RecoveryStatus.INVALID,
            detail=f"Unsupported OCI auth mode '{auth_mode}'.",
        )

    if secret_provider is not None:
        if vault_id:
            v_status, v_detail = secret_provider.check_vault_access(vault_id)
            return OCIAuthDiscovery(
                oci_sdk_installed=oci_sdk_installed,
                oci_cli_available=oci_cli_available,
                oci_config_file_present=oci_config_file_present,
                auth_mode=auth_mode,
                auth_available=v_status == RecoveryStatus.READY,
                vault_id_configured=True,
                vault_accessible=v_status == RecoveryStatus.READY,
                status=v_status,
                detail=v_detail,
            )
        return OCIAuthDiscovery(
            oci_sdk_installed=oci_sdk_installed,
            oci_cli_available=oci_cli_available,
            oci_config_file_present=oci_config_file_present,
            auth_mode=auth_mode,
            auth_available=True,
            vault_id_configured=False,
            vault_accessible=None,
            status=RecoveryStatus.UNVERIFIED,
            detail="Secret provider available, but NEXUS_OCI_VAULT_ID is not set.",
        )

    if not oci_sdk_installed:
        return OCIAuthDiscovery(
            oci_sdk_installed=False,
            oci_cli_available=oci_cli_available,
            oci_config_file_present=oci_config_file_present,
            auth_mode=auth_mode,
            auth_available=False,
            vault_id_configured=bool(vault_id),
            vault_accessible=None,
            status=RecoveryStatus.INACCESSIBLE,
            detail="oci Python SDK is not installed.",
        )

    if auth_mode == "config_file" and not oci_config_file_present:
        return OCIAuthDiscovery(
            oci_sdk_installed=True,
            oci_cli_available=oci_cli_available,
            oci_config_file_present=False,
            auth_mode=auth_mode,
            auth_available=False,
            vault_id_configured=bool(vault_id),
            vault_accessible=None,
            status=RecoveryStatus.INACCESSIBLE,
            detail=f"OCI config file missing at {config_path}.",
        )

    if auth_mode in ("instance_principal", "workload_identity") and not oci_config_file_present and not oci_cli_available:
        # Outside OCI compute/OKE without explicit config_file, IMDS/workload identity is unavailable locally.
        return OCIAuthDiscovery(
            oci_sdk_installed=True,
            oci_cli_available=oci_cli_available,
            oci_config_file_present=oci_config_file_present,
            auth_mode=auth_mode,
            auth_available=False,
            vault_id_configured=bool(vault_id),
            vault_accessible=None,
            status=RecoveryStatus.INACCESSIBLE,
            detail=f"OCI auth mode '{auth_mode}' requires OCI compute/OKE identity or local ~/.oci/config.",
        )

    if vault_id:
        try:
            provider = OCIVaultSecretProvider(auth_mode=auth_mode, config_file=config_path)
            v_status, v_detail = provider.check_vault_access(vault_id)
            return OCIAuthDiscovery(
                oci_sdk_installed=True,
                oci_cli_available=oci_cli_available,
                oci_config_file_present=oci_config_file_present,
                auth_mode=auth_mode,
                auth_available=v_status == RecoveryStatus.READY,
                vault_id_configured=True,
                vault_accessible=v_status == RecoveryStatus.READY,
                status=v_status,
                detail=v_detail,
            )
        except ConfigurationRecoveryError as exc:
            return OCIAuthDiscovery(
                oci_sdk_installed=True,
                oci_cli_available=oci_cli_available,
                oci_config_file_present=oci_config_file_present,
                auth_mode=auth_mode,
                auth_available=False,
                vault_id_configured=True,
                vault_accessible=False,
                status=RecoveryStatus.INACCESSIBLE,
                detail=redact_secret_text(exc),
            )

    return OCIAuthDiscovery(
        oci_sdk_installed=True,
        oci_cli_available=oci_cli_available,
        oci_config_file_present=oci_config_file_present,
        auth_mode=auth_mode,
        auth_available=True,
        vault_id_configured=False,
        vault_accessible=None,
        status=RecoveryStatus.UNVERIFIED,
        detail="OCI auth prerequisites present, but NEXUS_OCI_VAULT_ID is missing.",
    )


def allowed_vars_for_role(role: str) -> Tuple[str, ...]:
    normalized = (role or "control_plane").strip().lower()
    if normalized == "control_plane":
        return CONTROL_PLANE_SECRET_VARS
    if normalized == "worker":
        return WORKER_SECRET_VARS
    if normalized == "maintenance":
        return MAINTENANCE_SECRET_VARS
    if normalized == "migration":
        return MIGRATION_SECRET_VARS
    raise ConfigurationRecoveryError(f"Unsupported role '{role}'.")


def discover_secret_references(
    vars_to_check: Sequence[str],
    env: Optional[Mapping[str, str]] = None,
    *,
    secret_provider: Optional[SecretProvider] = None,
) -> List[SecretDiscoveryResult]:
    source_env = env if env is not None else os.environ
    refs = parse_secret_references(source_env)
    results: List[SecretDiscoveryResult] = []

    for var_name in vars_to_check:
        current_val = (source_env.get(var_name) or "").strip()
        if current_val:
            if _looks_like_placeholder(current_val):
                results.append(
                    SecretDiscoveryResult(
                        env_var=var_name,
                        status=RecoveryStatus.INVALID,
                        source="environment",
                        detail="Environment value is a template placeholder.",
                    )
                )
            else:
                results.append(
                    SecretDiscoveryResult(
                        env_var=var_name,
                        status=RecoveryStatus.READY,
                        source="environment",
                        detail="Present in process environment (value redacted).",
                    )
                )
            continue

        ref = refs.get(var_name)
        if ref is None:
            results.append(
                SecretDiscoveryResult(
                    env_var=var_name,
                    status=RecoveryStatus.MISSING,
                    source="none",
                    detail="Missing from environment and no OCI Vault secret reference configured.",
                )
            )
            continue

        if secret_provider is None:
            results.append(
                SecretDiscoveryResult(
                    env_var=var_name,
                    status=RecoveryStatus.UNRESOLVED,
                    source="oci_vault_ref",
                    detail="OCI Vault reference configured, but secret provider is unavailable.",
                    reference=ref,
                )
            )
            continue

        s_status, s_detail = secret_provider.check_secret(ref)
        results.append(
            SecretDiscoveryResult(
                env_var=var_name,
                status=s_status,
                source="oci_vault",
                detail=s_detail,
                reference=ref,
            )
        )

    return results


def recover_runtime_environment(
    *,
    role: str = "control_plane",
    target_env: Optional[MutableMapping[str, str]] = None,
    secret_provider: Optional[SecretProvider] = None,
    strict: Optional[bool] = None,
    extra_vars: Sequence[str] = (),
) -> Dict[str, RecoveryStatus]:
    """
    Retrieves original secrets from the approved secret provider into `target_env`
    (in-memory only, never persisted to disk) while enforcing strict DB role separation
    and fail-closed staging/production invariants.
    """
    env = target_env if target_env is not None else os.environ
    normalized_role = (role or "control_plane").strip().lower()
    is_strict = is_strict_environment(env.get("NEXUS_ENV") or env.get("ENVIRONMENT")) if strict is None else strict

    # Strict DB role separation: never expose migration credentials to normal runtime/worker/maintenance processes.
    if normalized_role in ("control_plane", "worker", "maintenance") and (env.get(MIGRATION_DB_VAR) or "").strip():
        raise ConfigurationRecoveryError(
            f"Security violation: {MIGRATION_DB_VAR} must never be set in '{normalized_role}' process environment."
        )

    required_vars = list(allowed_vars_for_role(normalized_role))
    for v in extra_vars:
        if v == MIGRATION_DB_VAR and normalized_role != "migration":
            raise ConfigurationRecoveryError(
                f"Security violation: {MIGRATION_DB_VAR} cannot be injected for role '{normalized_role}'."
            )
        if v not in required_vars:
            required_vars.append(v)

    refs = parse_secret_references(env)
    statuses: Dict[str, RecoveryStatus] = {}

    for var_name in required_vars:
        existing = (env.get(var_name) or "").strip()
        if existing:
            if _looks_like_placeholder(existing):
                raise ConfigurationRecoveryError(f"Placeholder value detected for {var_name}.")
            statuses[var_name] = RecoveryStatus.READY
            continue

        ref = refs.get(var_name)
        if ref is None:
            statuses[var_name] = RecoveryStatus.MISSING
            if is_strict:
                raise ConfigurationRecoveryError(
                    f"Missing required secret or OCI Vault reference for {var_name} (no fallback allowed)."
                )
            continue

        if secret_provider is None:
            statuses[var_name] = RecoveryStatus.UNRESOLVED
            raise ConfigurationRecoveryError(
                f"Cannot resolve {var_name} from OCI Vault: secret provider is unavailable."
            )

        value = secret_provider.fetch_secret(ref)
        env[var_name] = value
        statuses[var_name] = RecoveryStatus.READY

    # Validate strict config invariants after injection if strict mode is active
    if is_strict and normalized_role in ("control_plane", "worker"):
        if env is os.environ:
            load_and_validate_runtime_config(role=normalized_role)
        else:
            # Validate on temporary overlay without leaking values
            saved = dict(os.environ)
            try:
                os.environ.clear()
                os.environ.update(env)
                load_and_validate_runtime_config(role=normalized_role)
            except ConfigurationError as exc:
                secret_vals = [
                    env[k]
                    for k in (*required_vars, *OPTIONAL_PROVIDER_VARS, *LIVEKIT_SECRET_VARS)
                    if k in env and k not in ("LIVEKIT_URL", "LIVEKIT_AGENT_NAME")
                ]
                raise ConfigurationRecoveryError(redact_secret_text(exc, secret_vals)) from exc
            finally:
                os.environ.clear()
                os.environ.update(saved)

    return statuses


def build_readiness_report(
    env: Optional[Mapping[str, str]] = None,
    *,
    secret_provider: Optional[SecretProvider] = None,
    kms_provider: Optional[OCIVaultKMSProvider] = None,
    central_openrouter_verified: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    Produces a safe, fully redacted readiness report covering all Stage 3I.2 domains.
    Never includes secret values, DSNs, private keys, or tokens.
    """
    source_env = env if env is not None else os.environ
    nexus_env = (source_env.get("NEXUS_ENV") or source_env.get("ENVIRONMENT") or "development").strip().lower()
    strict = is_strict_environment(nexus_env)

    auth_discovery = discover_oci_auth(source_env, secret_provider=secret_provider)
    refs = parse_secret_references(source_env)

    # 1. Config reference presence
    config_presence: Dict[str, str] = {}
    for var in NON_SECRET_CONFIG_VARS:
        val = (source_env.get(var) or "").strip()
        if not val:
            config_presence[var] = RecoveryStatus.MISSING.value
        elif _looks_like_placeholder(val):
            config_presence[var] = RecoveryStatus.INVALID.value
        else:
            config_presence[var] = RecoveryStatus.READY.value

    # 2. Secret references discovery
    all_secret_vars = (
        RUNTIME_DB_VAR,
        MAINTENANCE_DB_VAR,
        MIGRATION_DB_VAR,
        "NEXUS_REDIS_URL",
        "NEXUS_STREAM_TOKEN_SECRET",
        "NEXUS_METRICS_AUTH_TOKEN",
        "LIVEKIT_URL",
        "LIVEKIT_API_KEY",
        "LIVEKIT_API_SECRET",
    )
    secret_results = discover_secret_references(all_secret_vars, source_env, secret_provider=secret_provider)
    secret_status_map = {r.env_var: {"status": r.status.value, "source": r.source, "detail": r.detail} for r in secret_results}

    # 3. Database & Redis readiness
    runtime_db_status = secret_status_map[RUNTIME_DB_VAR]["status"]
    maint_db_status = secret_status_map[MAINTENANCE_DB_VAR]["status"]
    migration_in_runtime = bool((source_env.get(MIGRATION_DB_VAR) or "").strip())
    role_separation_ok = not migration_in_runtime
    redis_status = secret_status_map["NEXUS_REDIS_URL"]["status"]

    # 4. OIDC / JWKS readiness
    oidc_issuer = (source_env.get("NEXUS_OIDC_ISSUER") or "").strip()
    oidc_jwks = (source_env.get("NEXUS_OIDC_JWKS_URL") or "").strip()
    oidc_algs = [a.strip().upper() for a in (source_env.get("NEXUS_OIDC_ALLOWED_ALGORITHMS") or "RS256").split(",") if a.strip()]
    if any(a == "NONE" or a.startswith("HS") for a in oidc_algs):
        oidc_status = RecoveryStatus.INVALID.value
    elif oidc_issuer and oidc_jwks and not _looks_like_placeholder(oidc_issuer) and not _looks_like_placeholder(oidc_jwks):
        oidc_status = RecoveryStatus.READY.value
    elif oidc_issuer or oidc_jwks:
        oidc_status = RecoveryStatus.INVALID.value if (_looks_like_placeholder(oidc_issuer) or _looks_like_placeholder(oidc_jwks)) else RecoveryStatus.MISSING.value
    else:
        oidc_status = RecoveryStatus.MISSING.value

    # 5. KMS & central OpenRouter readiness
    kms_backend = (source_env.get("NEXUS_KMS_BACKEND") or "").strip().lower()
    if kms_provider is not None:
        try:
            kms_ok = kms_provider.health_check()
            kms_status = RecoveryStatus.READY.value if kms_ok else RecoveryStatus.INACCESSIBLE.value
        except Exception:
            kms_status = RecoveryStatus.INACCESSIBLE.value
    elif not kms_backend:
        kms_status = RecoveryStatus.MISSING.value
    elif strict and kms_backend == "local_dev":
        kms_status = RecoveryStatus.INVALID.value
    elif kms_backend in ("oci_vault", "oci"):
        has_kms_cfg = all(
            (source_env.get(k) or "").strip() and not _looks_like_placeholder(source_env.get(k))
            for k in ("NEXUS_OCI_KMS_KEY_ID", "NEXUS_OCI_KMS_CRYPTO_ENDPOINT", "NEXUS_OCI_KMS_MGMT_ENDPOINT")
        )
        kms_status = RecoveryStatus.UNVERIFIED.value if has_kms_cfg else RecoveryStatus.MISSING.value
    else:
        kms_status = RecoveryStatus.INVALID.value

    if central_openrouter_verified is True:
        central_openrouter_status = RecoveryStatus.READY.value
    elif central_openrouter_verified is False:
        central_openrouter_status = RecoveryStatus.MISSING.value
    else:
        central_openrouter_status = RecoveryStatus.UNVERIFIED.value

    # 6. Optional providers
    optional_results = discover_secret_references(OPTIONAL_PROVIDER_VARS, source_env, secret_provider=secret_provider)
    optional_map = {r.env_var: {"status": r.status.value, "source": r.source} for r in optional_results}

    # 7. LiveKit readiness (when enabled or in strict mode)
    livekit_enabled = strict or any((source_env.get(k) or "").strip() or k in refs for k in LIVEKIT_SECRET_VARS)
    if not livekit_enabled:
        livekit_section: Dict[str, Any] = {"enabled": False, "status": RecoveryStatus.UNVERIFIED.value}
    else:
        lk_statuses = [secret_status_map[k]["status"] for k in LIVEKIT_SECRET_VARS]
        if all(s == RecoveryStatus.READY.value for s in lk_statuses):
            lk_overall = RecoveryStatus.READY.value
        elif any(s == RecoveryStatus.INVALID.value for s in lk_statuses):
            lk_overall = RecoveryStatus.INVALID.value
        elif any(s == RecoveryStatus.INACCESSIBLE.value for s in lk_statuses):
            lk_overall = RecoveryStatus.INACCESSIBLE.value
        elif any(s == RecoveryStatus.DISABLED.value for s in lk_statuses):
            lk_overall = RecoveryStatus.DISABLED.value
        else:
            lk_overall = RecoveryStatus.MISSING.value
        livekit_section = {
            "enabled": True,
            "status": lk_overall,
            "variables": {k: secret_status_map[k] for k in LIVEKIT_SECRET_VARS},
        }

    return {
        "env": nexus_env,
        "strict_mode": strict,
        "config_references": config_presence,
        "secret_source": {
            "status": auth_discovery.status.value,
            "auth_mode": auth_discovery.auth_mode,
            "auth_available": auth_discovery.auth_available,
            "oci_sdk_installed": auth_discovery.oci_sdk_installed,
            "oci_cli_available": auth_discovery.oci_cli_available,
            "oci_config_file_present": auth_discovery.oci_config_file_present,
            "vault_id_configured": auth_discovery.vault_id_configured,
            "vault_accessible": auth_discovery.vault_accessible,
            "detail": auth_discovery.detail,
        },
        "database_and_redis": {
            "runtime_db": secret_status_map[RUNTIME_DB_VAR],
            "maintenance_db": secret_status_map[MAINTENANCE_DB_VAR],
            "migration_db_excluded_from_runtime": role_separation_ok,
            "redis": secret_status_map["NEXUS_REDIS_URL"],
            "status": (
                RecoveryStatus.READY.value
                if (runtime_db_status == RecoveryStatus.READY.value and redis_status == RecoveryStatus.READY.value and role_separation_ok)
                else (RecoveryStatus.INVALID.value if not role_separation_ok else runtime_db_status)
            ),
        },
        "oidc_jwks": {
            "status": oidc_status,
            "allowed_algorithms": oidc_algs,
            "issuer_present": bool(oidc_issuer),
            "jwks_url_present": bool(oidc_jwks),
        },
        "kms_and_central_credential": {
            "kms_backend": kms_backend or None,
            "kms_status": kms_status,
            "central_openrouter_record_status": central_openrouter_status,
        },
        "optional_providers": optional_map,
        "livekit": livekit_section,
        "secrets": secret_status_map,
    }


DEFAULT_MANIFEST_PATH = Path(__file__).resolve().parents[2] / "docker" / "operator-handoff.manifest.json"

_SECRET_LEAK_RE = re.compile(
    r"(postgres(?:ql)?://[^:/\s]+:[^@\s]+@|rediss?://[^:/\s]*:[^@\s]+@|\bsk-[A-Za-z0-9_\-]{8,}|\bgh[pousr]_[A-Za-z0-9_]{8,}|\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+)",
    re.IGNORECASE,
)


def _is_valid_ocid(value: Any, resource_hint: Optional[str] = None) -> bool:
    if not isinstance(value, str):
        return False
    val = value.strip()
    if not val.startswith("ocid1.") or _looks_like_placeholder(val):
        return False
    if resource_hint and f".{resource_hint}." not in val:
        return False
    return len(val) >= 20


def _is_valid_https_url(value: Any) -> bool:
    return isinstance(value, str) and value.strip().startswith("https://") and not _looks_like_placeholder(value)


def _is_valid_secret_ref(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    val = value.strip()
    if not val or _looks_like_placeholder(val) or _SECRET_LEAK_RE.search(val):
        return False
    if val.startswith("ocid1."):
        return _is_valid_ocid(val, "vaultsecret")
    return bool(re.fullmatch(r"[A-Za-z0-9._\-]{2,128}", val))


def load_handoff_manifest(path: Optional[Path | str] = None) -> Dict[str, Any]:
    target = Path(path) if path is not None else DEFAULT_MANIFEST_PATH
    try:
        raw = target.read_text(encoding="utf-8")
        data = json.loads(raw)
    except Exception as exc:
        raise ConfigurationRecoveryError(f"Failed to load operator handoff manifest: {redact_secret_text(exc)}") from exc
    if not isinstance(data, dict):
        raise ConfigurationRecoveryError("Operator handoff manifest root must be a JSON object.")
    return data


def _collect_secret_leak_paths(obj: Any, prefix: str = "") -> List[str]:
    leaks: List[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            path = f"{prefix}.{k}" if prefix else str(k)
            leaks.extend(_collect_secret_leak_paths(v, path))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            leaks.extend(_collect_secret_leak_paths(item, f"{prefix}[{idx}]"))
    elif isinstance(obj, str) and _SECRET_LEAK_RE.search(obj):
        leaks.append(prefix or "<root>")
    return leaks


_IAM_POLICY_RE = re.compile(
    r"^Allow\s+(?:dynamic-group|group|service|any-user)\s+.+\s+to\s+(?:use|read|manage|inspect)\s+.+\s+in\s+(?:compartment\s+id\s+\S+|compartment\s+\S+|tenancy)(?:\s+where\s+.+)?$",
    re.IGNORECASE,
)


def validate_iam_policy_syntax(statements: Sequence[Any]) -> Dict[str, Any]:
    """Validates OCI IAM policy syntax locally without claiming the policy is applied in OCI."""
    invalid_statements: List[str] = []
    for stmt in statements:
        if not isinstance(stmt, str) or not _IAM_POLICY_RE.match(stmt.strip()):
            invalid_statements.append(str(stmt))
    return {
        "syntax_valid": len(invalid_statements) == 0 and len(statements) > 0,
        "statement_count": len(statements),
        "invalid_statements": invalid_statements,
        "applied_status": RecoveryStatus.UNVERIFIED.value,
        "note": "Policy syntax validated locally; whether policies are applied in OCI IAM is UNVERIFIED without OCI authorization.",
    }


def check_secret_reference_coverage(manifest: Mapping[str, Any]) -> Dict[str, Any]:
    """
    Compares manifest secret references against canonical config_schema.py and
    recover_runtime_environment requirements without inventing references.
    """
    db_roles = manifest.get("database_roles") if isinstance(manifest.get("database_roles"), dict) else {}
    secret_refs = manifest.get("secret_references") if isinstance(manifest.get("secret_references"), dict) else {}
    livekit_cfg = manifest.get("livekit") if isinstance(manifest.get("livekit"), dict) else {}
    optional_cfg = manifest.get("optional_providers") if isinstance(manifest.get("optional_providers"), dict) else {}

    livekit_enabled = bool(livekit_cfg.get("enabled", True)) if livekit_cfg else False

    covered: List[str] = []
    missing_from_manifest: List[str] = []

    required_vars: List[str] = list(
        dict.fromkeys((*CONTROL_PLANE_SECRET_VARS, *MAINTENANCE_SECRET_VARS, *MIGRATION_SECRET_VARS))
    )
    if livekit_enabled:
        for v in LIVEKIT_SECRET_VARS:
            if v not in required_vars:
                required_vars.append(v)

    # Map manifest locations to canonical env vars
    db_env_vars = {
        str(entry.get("env_var"))
        for entry in db_roles.values()
        if isinstance(entry, dict) and entry.get("env_var")
    }

    for var in required_vars:
        if var in db_env_vars or var in secret_refs:
            covered.append(var)
        elif var == "LIVEKIT_URL" and livekit_enabled and "url" in livekit_cfg:
            covered.append(var)
        elif var == "LIVEKIT_API_KEY" and livekit_enabled and "api_key_secret_ref" in livekit_cfg:
            covered.append(var)
        elif var == "LIVEKIT_API_SECRET" and livekit_enabled and "api_secret_secret_ref" in livekit_cfg:
            covered.append(var)
        else:
            missing_from_manifest.append(var)

    optional_omitted: List[str] = []
    optional_configured: List[str] = []
    for opt_var in OPTIONAL_PROVIDER_VARS:
        entry = optional_cfg.get(opt_var)
        if isinstance(entry, dict) and entry.get("vault_secret_ref"):
            optional_configured.append(opt_var)
        else:
            optional_omitted.append(opt_var)

    return {
        "required_vars": required_vars,
        "covered_vars": covered,
        "missing_from_manifest": missing_from_manifest,
        "coverage_complete": len(missing_from_manifest) == 0,
        "livekit_enabled": livekit_enabled,
        "optional_configured": optional_configured,
        "optional_omitted": optional_omitted,
    }


def _classify_owner(field_path: str) -> str:
    if field_path.startswith("oidc."):
        return "identity_provider_administrator"
    if field_path.startswith("database_roles.") or "NEXUS_DB_" in field_path:
        return "database_administrator"
    if field_path.startswith("oci.") or field_path.startswith("secret_references.NEXUS_") or field_path.endswith("_secret_ref"):
        return "oci_administrator"
    return "application_operator"


def validate_handoff_manifest(
    manifest: Mapping[str, Any],
    *,
    secret_provider: Optional[SecretProvider] = None,
    kms_provider: Optional[OCIVaultKMSProvider] = None,
    check_oci: bool = False,
) -> Dict[str, Any]:
    """
    Validates operator handoff manifest structure, formats, placeholders,
    OIDC/KMS invariants, IAM policy syntax, secret-reference coverage, and
    strict database role separation offline.
    """
    missing_fields: List[str] = []
    placeholder_fields: List[str] = []
    invalid_fields: List[str] = []
    structural_errors: List[str] = []

    def _check_field(path: str, val: Any, validator: Optional[Any] = None, *, required: bool = True) -> None:
        if val is None or (isinstance(val, str) and not val.strip()):
            if required:
                missing_fields.append(path)
            return
        if isinstance(val, str) and _looks_like_placeholder(val):
            placeholder_fields.append(path)
            return
        if validator is not None and not validator(val):
            invalid_fields.append(path)

    # Reject any embedded plaintext secrets in the manifest
    for leak_path in _collect_secret_leak_paths(manifest):
        msg = f"{leak_path} (plaintext secret prohibited in manifest)"
        invalid_fields.append(msg)
        structural_errors.append(msg)

    _check_field("manifest_version", manifest.get("manifest_version"), lambda v: str(v) == "1.0")
    if "manifest_version" in invalid_fields or "manifest_version" in missing_fields:
        structural_errors.append("manifest_version")

    deploy = manifest.get("deployment_identity")
    if not isinstance(deploy, dict):
        missing_fields.append("deployment_identity")
        structural_errors.append("deployment_identity")
        env_name = "development"
    else:
        env_raw = deploy.get("environment")
        env_name = str(env_raw or "").strip().lower()
        _check_field(
            "deployment_identity.environment",
            env_raw,
            lambda v: str(v).strip().lower() in ("staging", "production", "prod", "development", "dev"),
        )
        _check_field("deployment_identity.service_name", deploy.get("service_name"))
        _check_field("deployment_identity.livekit_agent_name", deploy.get("livekit_agent_name"))

    strict = is_strict_environment(env_name)

    oci_cfg = manifest.get("oci")
    expected_auth_mode = "instance_principal"
    required_iam: List[str] = []
    vault_ocid: Optional[str] = None
    iam_verification: Dict[str, Any] = {
        "syntax_valid": False,
        "statement_count": 0,
        "invalid_statements": [],
        "applied_status": RecoveryStatus.UNVERIFIED.value,
        "note": "No IAM statements present.",
    }
    if not isinstance(oci_cfg, dict):
        missing_fields.append("oci")
        structural_errors.append("oci")
    else:
        expected_auth_mode = str(oci_cfg.get("auth_mode") or "instance_principal").strip().lower()
        required_iam = [str(p) for p in (oci_cfg.get("required_iam_permissions") or []) if isinstance(p, str)]
        _check_field("oci.region", oci_cfg.get("region"))
        _check_field("oci.auth_mode", oci_cfg.get("auth_mode"), lambda v: str(v).strip().lower() in ALLOWED_OCI_AUTH_MODES)
        _check_field("oci.tenancy_ocid", oci_cfg.get("tenancy_ocid"), lambda v: _is_valid_ocid(v, "tenancy"))
        _check_field("oci.compartment_ocid", oci_cfg.get("compartment_ocid"), lambda v: _is_valid_ocid(v, "compartment"))
        _check_field("oci.vault_ocid", oci_cfg.get("vault_ocid"), lambda v: _is_valid_ocid(v, "vault"))
        if _is_valid_ocid(oci_cfg.get("vault_ocid"), "vault"):
            vault_ocid = str(oci_cfg.get("vault_ocid")).strip()
        _check_field(
            "oci.kms_backend",
            oci_cfg.get("kms_backend"),
            lambda v: str(v).strip().lower() in ("oci_vault", "oci") if strict else str(v).strip().lower() in ("oci_vault", "oci", "local_dev"),
        )
        _check_field("oci.kms_key_ocid", oci_cfg.get("kms_key_ocid"), lambda v: _is_valid_ocid(v, "key"))
        _check_field("oci.kms_crypto_endpoint", oci_cfg.get("kms_crypto_endpoint"), _is_valid_https_url)
        _check_field("oci.kms_mgmt_endpoint", oci_cfg.get("kms_mgmt_endpoint"), _is_valid_https_url)
        if not required_iam:
            missing_fields.append("oci.required_iam_permissions")
        else:
            iam_verification = validate_iam_policy_syntax(required_iam)
            if not iam_verification["syntax_valid"]:
                invalid_fields.append("oci.required_iam_permissions (invalid IAM policy syntax)")
                structural_errors.append("oci.required_iam_permissions")

    oidc_cfg = manifest.get("oidc")
    if not isinstance(oidc_cfg, dict):
        missing_fields.append("oidc")
        structural_errors.append("oidc")
    else:
        _check_field("oidc.issuer", oidc_cfg.get("issuer"), _is_valid_https_url)
        _check_field("oidc.jwks_url", oidc_cfg.get("jwks_url"), _is_valid_https_url)
        _check_field("oidc.audience", oidc_cfg.get("audience"))
        _check_field("oidc.tenant_claim", oidc_cfg.get("tenant_claim"), lambda v: str(v) == "tenant_id")
        algs = oidc_cfg.get("allowed_algorithms")
        if not isinstance(algs, list) or not algs:
            missing_fields.append("oidc.allowed_algorithms")
        else:
            upper_algs = [str(a).strip().upper() for a in algs]
            if any(a == "NONE" or a.startswith("HS") for a in upper_algs) or "RS256" not in upper_algs:
                invalid_fields.append("oidc.allowed_algorithms (must be RS256-only; HS*/none prohibited)")
                structural_errors.append("oidc.allowed_algorithms")

    db_roles = manifest.get("database_roles")
    role_separation_ok = True
    expected_db_roles = {
        "runtime": ("NEXUS_DB_RUNTIME_URL", "nexus_app"),
        "maintenance": ("NEXUS_DB_MAINTENANCE_URL", "nexus_maintenance"),
        "migration": ("NEXUS_DB_MIGRATION_URL", "nexus_admin"),
    }
    if not isinstance(db_roles, dict):
        missing_fields.append("database_roles")
        structural_errors.append("database_roles")
        role_separation_ok = False
    else:
        for key, (exp_var, exp_db_role) in expected_db_roles.items():
            entry = db_roles.get(key)
            if not isinstance(entry, dict):
                missing_fields.append(f"database_roles.{key}")
                structural_errors.append(f"database_roles.{key}")
                role_separation_ok = False
                continue
            _check_field(f"database_roles.{key}.env_var", entry.get("env_var"), lambda v, ev=exp_var: v == ev)
            _check_field(f"database_roles.{key}.db_role", entry.get("db_role"), lambda v, er=exp_db_role: v == er)
            _check_field(f"database_roles.{key}.vault_secret_ref", entry.get("vault_secret_ref"), _is_valid_secret_ref)
            allowed_procs = entry.get("allowed_processes") or []
            if key == "migration":
                if entry.get("out_of_band_only") is not True or any(p in ("control_plane", "worker", "maintenance") for p in allowed_procs):
                    invalid_fields.append("database_roles.migration (must be out_of_band_only and excluded from runtime/worker/maintenance)")
                    structural_errors.append("database_roles.migration")
                    role_separation_ok = False
            elif "migration" in allowed_procs or entry.get("env_var") == MIGRATION_DB_VAR:
                invalid_fields.append(f"database_roles.{key} (cannot reference migration role/credentials)")
                structural_errors.append(f"database_roles.{key}")
                role_separation_ok = False

    secret_refs = manifest.get("secret_references")
    if not isinstance(secret_refs, dict):
        missing_fields.append("secret_references")
        structural_errors.append("secret_references")
    else:
        for req_var in ("NEXUS_REDIS_URL", "NEXUS_STREAM_TOKEN_SECRET", "NEXUS_METRICS_AUTH_TOKEN"):
            entry = secret_refs.get(req_var)
            if not isinstance(entry, dict):
                missing_fields.append(f"secret_references.{req_var}")
            else:
                _check_field(f"secret_references.{req_var}.vault_secret_ref", entry.get("vault_secret_ref"), _is_valid_secret_ref)
        central = secret_refs.get("central_openrouter_credential")
        if not isinstance(central, dict):
            missing_fields.append("secret_references.central_openrouter_credential")
        else:
            _check_field(
                "secret_references.central_openrouter_credential.storage",
                central.get("storage"),
                lambda v: v == "postgresql_kms_encrypted",
            )
            _check_field(
                "secret_references.central_openrouter_credential.tenant_id",
                central.get("tenant_id"),
                lambda v: v == "__nexus_central__",
            )

    livekit_cfg = manifest.get("livekit")
    livekit_enabled = isinstance(livekit_cfg, dict) and bool(livekit_cfg.get("enabled", True))
    if livekit_enabled:
        _check_field(
            "livekit.url",
            livekit_cfg.get("url"),
            lambda v: isinstance(v, str) and (v.startswith("wss://") or v.startswith("https://")) and not _looks_like_placeholder(v),
        )
        _check_field("livekit.api_key_secret_ref", livekit_cfg.get("api_key_secret_ref"), _is_valid_secret_ref)
        _check_field("livekit.api_secret_secret_ref", livekit_cfg.get("api_secret_secret_ref"), _is_valid_secret_ref)

    # Secret reference coverage against config_schema / recover_runtime_environment
    coverage = check_secret_reference_coverage(manifest)
    for uncovered in coverage["missing_from_manifest"]:
        missing_fields.append(f"secret_coverage.{uncovered}")

    oci_access: Dict[str, Any] = {
        "checked": False,
        "status": RecoveryStatus.UNVERIFIED.value,
        "detail": "Offline manifest validation only (OCI authentication not required).",
    }
    if check_oci or secret_provider is not None:
        probe_env = dict(os.environ)
        probe_env["NEXUS_OCI_KMS_AUTH_MODE"] = expected_auth_mode
        if vault_ocid:
            probe_env["NEXUS_OCI_VAULT_ID"] = vault_ocid
        auth_res = discover_oci_auth(probe_env, secret_provider=secret_provider)
        oci_access = {
            "checked": True,
            "status": auth_res.status.value,
            "auth_available": auth_res.auth_available,
            "vault_accessible": auth_res.vault_accessible,
            "detail": auth_res.detail,
        }

    # --- Multidimensional Status Semantics (Stage 3I.5) ---
    manifest_validity = "INVALID" if (structural_errors or invalid_fields) else "VALID"

    if invalid_fields:
        reference_completeness = RecoveryStatus.INVALID.value
    elif missing_fields or placeholder_fields:
        reference_completeness = RecoveryStatus.MISSING.value
    else:
        reference_completeness = RecoveryStatus.READY.value

    if oci_access["status"] == RecoveryStatus.READY.value:
        secret_source_access = "ACCESSIBLE"
    elif oci_access["status"] in (RecoveryStatus.INACCESSIBLE.value, RecoveryStatus.DISABLED.value, RecoveryStatus.INVALID.value):
        secret_source_access = "INACCESSIBLE"
    else:
        secret_source_access = "UNVERIFIED"

    secret_retrieval_readiness = (
        "READY"
        if (manifest_validity == "VALID" and reference_completeness == "READY" and secret_source_access == "ACCESSIBLE")
        else "BLOCKED"
    )

    kms_fields = ("oci.kms_backend", "oci.kms_key_ocid", "oci.kms_crypto_endpoint", "oci.kms_mgmt_endpoint")
    if any(f in invalid_fields for f in kms_fields):
        kms_readiness = RecoveryStatus.INVALID.value
    elif any(f in missing_fields or f in placeholder_fields for f in kms_fields):
        kms_readiness = RecoveryStatus.MISSING.value
    elif kms_provider is not None:
        try:
            kms_readiness = RecoveryStatus.READY.value if kms_provider.health_check() else RecoveryStatus.INACCESSIBLE.value
        except Exception:
            kms_readiness = RecoveryStatus.INACCESSIBLE.value
    else:
        kms_readiness = RecoveryStatus.READY.value if secret_source_access == "ACCESSIBLE" else RecoveryStatus.UNVERIFIED.value

    db_invalid = (not role_separation_ok) or any(f.startswith("database_roles.") for f in invalid_fields)
    db_missing = any(f.startswith("database_roles.") for f in missing_fields) or any(f.startswith("database_roles.") for f in placeholder_fields)
    if db_invalid:
        database_readiness = RecoveryStatus.INVALID.value
    elif db_missing:
        database_readiness = RecoveryStatus.MISSING.value
    else:
        database_readiness = RecoveryStatus.READY.value if secret_retrieval_readiness == "READY" else RecoveryStatus.UNVERIFIED.value

    runtime_readiness = (
        "READY"
        if (
            manifest_validity == "VALID"
            and reference_completeness == "READY"
            and secret_retrieval_readiness == "READY"
            and kms_readiness == "READY"
            and database_readiness == "READY"
        )
        else "BLOCKED"
    )

    dimensions = {
        "manifest_validity": manifest_validity,
        "reference_completeness": reference_completeness,
        "secret_source_access": secret_source_access,
        "secret_retrieval_readiness": secret_retrieval_readiness,
        "kms_readiness": kms_readiness,
        "database_readiness": database_readiness,
        "runtime_readiness": runtime_readiness,
    }

    status_explanation = (
        f"Manifest structure is {manifest_validity}, reference completeness is {reference_completeness}, "
        f"OCI secret source is {secret_source_access}, and application runtime readiness is {runtime_readiness}."
    )

    # Backward-compatible aggregate status
    if invalid_fields:
        overall = RecoveryStatus.INVALID.value
    elif missing_fields or placeholder_fields:
        overall = RecoveryStatus.MISSING.value
    elif oci_access["checked"] and oci_access["status"] != RecoveryStatus.READY.value:
        overall = oci_access["status"]
    else:
        overall = RecoveryStatus.READY.value

    return {
        "status": overall,
        "dimensions": dimensions,
        "status_explanation": status_explanation,
        "environment": env_name or "unknown",
        "strict_mode": strict,
        "expected_auth_mode": expected_auth_mode,
        "role_separation_ok": role_separation_ok,
        "missing_fields": missing_fields,
        "placeholder_fields": placeholder_fields,
        "invalid_fields": invalid_fields,
        "required_iam_permissions": required_iam,
        "iam_policy_verification": iam_verification,
        "secret_reference_coverage": coverage,
        "oci_access": oci_access,
    }


def generate_handoff_report(
    manifest: Mapping[str, Any],
    *,
    secret_provider: Optional[SecretProvider] = None,
    kms_provider: Optional[OCIVaultKMSProvider] = None,
    check_oci: bool = False,
) -> Dict[str, Any]:
    """Builds a fully redacted, owner-grouped operator handoff report with checklist and exact next actions."""
    validation = validate_handoff_manifest(
        manifest,
        secret_provider=secret_provider,
        kms_provider=kms_provider,
        check_oci=check_oci,
    )

    owner_checklist: Dict[str, List[Dict[str, Any]]] = {
        "oci_administrator": [],
        "identity_provider_administrator": [],
        "database_administrator": [],
        "application_operator": [],
    }
    checklist: List[Dict[str, Any]] = []

    def _add_item(field_path: str, state: str, action: str, *, mandatory: bool = True) -> None:
        owner = _classify_owner(field_path)
        item = {
            "owner": owner,
            "field": field_path,
            "state": state,
            "mandatory": mandatory,
            "action": redact_secret_text(action),
        }
        owner_checklist[owner].append(item)
        checklist.append(item)

    for f in validation["invalid_fields"]:
        _add_item(f, "INVALID", f"Correct invalid configuration value for '{f}'.", mandatory=True)
    for f in validation["placeholder_fields"]:
        _add_item(f, "PLACEHOLDER", f"Replace unresolved placeholder in '{f}' with the original non-secret reference.", mandatory=True)
    for f in validation["missing_fields"]:
        _add_item(f, "MISSING", f"Provide missing required reference for '{f}'.", mandatory=True)

    if validation["dimensions"]["secret_source_access"] != "ACCESSIBLE":
        _add_item(
            "oci.auth_and_vault_access",
            validation["dimensions"]["secret_source_access"],
            f"Run recovery/validation from an authorized OCI identity (auth_mode={validation['expected_auth_mode']}) with Vault read permissions.",
            mandatory=True,
        )

    next_actions: List[str] = []
    if validation["invalid_fields"]:
        next_actions.append("Fix invalid manifest fields: " + ", ".join(validation["invalid_fields"]))
    if validation["placeholder_fields"]:
        next_actions.append(
            "Replace unresolved placeholders with real OCI resource/endpoint/secret references: "
            + ", ".join(validation["placeholder_fields"])
        )
    if validation["missing_fields"]:
        next_actions.append("Populate missing required manifest fields: " + ", ".join(validation["missing_fields"]))
    if validation["dimensions"]["secret_source_access"] != "ACCESSIBLE":
        next_actions.append(
            f"Run validation/recovery from an authorized OCI environment (auth_mode={validation['expected_auth_mode']}) "
            "or provide ~/.oci/config with IAM permissions to read Vault secret-bundles and use KMS keys."
        )
    if not next_actions:
        next_actions.append(
            "Manifest and OCI access are READY; run recover_runtime_environment(role='control_plane') in-memory to inject secrets."
        )

    oci_cfg = manifest.get("oci") if isinstance(manifest.get("oci"), dict) else {}
    resource_refs = {
        "vault_display_name": oci_cfg.get("vault_display_name"),
        "vault_ocid": redact_secret_text(oci_cfg.get("vault_ocid") or ""),
        "kms_key_display_name": oci_cfg.get("kms_key_display_name"),
        "kms_key_ocid": redact_secret_text(oci_cfg.get("kms_key_ocid") or ""),
        "kms_crypto_endpoint": oci_cfg.get("kms_crypto_endpoint"),
        "kms_mgmt_endpoint": oci_cfg.get("kms_mgmt_endpoint"),
        "dynamic_group": oci_cfg.get("dynamic_group"),
    }

    return {
        "status": validation["status"],
        "dimensions": validation["dimensions"],
        "status_explanation": validation["status_explanation"],
        "environment": validation["environment"],
        "expected_auth_mode": validation["expected_auth_mode"],
        "role_separation_ok": validation["role_separation_ok"],
        "resource_references": resource_refs,
        "missing_fields": validation["missing_fields"],
        "placeholder_fields": validation["placeholder_fields"],
        "invalid_fields": validation["invalid_fields"],
        "required_iam_permissions": validation["required_iam_permissions"],
        "iam_policy_verification": validation["iam_policy_verification"],
        "secret_reference_coverage": validation["secret_reference_coverage"],
        "oci_access": validation["oci_access"],
        "owner_checklist": owner_checklist,
        "checklist": checklist,
        "next_operator_actions": next_actions,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Nexus Stage 3I.2/3I.4 Secure Configuration Recovery & Readiness Check")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ready = sub.add_parser("readiness", help="Print safe, redacted configuration readiness report.")
    p_ready.add_argument("--json", action="store_true", help="Output JSON instead of human-readable summary.")

    p_discover = sub.add_parser("discover", help="Inspect OCI auth and configured secret references without printing secrets.")
    p_discover.add_argument("--role", default="control_plane", choices=("control_plane", "worker", "maintenance", "migration"))

    p_manifest = sub.add_parser("validate-manifest", help="Validate operator handoff manifest and emit redacted handoff report.")
    p_manifest.add_argument("--manifest", default=str(DEFAULT_MANIFEST_PATH), help="Path to operator-handoff.manifest.json")
    p_manifest.add_argument("--json", action="store_true", help="Output JSON instead of human-readable summary.")
    p_manifest.add_argument("--check-oci", action="store_true", help="Also verify OCI Vault accessibility if authorized.")

    args = parser.parse_args(argv)
    if args.command == "readiness":
        report = build_readiness_report()
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(f"Nexus Config Readiness (env={report['env']}, strict={report['strict_mode']})")
            print(f"  Secret Source: {report['secret_source']['status']} ({report['secret_source']['detail']})")
            print(f"  DB & Redis:    {report['database_and_redis']['status']} (role_separation_ok={report['database_and_redis']['migration_db_excluded_from_runtime']})")
            print(f"  OIDC / JWKS:   {report['oidc_jwks']['status']}")
            print(f"  KMS:           {report['kms_and_central_credential']['kms_status']}")
            print(f"  Central LLM:   {report['kms_and_central_credential']['central_openrouter_record_status']}")
            print(f"  LiveKit:       {report['livekit']['status']} (enabled={report['livekit']['enabled']})")
        return 0

    if args.command == "discover":
        auth = discover_oci_auth()
        results = discover_secret_references(allowed_vars_for_role(args.role))
        print(f"OCI Auth: {auth.status.value} ({auth.detail})")
        for r in results:
            print(f"  {r.env_var}: {r.status.value} [{r.source}] - {r.detail}")
        return 0

    if args.command == "validate-manifest":
        manifest = load_handoff_manifest(args.manifest)
        handoff = generate_handoff_report(manifest, check_oci=args.check_oci)
        if args.json:
            print(json.dumps(handoff, indent=2))
        else:
            dims = handoff["dimensions"]
            print(f"Operator Handoff Report (env={handoff['environment']})")
            print(f"  Manifest Validity:      {dims['manifest_validity']}")
            print(f"  Reference Completeness: {dims['reference_completeness']}")
            print(f"  Secret Source Access:   {dims['secret_source_access']}")
            print(f"  Secret Retrieval:       {dims['secret_retrieval_readiness']}")
            print(f"  KMS Readiness:          {dims['kms_readiness']}")
            print(f"  Database Readiness:     {dims['database_readiness']} (role_separation_ok={handoff['role_separation_ok']})")
            print(f"  Runtime Readiness:      {dims['runtime_readiness']}")
            print(f"  Explanation:            {handoff['status_explanation']}")
            print(f"  IAM Policy Syntax:      valid={handoff['iam_policy_verification']['syntax_valid']} (applied={handoff['iam_policy_verification']['applied_status']})")
            print(f"  Secret Coverage:        complete={handoff['secret_reference_coverage']['coverage_complete']}")
            for owner, items in handoff["owner_checklist"].items():
                if items:
                    print(f"  Owner [{owner}]: {len(items)} item(s)")
            for action in handoff["next_operator_actions"]:
                print(f"  Next Action:            {action}")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())

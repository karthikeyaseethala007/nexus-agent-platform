"""
Canonical Runtime Configuration Schema & Environment Validator.
Phase 3B.2.1 Remediation (DEC-001 through DEC-009).

Single source of truth for control-plane ASGI API and LiveKit voice worker
environment variables. Fails closed in staging/production on missing,
mismatched, insecure, or mock-only configuration without logging secret values.
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

DEFAULT_LIVEKIT_AGENT_NAME = "nexus-voice-worker"
_AGENT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ALLOWED_STRICT_PG_SSLMODES = frozenset({"require", "verify-ca", "verify-full"})


def _has_strict_pg_tls(dsn: str) -> bool:
    raw = (dsn or "").strip()
    if not raw:
        return False
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", raw):
        qs = parse_qs(urlparse(raw).query, keep_blank_values=True)
        raw_modes = qs.get("sslmode", [])
        modes = [m.strip().lower() for m in raw_modes]
        return bool(modes) and all(m in _ALLOWED_STRICT_PG_SSLMODES for m in modes)
    matches = re.findall(r"(?:^|\s)sslmode\s*=\s*([^\s]+)", raw, flags=re.IGNORECASE)
    if not matches:
        return False
    return all(m.strip("'\"").lower() in _ALLOWED_STRICT_PG_SSLMODES for m in matches)


def validate_livekit_agent_name(value: Optional[str], *, strict: bool = False) -> str:
    """Validates and normalizes the canonical LiveKit agent_name."""
    cleaned = (value or "").strip()
    if not cleaned:
        if strict:
            raise ConfigurationError("LIVEKIT_AGENT_NAME is required in staging/production.")
        return DEFAULT_LIVEKIT_AGENT_NAME
    if not _AGENT_NAME_RE.fullmatch(cleaned):
        raise ConfigurationError(
            f"Invalid LIVEKIT_AGENT_NAME '{cleaned}': must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,127}}$."
        )
    return cleaned


class RuntimeConstructionMode(str, Enum):
    """Explicit construction contract for VoiceSession and LiveKitVoiceAgent."""

    PRODUCTION = "PRODUCTION"
    TEST_INJECTED = "TEST_INJECTED"


class ConfigurationError(ValueError):
    """Raised when deployment configuration is incomplete, inconsistent, or unsafe."""


STRICT_ENVIRONMENTS = frozenset({"staging", "production", "prod"})
DEV_ENVIRONMENTS = frozenset({"development", "dev", "local", "test"})
ALLOWED_KMS_BACKENDS = frozenset({"oci_vault", "oci", "local_dev"})
ALLOWED_OCI_AUTH_MODES = frozenset({"instance_principal", "workload_identity", "config_file"})


def get_nexus_env() -> str:
    env = (os.environ.get("NEXUS_ENV") or os.environ.get("ENVIRONMENT") or "development").strip().lower()
    return env or "development"


def is_strict_environment(env: Optional[str] = None) -> bool:
    target = (env or get_nexus_env()).strip().lower()
    return target in STRICT_ENVIRONMENTS


@dataclass(frozen=True)
class CanonicalRuntimeConfig:
    env: str
    strict_mode: bool
    bind_host: str
    port: int
    metrics_host: str
    metrics_port: int
    metrics_auth_token: Optional[str]
    trusted_proxy_ips: Tuple[str, ...]
    # Database
    db_runtime_url: Optional[str]
    db_maintenance_url: Optional[str]
    # Redis
    redis_url: Optional[str]
    # OIDC / Auth
    oidc_issuer: Optional[str]
    oidc_jwks_url: Optional[str]
    oidc_audience: str
    oidc_tenant_claim: str
    oidc_allowed_algorithms: Tuple[str, ...]
    dev_hs256_signing_key: Optional[str]
    # KMS
    kms_backend: Optional[str]
    oci_kms_key_id: Optional[str]
    oci_kms_crypto_endpoint: Optional[str]
    oci_kms_mgmt_endpoint: Optional[str]
    oci_kms_auth_mode: str
    # Model / OpenRouter
    model_execution_mode: str
    openrouter_base_url: str
    openrouter_site_url: str
    openrouter_app_name: str
    allow_direct_provider_fallback: bool
    # Streaming & Telephony & Worker
    stream_token_secret: Optional[str]
    livekit_url: Optional[str]
    livekit_api_key: Optional[str]
    livekit_api_secret: Optional[str]
    livekit_agent_name: str
    stt_provider: str
    tts_provider: str
    enable_dev_simulation: bool
    # Cost & Speech Guardrails
    openrouter_max_spend_usd: float
    openrouter_max_request_cost_usd: float
    openrouter_max_input_tokens: int
    openrouter_max_output_tokens: int
    deepgram_max_audio_duration_sec: float
    deepgram_max_session_duration_sec: float
    cartesia_verified_remaining_credits: Optional[int]
    cartesia_max_chars_per_turn: int
    cartesia_max_chars_per_session: int
    cartesia_max_turns_per_session: int

    def redacted_summary(self) -> Dict[str, Any]:
        """Safe diagnostic view excluding all secret values."""
        return {
            "env": self.env,
            "strict_mode": self.strict_mode,
            "bind_host": self.bind_host,
            "port": self.port,
            "metrics_port": self.metrics_port,
            "has_metrics_auth_token": bool(self.metrics_auth_token),
            "has_db_runtime_url": bool(self.db_runtime_url),
            "has_db_maintenance_url": bool(self.db_maintenance_url),
            "has_redis_url": bool(self.redis_url),
            "oidc_issuer": self.oidc_issuer,
            "oidc_jwks_url": self.oidc_jwks_url,
            "oidc_audience": self.oidc_audience,
            "oidc_tenant_claim": self.oidc_tenant_claim,
            "kms_backend": self.kms_backend,
            "oci_kms_auth_mode": self.oci_kms_auth_mode,
            "has_oci_kms_key_id": bool(self.oci_kms_key_id),
            "model_execution_mode": self.model_execution_mode,
            "openrouter_base_url": self.openrouter_base_url,
            "has_stream_token_secret": bool(self.stream_token_secret),
            "has_livekit_credentials": bool(self.livekit_url and self.livekit_api_key and self.livekit_api_secret),
            "livekit_agent_name": self.livekit_agent_name,
            "stt_provider": self.stt_provider,
            "tts_provider": self.tts_provider,
            "enable_dev_simulation": self.enable_dev_simulation,
        }


def _env_opt(name: str) -> Optional[str]:
    val = os.environ.get(name)
    if val is None:
        return None
    stripped = val.strip()
    return stripped or None


def load_and_validate_runtime_config(role: str = "control_plane") -> CanonicalRuntimeConfig:
    """
    Loads canonical environment variables and validates all invariants for `role`
    ('control_plane' or 'worker'). In staging/production, any missing dependency,
    conflicting legacy alias, or insecure fallback raises ConfigurationError.
    """
    env = get_nexus_env()
    strict = is_strict_environment(env)

    # Reject conflicting legacy aliases (any OCI_VAULT_* or OCI_KMS_AUTH_MODE)
    for k, v in os.environ.items():
        if (k.startswith("OCI_VAULT_") or k == "OCI_KMS_AUTH_MODE") and v.strip():
            raise ConfigurationError(
                f"Legacy conflicting env var '{k}' (OCI_VAULT_*) detected. "
                "Use canonical NEXUS_OCI_KMS_* variables instead."
            )

    bind_host = _env_opt("NEXUS_BIND_HOST") or ("0.0.0.0" if strict else "127.0.0.1")
    port = int(_env_opt("PORT") or "8080")
    metrics_host = _env_opt("NEXUS_METRICS_HOST") or "127.0.0.1"
    metrics_port = int(_env_opt("NEXUS_METRICS_PORT") or "9090")
    metrics_auth_token = _env_opt("NEXUS_METRICS_AUTH_TOKEN")

    raw_proxies = _env_opt("NEXUS_TRUSTED_PROXY_IPS") or "127.0.0.1/32"
    trusted_proxy_ips = tuple(p.strip() for p in raw_proxies.split(",") if p.strip())

    db_runtime_url = _env_opt("NEXUS_DB_RUNTIME_URL")
    db_maintenance_url = _env_opt("NEXUS_DB_MAINTENANCE_URL")
    redis_url = _env_opt("NEXUS_REDIS_URL")

    oidc_issuer = _env_opt("NEXUS_OIDC_ISSUER")
    oidc_jwks_url = _env_opt("NEXUS_OIDC_JWKS_URL")
    oidc_audience = _env_opt("NEXUS_OIDC_AUDIENCE") or "nexus-api"
    oidc_tenant_claim = _env_opt("NEXUS_OIDC_TENANT_CLAIM") or "tenant_id"
    raw_algs = _env_opt("NEXUS_OIDC_ALLOWED_ALGORITHMS") or "RS256"
    oidc_allowed_algorithms = tuple(a.strip().upper() for a in raw_algs.split(",") if a.strip())
    dev_hs256_signing_key = _env_opt("NEXUS_JWT_SIGNING_KEY")

    kms_backend_raw = _env_opt("NEXUS_KMS_BACKEND")
    kms_backend = kms_backend_raw.lower() if kms_backend_raw else None
    oci_kms_key_id = _env_opt("NEXUS_OCI_KMS_KEY_ID")
    oci_kms_crypto_endpoint = _env_opt("NEXUS_OCI_KMS_CRYPTO_ENDPOINT")
    oci_kms_mgmt_endpoint = _env_opt("NEXUS_OCI_KMS_MGMT_ENDPOINT")
    oci_kms_auth_mode = (_env_opt("NEXUS_OCI_KMS_AUTH_MODE") or _env_opt("NEXUS_OCI_AUTH_MODE") or "instance_principal").lower()

    exec_mode_default = "LIVE_ONLY" if strict else "MOCK_ALLOWED"
    model_execution_mode = (_env_opt("NEXUS_MODEL_EXECUTION_MODE") or exec_mode_default).upper()
    openrouter_base_url = _env_opt("OPENROUTER_BASE_URL") or "https://openrouter.ai/api/v1"
    openrouter_site_url = _env_opt("OPENROUTER_SITE_URL") or "https://nexusagent.io"
    openrouter_app_name = _env_opt("OPENROUTER_APP_NAME") or "Nexus Agent Platform"
    allow_direct_provider_fallback = (_env_opt("NEXUS_ALLOW_DIRECT_PROVIDER_FALLBACK") or "false").lower() in ("1", "true", "yes")

    stream_token_secret = _env_opt("NEXUS_STREAM_TOKEN_SECRET")
    livekit_url = _env_opt("LIVEKIT_URL")
    livekit_api_key = _env_opt("LIVEKIT_API_KEY")
    livekit_api_secret = _env_opt("LIVEKIT_API_SECRET")
    livekit_agent_name = validate_livekit_agent_name(os.environ.get("LIVEKIT_AGENT_NAME"), strict=strict)
    stt_provider = (_env_opt("NEXUS_STT_PROVIDER") or ("deepgram" if strict else "mock")).lower()
    tts_provider = (_env_opt("NEXUS_TTS_PROVIDER") or ("cartesia" if strict else "mock")).lower()
    enable_dev_simulation = (_env_opt("NEXUS_ENABLE_DEV_SIMULATION") or "false").lower() == "true"

    def _parse_pos_float(name: str, default: float) -> float:
        raw = _env_opt(name)
        if raw is None:
            return default
        try:
            val = float(raw)
        except ValueError as exc:
            raise ConfigurationError(f"{name} must be a valid positive number (got {raw!r}).") from exc
        if not math.isfinite(val) or val <= 0.0:
            raise ConfigurationError(f"{name} must be > 0 (got {val}).")
        return val

    def _parse_pos_int(name: str, default: int) -> int:
        raw = _env_opt(name)
        if raw is None:
            return default
        try:
            val = int(raw)
        except ValueError as exc:
            raise ConfigurationError(f"{name} must be a valid positive integer (got {raw!r}).") from exc
        if val <= 0:
            raise ConfigurationError(f"{name} must be > 0 (got {val}).")
        return val

    openrouter_max_spend_usd = _parse_pos_float("NEXUS_OPENROUTER_MAX_SPEND_USD", 50.0)
    openrouter_max_request_cost_usd = _parse_pos_float("NEXUS_OPENROUTER_MAX_REQUEST_COST_USD", 0.21)
    openrouter_max_input_tokens = _parse_pos_int("NEXUS_OPENROUTER_MAX_INPUT_TOKENS", 4000)
    openrouter_max_output_tokens = _parse_pos_int("NEXUS_OPENROUTER_MAX_OUTPUT_TOKENS", 1024)
    if stt_provider == "deepgram" and (
        (_env_opt("NEXUS_TENANT_ID") == "tenant-live-canary-01")
        or (_env_opt("NEXUS_DEEPGRAM_REQUIRE_EXPLICIT_LIMITS") or "").lower() in ("1", "true", "yes")
    ):
        if _env_opt("NEXUS_DEEPGRAM_MAX_AUDIO_DURATION_SEC") is None or _env_opt("NEXUS_DEEPGRAM_MAX_SESSION_DURATION_SEC") is None:
            raise ConfigurationError(
                "NEXUS_DEEPGRAM_MAX_AUDIO_DURATION_SEC and NEXUS_DEEPGRAM_MAX_SESSION_DURATION_SEC "
                "must be explicitly configured for canary Deepgram STT (no silent 300s fallback)."
            )
    deepgram_max_audio_duration_sec = _parse_pos_float("NEXUS_DEEPGRAM_MAX_AUDIO_DURATION_SEC", 300.0)
    deepgram_max_session_duration_sec = _parse_pos_float("NEXUS_DEEPGRAM_MAX_SESSION_DURATION_SEC", 300.0)
    raw_cartesia_bal = _env_opt("NEXUS_CARTESIA_VERIFIED_REMAINING_CREDITS")
    cartesia_verified_remaining_credits: Optional[int] = None
    if raw_cartesia_bal is not None:
        try:
            cartesia_verified_remaining_credits = int(raw_cartesia_bal)
        except ValueError as exc:
            raise ConfigurationError(f"NEXUS_CARTESIA_VERIFIED_REMAINING_CREDITS must be an integer (got {raw_cartesia_bal!r}).") from exc
        if cartesia_verified_remaining_credits < 0:
            raise ConfigurationError("NEXUS_CARTESIA_VERIFIED_REMAINING_CREDITS must be >= 0.")
    cartesia_max_chars_per_turn = _parse_pos_int("NEXUS_CARTESIA_MAX_CHARS_PER_TURN", 4096)
    cartesia_max_chars_per_session = _parse_pos_int("NEXUS_CARTESIA_MAX_CHARS_PER_SESSION", 81920)
    cartesia_max_turns_per_session = _parse_pos_int("NEXUS_CARTESIA_MAX_TURNS_PER_SESSION", 20)

    if kms_backend and kms_backend not in ALLOWED_KMS_BACKENDS:
        raise ConfigurationError(f"Unsupported NEXUS_KMS_BACKEND '{kms_backend}'.")
    if oci_kms_auth_mode not in ALLOWED_OCI_AUTH_MODES:
        raise ConfigurationError(f"Unsupported NEXUS_OCI_KMS_AUTH_MODE '{oci_kms_auth_mode}'.")
    if oidc_tenant_claim != "tenant_id":
        raise ConfigurationError(f"DEC-003 violation: NEXUS_OIDC_TENANT_CLAIM must be 'tenant_id', got '{oidc_tenant_claim}'.")

    if strict:
        if enable_dev_simulation:
            raise ConfigurationError("NEXUS_ENABLE_DEV_SIMULATION=true is prohibited in staging/production.")
        if not db_runtime_url:
            raise ConfigurationError("NEXUS_DB_RUNTIME_URL is required in staging/production.")
        if not redis_url:
            raise ConfigurationError("NEXUS_REDIS_URL is required in staging/production (fail closed on JTI store).")
        if kms_backend not in ("oci_vault", "oci"):
            raise ConfigurationError(
                f"NEXUS_KMS_BACKEND must be 'oci_vault' in staging/production (got {kms_backend!r}); local_dev is forbidden."
            )
        if not (oci_kms_key_id and oci_kms_crypto_endpoint and oci_kms_mgmt_endpoint):
            raise ConfigurationError(
                "NEXUS_OCI_KMS_KEY_ID, NEXUS_OCI_KMS_CRYPTO_ENDPOINT, and NEXUS_OCI_KMS_MGMT_ENDPOINT are all required."
            )
        if not oci_kms_crypto_endpoint.startswith("https://") or not oci_kms_mgmt_endpoint.startswith("https://"):
            raise ConfigurationError("OCI KMS endpoints must use HTTPS.")
        if model_execution_mode != "LIVE_ONLY":
            raise ConfigurationError("NEXUS_MODEL_EXECUTION_MODE must be 'LIVE_ONLY' in staging/production.")
        if not (livekit_url and livekit_api_key and livekit_api_secret):
            raise ConfigurationError("LIVEKIT_URL, LIVEKIT_API_KEY, and LIVEKIT_API_SECRET are required.")

        if role == "control_plane":
            if not (oidc_issuer and oidc_jwks_url):
                raise ConfigurationError(
                    "NEXUS_OIDC_ISSUER and NEXUS_OIDC_JWKS_URL are mandatory in staging/production; HS256 fallback is prohibited."
                )
            if any(a == "NONE" or a.startswith("HS") for a in oidc_allowed_algorithms):
                raise ConfigurationError("Symmetric HS* or 'none' algorithms are prohibited in staging/production.")
            if not stream_token_secret or len(stream_token_secret) < 32:
                raise ConfigurationError(
                    "NEXUS_STREAM_TOKEN_SECRET (>= 32 chars) must be explicitly configured in staging/production "
                    "(process-local random secrets break multi-replica validation)."
                )
            if not metrics_auth_token or len(metrics_auth_token) < 16:
                raise ConfigurationError("NEXUS_METRICS_AUTH_TOKEN is required for :9090 metrics in staging/production.")

        if role == "worker":
            if stt_provider == "mock" or tts_provider == "mock":
                raise ConfigurationError("Mock STT/TTS providers are forbidden in staging/production voice worker.")
            if stt_provider == "deepgram" and not _env_opt("DEEPGRAM_API_KEY"):
                raise ConfigurationError("DEEPGRAM_API_KEY is required when NEXUS_STT_PROVIDER=deepgram.")
            if tts_provider == "cartesia" and not _env_opt("CARTESIA_API_KEY"):
                raise ConfigurationError("CARTESIA_API_KEY is required when NEXUS_TTS_PROVIDER=cartesia.")
            if tts_provider == "elevenlabs" and not _env_opt("ELEVENLABS_API_KEY"):
                raise ConfigurationError("ELEVENLABS_API_KEY is required when NEXUS_TTS_PROVIDER=elevenlabs.")

        if not _has_strict_pg_tls(db_runtime_url):
            raise ConfigurationError(
                "NEXUS_DB_RUNTIME_URL must enforce TLS (sslmode=require, verify-ca, or verify-full) in staging/production."
            )
        if db_maintenance_url and not _has_strict_pg_tls(db_maintenance_url):
            raise ConfigurationError(
                "NEXUS_DB_MAINTENANCE_URL must enforce TLS (sslmode=require, verify-ca, or verify-full) in staging/production."
            )
        if urlparse(redis_url).scheme.lower() != "rediss":
            raise ConfigurationError("NEXUS_REDIS_URL must use rediss:// (TLS) in staging/production.")
        if role == "control_plane" and (
            urlparse(oidc_issuer).scheme.lower() != "https" or urlparse(oidc_jwks_url).scheme.lower() != "https"
        ):
            raise ConfigurationError("NEXUS_OIDC_ISSUER and NEXUS_OIDC_JWKS_URL must use https:// in staging/production.")

    return CanonicalRuntimeConfig(
        env=env,
        strict_mode=strict,
        bind_host=bind_host,
        port=port,
        metrics_host=metrics_host,
        metrics_port=metrics_port,
        metrics_auth_token=metrics_auth_token,
        trusted_proxy_ips=trusted_proxy_ips,
        db_runtime_url=db_runtime_url,
        db_maintenance_url=db_maintenance_url,
        redis_url=redis_url,
        oidc_issuer=oidc_issuer,
        oidc_jwks_url=oidc_jwks_url,
        oidc_audience=oidc_audience,
        oidc_tenant_claim=oidc_tenant_claim,
        oidc_allowed_algorithms=oidc_allowed_algorithms,
        dev_hs256_signing_key=dev_hs256_signing_key,
        kms_backend=kms_backend,
        oci_kms_key_id=oci_kms_key_id,
        oci_kms_crypto_endpoint=oci_kms_crypto_endpoint,
        oci_kms_mgmt_endpoint=oci_kms_mgmt_endpoint,
        oci_kms_auth_mode=oci_kms_auth_mode,
        model_execution_mode=model_execution_mode,
        openrouter_base_url=openrouter_base_url,
        openrouter_site_url=openrouter_site_url,
        openrouter_app_name=openrouter_app_name,
        allow_direct_provider_fallback=allow_direct_provider_fallback,
        stream_token_secret=stream_token_secret,
        livekit_url=livekit_url,
        livekit_api_key=livekit_api_key,
        livekit_api_secret=livekit_api_secret,
        livekit_agent_name=livekit_agent_name,
        stt_provider=stt_provider,
        tts_provider=tts_provider,
        enable_dev_simulation=enable_dev_simulation,
        openrouter_max_spend_usd=openrouter_max_spend_usd,
        openrouter_max_request_cost_usd=openrouter_max_request_cost_usd,
        openrouter_max_input_tokens=openrouter_max_input_tokens,
        openrouter_max_output_tokens=openrouter_max_output_tokens,
        deepgram_max_audio_duration_sec=deepgram_max_audio_duration_sec,
        deepgram_max_session_duration_sec=deepgram_max_session_duration_sec,
        cartesia_verified_remaining_credits=cartesia_verified_remaining_credits,
        cartesia_max_chars_per_turn=cartesia_max_chars_per_turn,
        cartesia_max_chars_per_session=cartesia_max_chars_per_session,
        cartesia_max_turns_per_session=cartesia_max_turns_per_session,
    )


def build_openrouter_budget_dependencies(cfg: CanonicalRuntimeConfig) -> Tuple[Any, Any, Any]:
    """Constructs fail-closed OpenRouterBudgetPolicy, SandboxGuardrailController, and OpenRouterSettlementLedger."""
    from src.voice_engine.openrouter_accounting import OpenRouterBudgetPolicy, OpenRouterSettlementLedger
    from src.voice_engine.qualification_guardrails import SandboxGuardrailConfig, SandboxGuardrailController

    policy = OpenRouterBudgetPolicy(
        max_request_cost_usd=cfg.openrouter_max_request_cost_usd,
        standard_input_token_limit=cfg.openrouter_max_input_tokens,
        max_output_tokens=cfg.openrouter_max_output_tokens,
        include_cache_write_worst_case=True,
        require_explicit_output_cap=True,
        require_live_only=(cfg.model_execution_mode == "LIVE_ONLY"),
        allow_model_substitution=False,
    )
    ctrl = SandboxGuardrailController(
        config=SandboxGuardrailConfig(
            max_spend_usd=cfg.openrouter_max_spend_usd,
            max_request_cost_usd=cfg.openrouter_max_request_cost_usd,
            max_duration_sec=cfg.deepgram_max_session_duration_sec,
            allow_live_execution=cfg.strict_mode,
        )
    )
    ledger = OpenRouterSettlementLedger()
    return policy, ctrl, ledger

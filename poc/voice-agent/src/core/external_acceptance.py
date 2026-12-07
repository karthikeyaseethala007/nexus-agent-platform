"""
Stage 3K — Gated External Acceptance Test Harness.

Safely checks infrastructure prerequisites without printing secrets, runs only
acceptance groups whose prerequisites are satisfied, reuses existing pytest
suites and core validation helpers, and never falls back to mocks or dev auth.

Exit codes:
  0: All selected acceptance groups PASSED.
  1: One or more executed acceptance groups FAILED.
  2: No failures, but one or more selected groups are BLOCKED or NOT_RUN due to unavailable prerequisites.
  3: Invalid arguments or harness configuration error.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import platform
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from src.core.config_recovery import (
    _looks_like_placeholder,
    discover_oci_auth,
    redact_secret_text,
)
from src.core.db_config import RuntimeDatabaseIdentityError, assert_isolated_test_db_url
from src.core.redis_guard import (
    IsolatedRedisIdentityError,
    assert_isolated_test_redis_url,
    assert_scratch_redis_marker_on_client,
    parse_redis_target,
)


class AcceptanceStatus(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    BLOCKED = "BLOCKED"
    NOT_RUN = "NOT_RUN"


ALL_ACCEPTANCE_GROUPS: Tuple[str, ...] = (
    "postgres",
    "redis",
    "oci-kms",
    "oidc",
    "model-manager",
    "livekit",
    "media-providers",
)

POSTGRES_TEST_FILES: Tuple[str, ...] = (
    "tests/test_stage3h5_postgres.py",
    "tests/test_stage3h4_postgres.py",
    "tests/test_stage3h3_postgres.py",
    "tests/test_stage3f3_postgres.py",
    "tests/test_phase2c_postgres.py",
    "tests/test_phase2d_persistence_stress.py",
)

LIVEKIT_SFU_TEST_FILE = "tests/test_live_sfu_integration.py"


@dataclass(frozen=True)
class PrerequisiteCheck:
    name: str
    satisfied: bool
    detail: str


@dataclass
class GroupResult:
    group: str
    status: AcceptanceStatus
    prerequisites: List[Dict[str, Any]]
    reused_targets: List[str]
    detail: str
    cost_warning: Optional[str] = None
    output_summary: Optional[str] = None
    checks: Optional[Dict[str, str]] = None


def _has_real_env(env: Mapping[str, str], key: str) -> bool:
    val = (env.get(key) or "").strip()
    return bool(val) and not _looks_like_placeholder(val)


def _has_any_real_env(env: Mapping[str, str], keys: Sequence[str]) -> Optional[str]:
    for k in keys:
        if _has_real_env(env, k):
            return k
    return None


def _pkg_installed(mod_name: str) -> bool:
    try:
        importlib.import_module(mod_name)
        return True
    except ImportError:
        return False


def check_postgres_prereqs(env: Mapping[str, str]) -> List[PrerequisiteCheck]:
    opt_in_ok = env.get("NEXUS_ALLOW_DESTRUCTIVE_TEST_DB") == "1"
    test_url = (env.get("NEXUS_DB_TEST_URL") or "").strip()
    maint_url = (env.get("NEXUS_DB_TEST_MAINT_URL") or "").strip()

    test_ok = False
    test_detail = "Missing NEXUS_DB_TEST_URL (fallback to NEXUS_DB_RUNTIME_URL is prohibited)"
    if _has_real_env(env, "NEXUS_DB_TEST_URL"):
        try:
            assert_isolated_test_db_url(
                test_url,
                label="NEXUS_DB_TEST_URL",
                env=env,
                require_destructive_opt_in=False,
            )
            test_ok = True
            test_detail = "NEXUS_DB_TEST_URL validated for isolated nexus_integration_test (redacted)"
        except RuntimeDatabaseIdentityError as exc:
            test_detail = redact_secret_text(str(exc), env.values())

    maint_ok = False
    maint_detail = "Missing NEXUS_DB_TEST_MAINT_URL (fallback to NEXUS_DB_MAINTENANCE_URL is prohibited)"
    if _has_real_env(env, "NEXUS_DB_TEST_MAINT_URL"):
        try:
            assert_isolated_test_db_url(
                maint_url,
                label="NEXUS_DB_TEST_MAINT_URL",
                env=env,
                require_destructive_opt_in=False,
            )
            maint_ok = True
            maint_detail = "NEXUS_DB_TEST_MAINT_URL validated for isolated nexus_integration_test (redacted)"
        except RuntimeDatabaseIdentityError as exc:
            maint_detail = redact_secret_text(str(exc), env.values())

    return [
        PrerequisiteCheck(
            name="psycopg_installed",
            satisfied=_pkg_installed("psycopg"),
            detail="psycopg package available" if _pkg_installed("psycopg") else "psycopg package missing",
        ),
        PrerequisiteCheck(
            name="destructive_test_opt_in",
            satisfied=opt_in_ok,
            detail="NEXUS_ALLOW_DESTRUCTIVE_TEST_DB=1 verified" if opt_in_ok else "Set NEXUS_ALLOW_DESTRUCTIVE_TEST_DB=1 to authorize destructive scratch DB tests",
        ),
        PrerequisiteCheck(
            name="isolated_test_db_url",
            satisfied=test_ok,
            detail=test_detail,
        ),
        PrerequisiteCheck(
            name="isolated_test_maint_url",
            satisfied=maint_ok,
            detail=maint_detail,
        ),
    ]


def check_redis_prereqs(env: Mapping[str, str]) -> List[PrerequisiteCheck]:
    opt_in_ok = env.get("NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS") == "1"
    test_url = (env.get("NEXUS_REDIS_TEST_URL") or "").strip()
    url_ok = False
    url_detail = "Missing NEXUS_REDIS_TEST_URL (fallback to NEXUS_REDIS_URL is prohibited)"
    if _has_real_env(env, "NEXUS_REDIS_TEST_URL"):
        try:
            assert_isolated_test_redis_url(
                test_url,
                label="NEXUS_REDIS_TEST_URL",
                env=env,
                require_destructive_opt_in=False,
            )
            url_ok = True
            url_detail = "NEXUS_REDIS_TEST_URL validated for isolated scratch Redis (redacted)"
        except IsolatedRedisIdentityError as exc:
            url_detail = redact_secret_text(str(exc), env.values())
    return [
        PrerequisiteCheck(
            name="redis_installed",
            satisfied=_pkg_installed("redis"),
            detail="redis package available" if _pkg_installed("redis") else "redis package missing",
        ),
        PrerequisiteCheck(
            name="destructive_redis_opt_in",
            satisfied=opt_in_ok,
            detail="NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS=1 verified"
            if opt_in_ok
            else "Set NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS=1 to authorize destructive scratch Redis tests",
        ),
        PrerequisiteCheck(
            name="isolated_test_redis_url",
            satisfied=url_ok,
            detail=url_detail,
        ),
    ]


def check_redis_readonly_prereqs(env: Mapping[str, str]) -> List[PrerequisiteCheck]:
    raw_url = (env.get("NEXUS_REDIS_URL") or "").strip()
    url_ok = False
    url_detail = "Missing NEXUS_REDIS_URL for read-only connectivity check"
    if _has_real_env(env, "NEXUS_REDIS_URL"):
        try:
            parse_redis_target(raw_url, label="NEXUS_REDIS_URL")
            url_ok = True
            url_detail = "NEXUS_REDIS_URL configured for read-only connectivity check (redacted)"
        except IsolatedRedisIdentityError as exc:
            url_detail = redact_secret_text(str(exc), env.values())
    return [
        PrerequisiteCheck(
            name="redis_installed",
            satisfied=_pkg_installed("redis"),
            detail="redis package available" if _pkg_installed("redis") else "redis package missing",
        ),
        PrerequisiteCheck(
            name="redis_url",
            satisfied=url_ok,
            detail=url_detail,
        ),
    ]


def check_oci_kms_prereqs(env: Mapping[str, str]) -> List[PrerequisiteCheck]:
    backend = (env.get("NEXUS_KMS_BACKEND") or "").strip().lower()
    backend_ok = backend in ("oci_vault", "oci")
    key_ok = _has_real_env(env, "NEXUS_OCI_KMS_KEY_ID") and (env.get("NEXUS_OCI_KMS_KEY_ID") or "").strip().startswith("ocid1.")
    crypto_ok = _has_real_env(env, "NEXUS_OCI_KMS_CRYPTO_ENDPOINT") and (env.get("NEXUS_OCI_KMS_CRYPTO_ENDPOINT") or "").strip().startswith("https://")
    mgmt_ok = _has_real_env(env, "NEXUS_OCI_KMS_MGMT_ENDPOINT") and (env.get("NEXUS_OCI_KMS_MGMT_ENDPOINT") or "").strip().startswith("https://")
    vault_ok = _has_real_env(env, "NEXUS_OCI_VAULT_ID") and (env.get("NEXUS_OCI_VAULT_ID") or "").strip().startswith("ocid1.")
    # Pass env without NEXUS_OCI_VAULT_ID to discover_oci_auth so prerequisite discovery never makes live network calls.
    local_probe_env = {k: v for k, v in env.items() if k != "NEXUS_OCI_VAULT_ID"}
    auth_info = discover_oci_auth(local_probe_env)
    return [
        PrerequisiteCheck(
            name="kms_backend_oci_vault",
            satisfied=backend_ok,
            detail="NEXUS_KMS_BACKEND=oci_vault" if backend_ok else "NEXUS_KMS_BACKEND must be 'oci_vault' (local_dev forbidden)",
        ),
        PrerequisiteCheck(
            name="oci_kms_references",
            satisfied=key_ok and crypto_ok and mgmt_ok and vault_ok,
            detail="OCI Vault & KMS OCID/HTTPS references present" if (key_ok and crypto_ok and mgmt_ok and vault_ok) else "Missing NEXUS_OCI_VAULT_ID, NEXUS_OCI_KMS_KEY_ID, or KMS HTTPS endpoints",
        ),
        PrerequisiteCheck(
            name="oci_auth",
            satisfied=auth_info.auth_available,
            detail=auth_info.detail if not auth_info.auth_available else f"OCI auth prerequisites available ({auth_info.auth_mode})",
        ),
    ]


def check_oidc_prereqs(env: Mapping[str, str]) -> List[PrerequisiteCheck]:
    issuer_ok = _has_real_env(env, "NEXUS_OIDC_ISSUER") and (env.get("NEXUS_OIDC_ISSUER") or "").strip().startswith("https://")
    jwks_ok = _has_real_env(env, "NEXUS_OIDC_JWKS_URL") and (env.get("NEXUS_OIDC_JWKS_URL") or "").strip().startswith("https://")
    algs = [a.strip().upper() for a in (env.get("NEXUS_OIDC_ALLOWED_ALGORITHMS") or "RS256").split(",") if a.strip()]
    rs256_only = ("RS256" in algs) and not any(a == "NONE" or a.startswith("HS") for a in algs)
    redis_ok = _has_real_env(env, "NEXUS_REDIS_URL")
    return [
        PrerequisiteCheck(
            name="oidc_issuer_and_jwks",
            satisfied=issuer_ok and jwks_ok,
            detail="HTTPS OIDC issuer and JWKS URL present" if (issuer_ok and jwks_ok) else "Missing HTTPS NEXUS_OIDC_ISSUER or NEXUS_OIDC_JWKS_URL",
        ),
        PrerequisiteCheck(
            name="oidc_rs256_only",
            satisfied=rs256_only,
            detail="RS256 enforced (HS*/none prohibited)" if rs256_only else "Insecure OIDC algorithm configured; RS256 required",
        ),
        PrerequisiteCheck(
            name="redis_jti_store",
            satisfied=redis_ok,
            detail="NEXUS_REDIS_URL configured for fail-closed JTI revocation" if redis_ok else "Missing NEXUS_REDIS_URL for fail-closed JTI store",
        ),
    ]


def check_model_manager_prereqs(env: Mapping[str, str]) -> List[PrerequisiteCheck]:
    db_ok = _has_real_env(env, "NEXUS_DB_RUNTIME_URL")
    oci_checks = check_oci_kms_prereqs(env)
    kms_ok = all(c.satisfied for c in oci_checks)
    return [
        PrerequisiteCheck(
            name="runtime_db_dsn",
            satisfied=db_ok,
            detail="NEXUS_DB_RUNTIME_URL configured (redacted)" if db_ok else "Missing NEXUS_DB_RUNTIME_URL for __nexus_central__ lookup",
        ),
        PrerequisiteCheck(
            name="oci_kms_ready",
            satisfied=kms_ok,
            detail="OCI KMS prerequisites satisfied" if kms_ok else "OCI KMS prerequisites missing or inaccessible",
        ),
    ]


def check_livekit_prereqs(env: Mapping[str, str]) -> List[PrerequisiteCheck]:
    url_val = (env.get("LIVEKIT_URL") or "").strip()
    url_ok = _has_real_env(env, "LIVEKIT_URL") and (url_val.startswith("wss://") or url_val.startswith("ws://"))
    key_ok = _has_real_env(env, "LIVEKIT_API_KEY")
    sec_ok = _has_real_env(env, "LIVEKIT_API_SECRET")
    sfu_flag = (env.get("NEXUS_ACCEPTANCE_LIVE_SFU") or "").strip().lower() in ("1", "true", "yes")
    return [
        PrerequisiteCheck(
            name="livekit_credentials",
            satisfied=url_ok and key_ok and sec_ok,
            detail="LIVEKIT_URL, LIVEKIT_API_KEY, and LIVEKIT_API_SECRET present" if (url_ok and key_ok and sec_ok) else "Missing LIVEKIT_URL, LIVEKIT_API_KEY, or LIVEKIT_API_SECRET",
        ),
        PrerequisiteCheck(
            name="live_sfu_opt_in",
            satisfied=sfu_flag,
            detail="NEXUS_ACCEPTANCE_LIVE_SFU=1 enabled" if sfu_flag else "Set NEXUS_ACCEPTANCE_LIVE_SFU=1 when live SFU + token server are running",
        ),
    ]


def check_media_providers_prereqs(env: Mapping[str, str], *, allow_paid_provider_calls: bool) -> List[PrerequisiteCheck]:
    provider_key = _has_any_real_env(
        env,
        ("OPENROUTER_API_KEY", "DEEPGRAM_API_KEY", "CARTESIA_API_KEY", "ELEVENLABS_API_KEY", "OPENAI_API_KEY"),
    )
    return [
        PrerequisiteCheck(
            name="explicit_paid_opt_in",
            satisfied=allow_paid_provider_calls,
            detail="Explicit --allow-paid-provider-calls flag provided" if allow_paid_provider_calls else "Blocked by default: pass --allow-paid-provider-calls to opt in (potential provider usage cost)",
        ),
        PrerequisiteCheck(
            name="provider_api_key",
            satisfied=provider_key is not None,
            detail=f"Provider key {provider_key} present (redacted)" if provider_key else "Missing external provider API key (OPENROUTER/DEEPGRAM/CARTESIA/ELEVENLABS/OPENAI)",
        ),
    ]


def _run_postgres_acceptance(files: Sequence[str], *, cwd: Path, env: Mapping[str, str]) -> Tuple[bool, str]:
    test_url = assert_isolated_test_db_url(env.get("NEXUS_DB_TEST_URL", ""), label="NEXUS_DB_TEST_URL", env=env)
    maint_url = assert_isolated_test_db_url(env.get("NEXUS_DB_TEST_MAINT_URL", ""), label="NEXUS_DB_TEST_MAINT_URL", env=env)
    scrubbed_env = {
        k: v
        for k, v in env.items()
        if k not in (
            "NEXUS_DB_RUNTIME_URL",
            "NEXUS_DB_MAINTENANCE_URL",
            "NEXUS_DB_MIGRATION_URL",
            "NEXUS_DB_TEST_ADMIN_URL",
            "PGHOST",
            "PGHOSTADDR",
            "PGPORT",
            "PGDATABASE",
            "PGSERVICE",
            "PGSERVICEFILE",
            "PGSYSCONFDIR",
            "PGPASSFILE",
            "PGOPTIONS",
        )
    }
    scrubbed_env["NEXUS_ALLOW_DESTRUCTIVE_TEST_DB"] = "1"
    scrubbed_env["NEXUS_DB_TEST_URL"] = test_url
    scrubbed_env["NEXUS_DB_TEST_MAINT_URL"] = maint_url
    return _run_pytest_files(files, cwd=cwd, env=scrubbed_env)


def _run_pytest_files(files: Sequence[str], *, cwd: Path, env: Mapping[str, str]) -> Tuple[bool, str]:
    for rel_path in files:
        if not (cwd / rel_path).is_file():
            raise FileNotFoundError(f"Registered acceptance test target missing: {rel_path}")
    cmd = [sys.executable, "-m", "pytest", *files, "-q", "--tb=short"]
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        env=dict(env),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    combined = redact_secret_text((proc.stdout or "") + "\n" + (proc.stderr or ""), env.values())
    tail = "\n".join(line for line in combined.splitlines() if line.strip())[-1200:]
    return proc.returncode == 0, tail


def _exec_redis_check(env: Mapping[str, str]) -> Tuple[bool, str]:
    import time
    from src.core.auth import RedisJTIRevocationStore

    test_url = assert_isolated_test_redis_url(
        env.get("NEXUS_REDIS_TEST_URL", ""),
        label="NEXUS_REDIS_TEST_URL",
        env=env,
        require_destructive_opt_in=True,
    )
    store = RedisJTIRevocationStore(redis_url=test_url)
    # Verify scratch marker on target Redis BEFORE any write or FLUSH
    assert_scratch_redis_marker_on_client(store._client)
    if not store.health_check():
        return False, "Redis PING health check failed."

    probe_jti = "stage3k-nonexistent-jti-probe"
    revoked_before = store.is_revoked(probe_jti)
    if revoked_before is not False:
        return False, f"Unexpected pre-write state for probe JTI (revoked={revoked_before})."

    write_jti = f"stage3k-scratch-write-{int(time.time() * 1000)}"
    store.revoke_jti(write_jti, expires_at=time.time() + 60.0)
    revoked_after = store.is_revoked(write_jti)
    store._client.delete(store._key(write_jti))
    return (
        revoked_before is False and revoked_after is True,
        f"Scratch Redis connectivity, marker, PING, and JTI write/read verified (probe_revoked={revoked_before}, write_revoked={revoked_after}).",
    )


def _exec_redis_readonly_check(env: Mapping[str, str]) -> Tuple[bool, str]:
    from src.core.auth import RedisJTIRevocationStore

    raw_url = (env.get("NEXUS_REDIS_URL") or "").strip()
    parse_redis_target(raw_url, label="NEXUS_REDIS_URL")
    store = RedisJTIRevocationStore(redis_url=raw_url)
    # Strictly non-mutating read-only check (PING + EXISTS on nonexistent JTI)
    if not store.health_check():
        return False, "Read-only Redis PING health check failed."
    revoked = store.is_revoked("stage3k-nonexistent-jti-probe")
    return (revoked is False), f"Read-only Redis JTI store connectivity verified (probe_revoked={revoked})."


def _exec_oci_kms_check(env: Mapping[str, str]) -> Tuple[bool, str]:
    from src.core.config_recovery import OCIVaultSecretProvider
    from src.core.kms import OCIVaultKMSProvider

    kms = OCIVaultKMSProvider()
    kms_ok = kms.health_check()
    secrets_prov = OCIVaultSecretProvider()
    vault_status, vault_detail = secrets_prov.check_vault_access(env["NEXUS_OCI_VAULT_ID"])
    ok = bool(kms_ok) and vault_status.value == "READY"
    return ok, redact_secret_text(f"kms_health={kms_ok}, vault={vault_status.value} ({vault_detail})")


def _exec_oidc_check(env: Mapping[str, str]) -> Tuple[bool, str]:
    from src.core.auth import build_oidc_authenticator_from_env

    auth = build_oidc_authenticator_from_env(env=env)
    if auth is None:
        return False, "OIDC authenticator could not be built."
    # Verify JWKS endpoint reachability without minting/forging tokens
    if not auth.jwks_resolver.health_check():
        return False, "OIDC JWKS endpoint unreachable or returned no usable signing keys."
    key_count = len(getattr(auth.jwks_resolver, "_keys_by_kid", {}) or {})
    return key_count > 0, f"OIDC JWKS endpoint reachable ({key_count} signing key(s))."


def _resolve_git_commit(root: Path) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if proc.returncode == 0:
            commit = (proc.stdout or "").strip()
            return commit or None
    except Exception:
        pass
    return None


def _exec_model_manager_check(env: Mapping[str, str]) -> Tuple[bool, str]:
    from src.core.kms import OCIVaultKMSProvider
    from src.core.model_persistence import ModelPersistence

    kms = OCIVaultKMSProvider()
    repo = ModelPersistence(env["NEXUS_DB_RUNTIME_URL"], kms_provider=kms)
    try:
        cred = repo.get_central_openrouter_credential(
            requesting_tenant_id="__nexus_central__",
            reason="stage3k_acceptance_check",
        )
        if not cred:
            return False, "Encrypted __nexus_central__ openrouter credential not found in PostgreSQL."
        return True, "Encrypted __nexus_central__ openrouter credential resolved via OCI KMS (value redacted)."
    finally:
        if hasattr(repo, "close"):
            repo.close()


def _exec_media_provider_smoke(env: Mapping[str, str]) -> Tuple[bool, str]:
    # Lightweight non-telephony check: validate adapter construction without making paid calls unless explicit
    checked: List[str] = []
    if _has_real_env(env, "DEEPGRAM_API_KEY"):
        from src.speech.deepgram_stt import DeepgramSTT
        DeepgramSTT().to_livekit_stt()
        checked.append("deepgram_stt")
    if _has_real_env(env, "CARTESIA_API_KEY"):
        from src.speech.cartesia_tts import CartesiaTTS
        CartesiaTTS().to_livekit_tts()
        checked.append("cartesia_tts")
    if _has_real_env(env, "ELEVENLABS_API_KEY"):
        from src.speech.elevenlabs_tts import ElevenLabsTTS
        ElevenLabsTTS().to_livekit_tts()
        checked.append("elevenlabs_tts")
    if _has_real_env(env, "OPENROUTER_API_KEY"):
        checked.append("openrouter_key_present")
    if _has_real_env(env, "OPENAI_API_KEY"):
        checked.append("openai_key_present")
    return bool(checked), f"Provider adapter readiness verified: {', '.join(checked)}"


def _livekit_group_checks(env: Mapping[str, str], *, ok: bool, output: str) -> Dict[str, str]:
    real_audio_enabled = (env.get("NEXUS_ACCEPTANCE_REAL_AUDIO") or "").strip() == "1"
    has_skipped = bool(re.search(r"\b\d+\s+skipped\b", output or ""))
    mock_status = AcceptanceStatus.PASS.value if ok else AcceptanceStatus.FAIL.value
    if not real_audio_enabled or has_skipped:
        audible_status = AcceptanceStatus.NOT_RUN.value
    else:
        audible_status = AcceptanceStatus.PASS.value if ok else AcceptanceStatus.FAIL.value
    return {
        "livekit_mock_mode": mock_status,
        "livekit_audible_audio": audible_status,
    }


def run_acceptance_harness(
    *,
    groups: Optional[Sequence[str]] = None,
    env: Optional[Mapping[str, str]] = None,
    allow_paid_provider_calls: bool = False,
    redis_mode: str = "scratch",
    dry_run: bool = False,
    prerequisites_only: bool = False,
    project_root: Optional[Path] = None,
    executors: Optional[Mapping[str, Callable[[Mapping[str, str]], Tuple[bool, str]]]] = None,
) -> Dict[str, Any]:
    """
    Runs prerequisite checks for each requested acceptance group and executes only
    those groups whose external prerequisites are satisfied.
    """
    if redis_mode not in ("scratch", "readonly"):
        raise ValueError(f"Invalid redis_mode '{redis_mode}'. Allowed: scratch, readonly")
    source_env = env if env is not None else os.environ
    selected = list(groups) if groups else list(ALL_ACCEPTANCE_GROUPS)
    for g in selected:
        if g not in ALL_ACCEPTANCE_GROUPS:
            raise ValueError(f"Unknown acceptance group '{g}'. Allowed: {', '.join(ALL_ACCEPTANCE_GROUPS)}")

    root = project_root or Path(__file__).resolve().parents[2]
    custom_exec = dict(executors or {})

    results: List[GroupResult] = []
    for group in ALL_ACCEPTANCE_GROUPS:
        if group not in selected:
            results.append(
                GroupResult(
                    group=group,
                    status=AcceptanceStatus.NOT_RUN,
                    prerequisites=[],
                    reused_targets=[],
                    detail="Not selected.",
                )
            )
            continue

        cost_warning: Optional[str] = None
        if group == "postgres":
            prereqs = check_postgres_prereqs(source_env)
            targets = list(POSTGRES_TEST_FILES)
            runner = custom_exec.get(group) or (lambda e: _run_postgres_acceptance(POSTGRES_TEST_FILES, cwd=root, env=e))
        elif group == "redis":
            if redis_mode == "readonly":
                prereqs = check_redis_readonly_prereqs(source_env)
                targets = ["src.core.auth.RedisJTIRevocationStore (readonly)"]
                runner = custom_exec.get(group) or _exec_redis_readonly_check
            else:
                prereqs = check_redis_prereqs(source_env)
                targets = ["src.core.auth.RedisJTIRevocationStore"]
                runner = custom_exec.get(group) or _exec_redis_check
        elif group == "oci-kms":
            prereqs = check_oci_kms_prereqs(source_env)
            targets = ["src.core.kms.OCIVaultKMSProvider", "src.core.config_recovery.OCIVaultSecretProvider"]
            runner = custom_exec.get(group) or _exec_oci_kms_check
        elif group == "oidc":
            prereqs = check_oidc_prereqs(source_env)
            targets = ["src.core.auth.build_oidc_authenticator_from_env"]
            runner = custom_exec.get(group) or _exec_oidc_check
        elif group == "model-manager":
            prereqs = check_model_manager_prereqs(source_env)
            targets = ["src.core.model_persistence.ModelPersistence.get_central_openrouter_credential"]
            runner = custom_exec.get(group) or _exec_model_manager_check
        elif group == "livekit":
            prereqs = check_livekit_prereqs(source_env)
            targets = [LIVEKIT_SFU_TEST_FILE]
            runner = custom_exec.get(group) or (lambda e: _run_pytest_files([LIVEKIT_SFU_TEST_FILE], cwd=root, env=e))
        else:  # media-providers
            prereqs = check_media_providers_prereqs(source_env, allow_paid_provider_calls=allow_paid_provider_calls)
            targets = ["src.speech.deepgram_stt", "src.speech.cartesia_tts", "src.speech.elevenlabs_tts"]
            cost_warning = "Paid provider smoke checks may incur usage charges if live endpoints are invoked."
            runner = custom_exec.get(group) or _exec_media_provider_smoke

        prereq_dicts = [{"name": p.name, "satisfied": p.satisfied, "detail": redact_secret_text(p.detail, source_env.values())} for p in prereqs]
        missing = [p.name for p in prereqs if not p.satisfied]

        if missing:
            results.append(
                GroupResult(
                    group=group,
                    status=AcceptanceStatus.BLOCKED,
                    prerequisites=prereq_dicts,
                    reused_targets=targets,
                    detail=f"Blocked on missing prerequisites: {', '.join(missing)}",
                    cost_warning=cost_warning,
                )
            )
            continue

        if dry_run or prerequisites_only:
            mode_label = "--prerequisites-only" if prerequisites_only else "--dry-run"
            results.append(
                GroupResult(
                    group=group,
                    status=AcceptanceStatus.NOT_RUN,
                    prerequisites=prereq_dicts,
                    reused_targets=targets,
                    detail=f"Prerequisites satisfied; skipped execution due to {mode_label}.",
                    cost_warning=cost_warning,
                )
            )
            continue

        try:
            ok, out = runner(source_env)
            safe_out = redact_secret_text(out, source_env.values())
            group_checks = (
                _livekit_group_checks(source_env, ok=ok, output=safe_out)
                if group == "livekit"
                else None
            )
            results.append(
                GroupResult(
                    group=group,
                    status=AcceptanceStatus.PASS if ok else AcceptanceStatus.FAIL,
                    prerequisites=prereq_dicts,
                    reused_targets=targets,
                    detail="Acceptance checks passed." if ok else "Acceptance checks failed.",
                    cost_warning=cost_warning,
                    output_summary=safe_out,
                    checks=group_checks,
                )
            )
        except Exception as exc:
            safe_err = redact_secret_text(f"{type(exc).__name__}: {exc}", source_env.values())
            results.append(
                GroupResult(
                    group=group,
                    status=AcceptanceStatus.FAIL,
                    prerequisites=prereq_dicts,
                    reused_targets=targets,
                    detail=f"Acceptance check raised exception: {safe_err}",
                    cost_warning=cost_warning,
                    checks=(
                        {"livekit_mock_mode": AcceptanceStatus.FAIL.value, "livekit_audible_audio": AcceptanceStatus.NOT_RUN.value}
                        if group == "livekit"
                        else None
                    ),
                )
            )

    counts = {st.value: sum(1 for r in results if r.status == st) for st in AcceptanceStatus}
    selected_statuses = [r.status for r in results if r.group in selected]
    if counts[AcceptanceStatus.FAIL.value] > 0:
        exit_code = 1
    elif any(st in (AcceptanceStatus.BLOCKED, AcceptanceStatus.NOT_RUN) for st in selected_statuses):
        exit_code = 2
    else:
        exit_code = 0

    raw_env_name = (source_env.get("NEXUS_ENV") or "unset").strip() or "unset"
    safe_env_name = redact_secret_text(raw_env_name, source_env.values())

    return {
        "exit_code": exit_code,
        "counts": counts,
        "metadata": {
            "generated_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "python_version": platform.python_version(),
            "git_commit": _resolve_git_commit(root),
            "environment": safe_env_name,
        },
        "groups": [
            {
                "group": r.group,
                "status": r.status.value,
                "prerequisites": r.prerequisites,
                "reused_targets": r.reused_targets,
                "detail": r.detail,
                "cost_warning": r.cost_warning,
                "output_summary": r.output_summary,
                **({"checks": r.checks} if r.checks is not None else {}),
            }
            for r in results
        ],
    }


class _HarnessArgParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(message)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _HarnessArgParser(description="Nexus Stage 3K Gated External Acceptance Harness")
    parser.add_argument(
        "--group",
        dest="groups",
        action="append",
        choices=ALL_ACCEPTANCE_GROUPS,
        help="Acceptance group to run (repeatable; defaults to all groups).",
    )
    parser.add_argument(
        "--allow-paid-provider-calls",
        action="store_true",
        help="Explicit opt-in for media-providers group (may incur provider charges).",
    )
    parser.add_argument(
        "--redis-mode",
        choices=("scratch", "readonly"),
        default="scratch",
        help="Redis acceptance mode: 'scratch' (isolated loopback:16379 with marker + write) or 'readonly' (non-mutating PING/EXISTS against NEXUS_REDIS_URL).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check prerequisites only without executing live acceptance tests.",
    )
    parser.add_argument(
        "--prerequisites-only",
        action="store_true",
        help="Evaluate prerequisites only without running live acceptance tests.",
    )
    parser.add_argument("--json", action="store_true", help="Output JSON report.")
    try:
        args = parser.parse_args(argv)
        report = run_acceptance_harness(
            groups=args.groups,
            allow_paid_provider_calls=args.allow_paid_provider_calls,
            redis_mode=args.redis_mode,
            dry_run=args.dry_run,
            prerequisites_only=args.prerequisites_only,
        )
    except ValueError as exc:
        err_msg = redact_secret_text(str(exc))
        print(json.dumps({"exit_code": 3, "error": err_msg}) if (argv and "--json" in argv) else f"Harness configuration error: {err_msg}", file=sys.stderr)
        return 3

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"Nexus External Acceptance Harness (exit_code={report['exit_code']}, counts={report['counts']})")
        for g in report["groups"]:
            print(f"  [{g['status']:7s}] {g['group']}: {g['detail']}")
    return int(report["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())

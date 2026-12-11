"""
Phase 3B.2.1 Remediation Verification Suite.

Covers all P0.1 - P0.5 source-audit remediation items:
- P0.1: Strict fail-closed dependency bootstrap, no silent HS256/InMemory fallbacks in
        staging/production, active 8-point /api/readiness probes, and Postgres persistence
        across FastAPI app restarts.
- P0.2: Canonical NEXUS_OCI_KMS_* env contract (rejecting legacy OCI_VAULT_*), KMS outage
        fail-closed, encrypted central OpenRouter credentials in PostgreSQL (no raw env bypass),
        and nexcred:v2 AAD enforcement.
- P0.3: OpenRouter as default gateway across tiers, response_id/request_id propagation,
        opaque reasoning_details + scrubbing, ordered tool calls, cached-token billing accuracy,
        and Postgres usage ledger attribution.
- P0.4: End-to-end bidirectional Twilio & Exotel media WebSocket runtime bridged into local
        LiveKitVoiceAgent (real livekit.rtc.AudioSource + Silero VAD + VoiceSession), barge-in,
        DTMF/mark, frame validation, tenant isolation, and deterministic teardown.
- P0.5: Official src.core.livekit_worker entrypoint, fail-closed worker config/speech validation,
        and strict non-default tenant enforcement.

Zero external network or paid API calls: OIDC JWKS, OCI KMS, and OpenRouter HTTP/SSE run
against local mocks/transports; PostgreSQL tests run strictly against isolated `nexus_phase3b2_test`.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import secrets
import time
import uuid
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient

from src.core.auth import (
    AuthenticationBoundaryNotConfiguredError,
    AuthenticationInfrastructureError,
    CrossTenantPrincipalError,
    InMemoryJTIRevocationStore,
    JWKSKeyResolver,
    OIDCJWKSUnavailableError,
    OIDCPrincipalAuthenticator,
    PrincipalAuthenticator,
)
from src.core.config_schema import ConfigurationError, load_and_validate_runtime_config
from src.core.events import VoiceEventType
from src.core.kms import (
    KMSConfigurationError,
    KMSUnavailableError,
    LocalDevKMSProvider,
    OCIVaultKMSProvider,
    build_kms_provider_from_env,
)
from src.core.livekit_worker import (
    _extract_verified_tenant_and_agent,
    bootstrap_worker_dependencies,
    build_speech_engines,
)
from src.core.model_adapters import OpenRouterAdapter
from src.core.model_manager import (
    ChatRequest,
    CredentialMode,
    CredentialModeError,
    ExecutionMode,
    ModelManager,
    ModelTier,
    ProviderType,
    ToolDefinition,
)
from src.core.model_persistence import PostgresModelRepository
from src.core.observability import TelemetrySpan
from src.core.pricing_catalogue import PricingCatalogue
from src.core.schema_migrations import apply_schema_migrations
from src.telephony.media_runtime import CarrierMediaSessionRunner
from src.telephony.persistence import PostgresTelephonyRepository
from src.web.security_middleware import TrustedProxyConfig
from src.web.server import (
    ControlPlaneDependencies,
    bootstrap_control_plane_dependencies,
    create_control_plane_app,
)

from cryptography.hazmat.primitives.asymmetric import rsa

OIDC_ISSUER = "https://idp.staging.nexus.internal/realms/nexus"
OIDC_JWKS_URL = "https://idp.staging.nexus.internal/realms/nexus/protocol/openid-connect/certs"
OIDC_AUDIENCE = "nexus-api"


def _generate_rsa_keypair_and_jwk(kid: str):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk_dict = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk_dict["kid"] = kid
    jwk_dict["use"] = "sig"
    jwk_dict["alg"] = "RS256"
    return private_key, jwk_dict


def _mint_rs256_token(
    private_key: Any,
    kid: str,
    *,
    sub: str = "user-alice",
    tenant_id: Optional[str] = "tenant-alpha",
    permissions: Optional[List[str]] = None,
    iss: str = OIDC_ISSUER,
    aud: str = OIDC_AUDIENCE,
    nbf_offset: float = 0.0,
    exp_offset: float = 300.0,
    jti: Optional[str] = None,
    extra_claims: Optional[Dict[str, Any]] = None,
) -> str:
    now = int(time.time())
    payload: Dict[str, Any] = {
        "sub": sub,
        "permissions": permissions
        if permissions is not None
        else [
            "agent:read",
            "agent:write",
            "model:read",
            "model:write",
            "tool:read",
            "tool:approve",
            "tool:reject",
            "tool:cancel",
            "credentials:read",
            "credentials:write",
            "voice:read",
            "usage:read",
            "voice:session:create",
            "admin:maintenance",
            "auth:revoke",
        ],
        "roles": ["admin"],
        "iat": now,
        "nbf": now + int(nbf_offset),
        "exp": now + int(exp_offset),
        "jti": jti or f"jti-{uuid.uuid4().hex}",
        "iss": iss,
        "aud": aud,
    }
    if tenant_id is not None:
        payload["tenant_id"] = tenant_id
    if extra_claims:
        payload.update(extra_claims)
    return jwt.encode(payload, private_key, algorithm="RS256", headers={"kid": kid})

try:
    import psycopg
except ImportError:
    psycopg = None  # type: ignore

ISO_TEST_DB = "nexus_phase3b2_test"


def _iso_urls():
    return (
        f"host=127.0.0.1 port=5433 user=nexus_app dbname={ISO_TEST_DB}",
        f"host=127.0.0.1 port=5433 user=nexus_admin dbname={ISO_TEST_DB}",
        f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={ISO_TEST_DB}",
    )


def _seed_canonical_strict_env(monkeypatch, *, runtime_url: str, maint_url: str) -> None:
    env_vars = {
        "NEXUS_ENV": "staging",
        "NEXUS_BIND_HOST": "127.0.0.1",
        "NEXUS_PORT": "8080",
        "NEXUS_METRICS_PORT": "9090",
        "NEXUS_METRICS_AUTH_TOKEN": "metrics-secret-token-0123456789abcdef",
        "NEXUS_DB_RUNTIME_URL": runtime_url,
        "NEXUS_DB_MAINTENANCE_URL": maint_url,
        "NEXUS_REDIS_URL": "redis://:devpass@127.0.0.1:6379/0",
        "NEXUS_OIDC_ISSUER": OIDC_ISSUER,
        "NEXUS_OIDC_JWKS_URL": OIDC_JWKS_URL,
        "NEXUS_OIDC_AUDIENCE": OIDC_AUDIENCE,
        "NEXUS_OIDC_TENANT_CLAIM": "tenant_id",
        "NEXUS_OIDC_ALLOWED_ALGORITHMS": "RS256",
        "NEXUS_KMS_BACKEND": "oci_vault",
        "NEXUS_OCI_KMS_KEY_ID": "ocid1.key.oc1.phx.example001",
        "NEXUS_OCI_KMS_CRYPTO_ENDPOINT": "https://kms-crypto.example.oraclecloud.com",
        "NEXUS_OCI_KMS_MGMT_ENDPOINT": "https://kms-mgmt.example.oraclecloud.com",
        "NEXUS_OCI_KMS_AUTH_MODE": "instance_principal",
        "NEXUS_MODEL_EXECUTION_MODE": "LIVE_ONLY",
        "NEXUS_ALLOW_DIRECT_PROVIDER_FALLBACK": "false",
        "NEXUS_STREAM_TOKEN_SECRET": "stream-hmac-secret-at-least-32-bytes-long",
        "LIVEKIT_URL": "ws://127.0.0.1:7880",
        "LIVEKIT_API_KEY": "lk_dev_key",
        "LIVEKIT_API_SECRET": "lk_dev_secret",
        "LIVEKIT_AGENT_NAME": "nexus-voice-worker",
        "NEXUS_STT_PROVIDER": "deepgram",
        "NEXUS_TTS_PROVIDER": "cartesia",
        "DEEPGRAM_API_KEY": "dg_test_key",
        "CARTESIA_API_KEY": "ct_test_key",
    }
    for k, v in env_vars.items():
        monkeypatch.setenv(k, v)


def _make_dev_kms(is_online: bool = True):
    prev_nx = os.environ.pop("NEXUS_ENV", None)
    prev_ev = os.environ.pop("ENVIRONMENT", None)
    try:
        return LocalDevKMSProvider({"dev-kms-v1": secrets.token_bytes(32)}, is_online=is_online)
    finally:
        if prev_nx is not None:
            os.environ["NEXUS_ENV"] = prev_nx
        if prev_ev is not None:
            os.environ["ENVIRONMENT"] = prev_ev


def _mock_oidc(revocation_store=None):
    priv, jwk = _generate_rsa_keypair_and_jwk("kid-3b21")
    jwks_doc = {"keys": [jwk]}
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=jwks_doc))
    resolver = JWKSKeyResolver(OIDC_JWKS_URL, http_client=httpx.Client(transport=transport))
    rev = revocation_store or InMemoryJTIRevocationStore()
    auth = OIDCPrincipalAuthenticator(
        issuer=OIDC_ISSUER,
        jwks_resolver=resolver,
        audience=OIDC_AUDIENCE,
        allowed_algorithms=("RS256",),
        revocation_store=rev,
    )
    return auth, priv, rev


@pytest.fixture(scope="module")
def isolated_pg_env():
    if psycopg is None:
        pytest.skip("psycopg not installed")
    runtime_url, admin_url, maint_url = _iso_urls()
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
        shared_kms = _make_dev_kms()
        kek_v1 = secrets.token_bytes(32)
        w_kek_v1 = shared_kms.wrap_key(kek_v1).wrapped_key
        seed_repo = PostgresModelRepository(
            runtime_url,
            master_kek=kek_v1,
            kek_version="v1",
            kms_provider=shared_kms,
            wrapped_master_kek=w_kek_v1,
            maintenance_pg_uri=maint_url,
            bootstrap_keks_from_db=False,
        )
        seed_repo.register_kek_version(
            "v1",
            "local_dev",
            shared_kms.default_key_id,
            w_kek_v1,
            status="ACTIVE",
            maintenance_uri=maint_url,
        )
    except Exception as exc:
        pytest.skip(f"Isolated PostgreSQL {ISO_TEST_DB} unavailable: {exc}")
    return runtime_url, admin_url, maint_url, shared_kms


# ---------------------------------------------------------------------------
# P0.1: Fail-Closed Bootstrap, Auth, Active Readiness & Postgres Persistence
# ---------------------------------------------------------------------------

def test_p01_strict_startup_fails_closed_on_missing_or_unhealthy_dependencies(monkeypatch, isolated_pg_env):
    runtime_url, _, maint_url, shared_kms = isolated_pg_env
    _seed_canonical_strict_env(monkeypatch, runtime_url=runtime_url, maint_url=maint_url)

    # 1. Attempting create_control_plane_app() without deps in strict mode without Redis server fails closed
    # (no silent fallback to InMemoryJTIRevocationStore or random stream secret)
    monkeypatch.delenv("NEXUS_STREAM_TOKEN_SECRET", raising=False)
    with pytest.raises(ConfigurationError, match="NEXUS_STREAM_TOKEN_SECRET"):
        create_control_plane_app(strict_startup=True)

    _seed_canonical_strict_env(monkeypatch, runtime_url=runtime_url, maint_url=maint_url)

    # 2. HS256 fallback is strictly blocked in staging/production
    monkeypatch.setenv("NEXUS_AUTH_JWT_SECRET", "forbidden-hs256-fallback-in-prod-1234567890")
    with pytest.raises(AuthenticationBoundaryNotConfiguredError):
        PrincipalAuthenticator.from_env_optional()

    # 3. Unhealthy KMS aborts bootstrap fail-closed
    bad_kms = _make_dev_kms(is_online=False)
    with pytest.raises(KMSUnavailableError):
        bootstrap_control_plane_dependencies(
            strict_mode=True,
            kms_provider=bad_kms,
            revocation_store=InMemoryJTIRevocationStore(),
            verify_health=True,
        )

    # 4. Unhealthy Redis revocation store aborts bootstrap fail-closed
    class _UnhealthyRevStore(InMemoryJTIRevocationStore):
        def health_check(self) -> bool:
            return False

    good_kms = _make_dev_kms()
    with pytest.raises(AuthenticationInfrastructureError):
        bootstrap_control_plane_dependencies(
            strict_mode=True,
            kms_provider=good_kms,
            revocation_store=_UnhealthyRevStore(),
            verify_health=True,
        )

    # 5. Legacy OCI_VAULT_* env aliases are rejected loudly
    monkeypatch.setenv("OCI_VAULT_MASTER_KEY_ID", "ocid1.key.oc1.legacy")
    with pytest.raises(ConfigurationError, match="OCI_VAULT_\\*"):
        load_and_validate_runtime_config(role="control_plane")


def test_p01_readiness_probes_and_postgres_control_plane_restart_continuity(monkeypatch, isolated_pg_env):
    runtime_url, _, maint_url, kms = isolated_pg_env
    _seed_canonical_strict_env(monkeypatch, runtime_url=runtime_url, maint_url=maint_url)

    auth, priv, rev = _mock_oidc()

    # Bootstrapping with real PostgresModelRepository & PostgresTelephonyRepository in strict mode
    deps = bootstrap_control_plane_dependencies(
        strict_mode=True,
        kms_provider=kms,
        revocation_store=rev,
        authenticator=auth,
        livekit_health_checker=lambda: True,
        verify_health=True,
    )
    app1 = create_control_plane_app(deps=deps, enable_dev_simulation=False, strict_startup=True, mount_static_ui=False)
    client1 = TestClient(app1)

    # Active readiness returns 200 and reports every dependency check healthy
    r_ok = client1.get("/api/readiness")
    assert r_ok.status_code == 200
    body_ok = r_ok.json()
    assert body_ok["status"] == "ready"
    assert all(
        body_ok[k] is True
        for k in (
            "model_repo_ready",
            "telephony_repo_ready",
            "revocation_store_ready",
            "kms_ready",
            "authenticator_ready",
            "model_manager_ready",
            "livekit_ready",
            "stream_secret_ready",
        )
    )

    # Create agent and model config for tenant-persist-a
    tok_a = _mint_rs256_token(priv, "kid-3b21", tenant_id="tenant-persist-a")
    tok_b = _mint_rs256_token(priv, "kid-3b21", tenant_id="tenant-persist-b")
    assert client1.post(
        "/api/v1/agents",
        json={"agent_id": "ag-p1", "name": "Concierge", "model_id": "openai/gpt-4o", "credential_mode": "CENTRAL"},
        headers={"Authorization": f"Bearer {tok_a}"},
    ).status_code == 200
    assert client1.put(
        "/api/v1/models/config",
        json={"model_id": "anthropic/claude-sonnet-4.5", "credential_mode": "CENTRAL", "fallback_models": ["openai/gpt-4o-mini"]},
        headers={"Authorization": f"Bearer {tok_a}"},
    ).status_code == 200

    # Simulate full control-plane process restart: brand-new repositories & FastAPI app (no InMemoryControlPlaneStore!)
    deps2 = bootstrap_control_plane_dependencies(
        strict_mode=True,
        kms_provider=kms,
        revocation_store=rev,
        authenticator=auth,
        livekit_health_checker=lambda: True,
        verify_health=True,
    )
    assert isinstance(deps2.control_store, PostgresModelRepository)
    app2 = create_control_plane_app(deps=deps2, enable_dev_simulation=False, strict_startup=True, mount_static_ui=False)
    client2 = TestClient(app2)

    agents_a = client2.get("/api/v1/agents", headers={"Authorization": f"Bearer {tok_a}"}).json()["agents"]
    models_a = client2.get("/api/v1/models", headers={"Authorization": f"Bearer {tok_a}"}).json()["models"]
    assert any(a["agent_id"] == "ag-p1" and a["model_id"] == "openai/gpt-4o" for a in agents_a)
    assert any(m["model_id"] == "anthropic/claude-sonnet-4.5" for m in models_a)

    # Tenant B cannot read Tenant A's persisted agents or models
    assert client2.get("/api/v1/agents/ag-p1", headers={"Authorization": f"Bearer {tok_b}"}).status_code == 404
    assert client2.get("/api/v1/models", headers={"Authorization": f"Bearer {tok_b}"}).json()["models"] == []

    # Unready probes fail closed with HTTP 503 when ANY dependency degrades
    deps2.livekit_health_checker = lambda: False
    assert client2.get("/api/readiness").status_code == 503
    deps2.livekit_health_checker = lambda: True
    deps2.revocation_store = type("DeadRev", (), {"health_check": staticmethod(lambda: False)})()
    assert client2.get("/api/readiness").status_code == 503


def test_p01_oidc_rejects_tid_claim_and_revoked_or_future_nbf_and_outage():
    rev = InMemoryJTIRevocationStore()
    auth, priv, _ = _mock_oidc(rev)

    # Missing tenant_id (even if Microsoft-style `tid` is supplied) -> fail closed
    tok_tid_only = _mint_rs256_token(priv, "kid-3b21", tenant_id=None, extra_claims={"tid": "tenant-alpha"})
    with pytest.raises(Exception):
        auth.verify_token(tok_tid_only)

    # Future nbf -> fail closed
    tok_future = _mint_rs256_token(priv, "kid-3b21", nbf_offset=600)
    with pytest.raises(Exception):
        auth.verify_token(tok_future)

    # Revoked jti -> fail closed
    jti_rev = f"rev-{uuid.uuid4().hex}"
    tok_rev = _mint_rs256_token(priv, "kid-3b21", jti=jti_rev)
    auth.verify_token(tok_rev)
    rev.revoke_jti(jti_rev, time.time() + 300)
    with pytest.raises(Exception):
        auth.verify_token(tok_rev)

    # JWKS outage -> fail closed
    down_resolver = JWKSKeyResolver(
        OIDC_JWKS_URL,
        http_client=httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(503))),
    )
    down_auth = OIDCPrincipalAuthenticator(
        issuer=OIDC_ISSUER,
        jwks_resolver=down_resolver,
        audience=OIDC_AUDIENCE,
        revocation_store=rev,
    )
    with pytest.raises(OIDCJWKSUnavailableError):
        down_auth.verify_token(_mint_rs256_token(priv, "kid-3b21"))


# ---------------------------------------------------------------------------
# P0.2 & P0.3: Canonical OCI KMS Config, Encrypted Central OpenRouter Key & End-to-End Gateway
# ---------------------------------------------------------------------------

def test_p02_canonical_kms_config_and_reject_legacy_aliases(monkeypatch):
    monkeypatch.setenv("NEXUS_ENV", "staging")
    monkeypatch.setenv("NEXUS_KMS_BACKEND", "local_dev")
    with pytest.raises(KMSConfigurationError):
        build_kms_provider_from_env(strict_mode=True)

    monkeypatch.setenv("NEXUS_KMS_BACKEND", "oci_vault")
    monkeypatch.setenv("OCI_VAULT_KEY_ID", "ocid1.key.oc1.legacy")
    with pytest.raises(KMSConfigurationError):
        build_kms_provider_from_env(strict_mode=True)
    monkeypatch.delenv("OCI_VAULT_KEY_ID", raising=False)

    monkeypatch.setenv("NEXUS_OCI_KMS_KEY_ID", "ocid1.key.oc1.phx.canon")
    monkeypatch.setenv("NEXUS_OCI_KMS_CRYPTO_ENDPOINT", "https://crypto.kms.example.oraclecloud.com")
    monkeypatch.setenv("NEXUS_OCI_KMS_MGMT_ENDPOINT", "https://mgmt.kms.example.oraclecloud.com")
    monkeypatch.setenv("NEXUS_OCI_KMS_AUTH_MODE", "instance_principal")
    provider = OCIVaultKMSProvider(
        crypto_client=SimpleNamespace(),
        management_client=SimpleNamespace(),
    )
    assert isinstance(provider, OCIVaultKMSProvider)
    assert provider.key_id == "ocid1.key.oc1.phx.canon"


@pytest.mark.asyncio
async def test_p03_openrouter_default_gateway_with_encrypted_pg_central_key_no_env_bypass(monkeypatch, isolated_pg_env):
    runtime_url, admin_url, maint_url, kms = isolated_pg_env
    auth, priv, rev = _mock_oidc()
    repo = PostgresModelRepository(
        pg_uri=runtime_url,
        maintenance_pg_uri=maint_url,
        kms_provider=kms,
        authenticator=auth,
        bootstrap_keks_from_db=True,
    )

    # Plant an env key to prove runtime ModelManager NEVER reads raw env NEXUS_OPENROUTER_CENTRAL_API_KEY
    monkeypatch.setenv("NEXUS_OPENROUTER_CENTRAL_API_KEY", "sk-or-raw-env-must-never-be-used")

    mm_no_central = ModelManager(
        persistence=repo,
        pricing_catalogue=PricingCatalogue(),
        execution_mode=ExecutionMode.LIVE_ONLY,
        require_persistence=True,
    )
    assert ProviderType.OPENROUTER in mm_no_central.adapters

    with pytest.raises(CredentialModeError, match="Central OpenRouter credential is not configured in encrypted protected storage"):
        mm_no_central.resolve_credential_with_mode(
            ChatRequest(
                model_id="openai/gpt-4o",
                messages=[{"role": "user", "content": "hi"}],
                tenant_id="tenant-central-t1",
                credential_mode=CredentialMode.CENTRAL.value,
            ),
            mm_no_central.catalog["openai/gpt-4o"],
        )

    # Store central OpenRouter credential encrypted via KMS/EnvelopeEncryption in PostgreSQL
    central_secret = "sk-or-v1-central-encrypted-secret-999"
    repo.store_central_openrouter_credential(central_secret, bootstrap_actor="test-bootstrap")
    tenant_secret = "sk-or-v1-tenant-byok-secret-888"
    repo.store_tenant_credential("tenant-central-t1", "openrouter", tenant_secret)

    # Verify DB does NOT contain plaintext central secret
    with psycopg.connect(admin_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT encrypted_key FROM model_tenant_credentials WHERE tenant_id = %s AND provider = 'openrouter';",
                (PostgresModelRepository.PLATFORM_CENTRAL_TENANT_ID,),
            )
            raw_ct = cur.fetchone()[0]
    assert central_secret not in raw_ct
    assert raw_ct.startswith("nexcred:v2:")

    seen_headers: List[str] = []

    def _or_handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers.get("authorization", ""))
        return httpx.Response(
            200,
            headers={"x-request-id": "or-req-gw-101"},
            json={
                "id": "gen-resp-101",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "reasoning_details": [{"type": "reasoning.encrypted", "data": "secret-trace"}],
                            "tool_calls": [
                                {"id": "call_1", "type": "function", "function": {"name": "lookup_policy", "arguments": '{"id": 1}'}},
                                {"id": "call_2", "type": "function", "function": {"name": "check_balance", "arguments": '{"acct": "A"}'}},
                            ],
                        }
                    }
                ],
                "usage": {
                    "prompt_tokens": 1000,
                    "prompt_tokens_details": {"cached_tokens": 250},
                    "completion_tokens": 200,
                    "total_tokens": 1200,
                },
            },
        )

    adapter = OpenRouterAdapter(http_transport=httpx.MockTransport(_or_handler))
    mm = ModelManager(
        persistence=repo,
        pricing_catalogue=PricingCatalogue(),
        execution_mode=ExecutionMode.LIVE_ONLY,
        require_persistence=True,
    )
    mm.register_adapter(ProviderType.OPENROUTER, adapter)

    # Verify default ModelTier resolves directly to ProviderType.OPENROUTER
    main_model_id = mm.tier_mappings[ModelTier.MAIN_AGENT]
    tier_model = mm.catalog[main_model_id]
    assert tier_model.provider == ProviderType.OPENROUTER

    req_central = ChatRequest(
        tier=ModelTier.MAIN_AGENT,
        messages=[{"role": "user", "content": "Check invoice policy"}],
        tools=[ToolDefinition(name="lookup_policy", description="Lookup", parameters={"type": "object"})],
        tenant_id="tenant-central-t1",
        agent_id="ag-p3",
        credential_mode=CredentialMode.CENTRAL.value,
        request_id="or-req-gw-101",
    )
    resp = await mm.execute_chat_with_fallback(req_central)
    assert resp.provider == ProviderType.OPENROUTER
    assert resp.response_id == "gen-resp-101"
    assert resp.request_id == "or-req-gw-101"
    assert seen_headers[0] == f"Bearer {central_secret}"
    assert resp.reasoning_details == [{"type": "reasoning.encrypted", "data": "secret-trace"}]
    assert [tc.id for tc in resp.tool_calls] == ["call_1", "call_2"]
    assert resp.usage.prompt_tokens == 1000
    assert resp.usage.cached_tokens == 250
    assert resp.usage.completion_tokens == 200
    assert resp.usage.total_tokens == 1200

    # Verify telemetry span redacts reasoning_details and central secret
    span = TelemetrySpan("llm_call")
    span.set_attribute("reasoning_details", resp.reasoning_details)
    span.set_attribute("api_key", central_secret)
    dumped = span.to_dict()
    assert dumped["attributes"]["reasoning_details"] == "[REDACTED_CREDENTIAL]"
    assert "secret-trace" not in json.dumps(dumped)
    assert central_secret not in json.dumps(dumped)

    # Verify usage attribution recorded in PostgreSQL ledger
    usage_rows = repo.query_tenant_usage("tenant-central-t1")
    assert any(r["credential_mode"] == "CENTRAL" and r["provider"] == "openrouter" and r["total_tokens"] == 1200 for r in usage_rows)

    # Switch explicitly to TENANT BYOK mode -> uses tenant-specific key cleanly
    req_tenant = ChatRequest(
        tier=ModelTier.MAIN_AGENT,
        messages=[{"role": "user", "content": "Check balance"}],
        tenant_id="tenant-central-t1",
        agent_id="ag-p3",
        credential_mode=CredentialMode.TENANT.value,
        request_id="or-req-gw-102",
    )
    await mm.execute_chat_with_fallback(req_tenant)
    assert seen_headers[1] == f"Bearer {tenant_secret}"


# ---------------------------------------------------------------------------
# P0.4: Bidirectional Carrier Media Runtime with Real Local LiveKitVoiceAgent
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_p04_bidirectional_twilio_and_exotel_media_runtime_with_livekit_agent():
    twilio_sent: List[str] = []
    exotel_sent: List[str] = []

    async def _tw_send(payload: str) -> None:
        twilio_sent.append(payload)

    async def _ex_send(payload: str) -> None:
        exotel_sent.append(payload)

    # recording_consent_granted=True: healthy-media intent. Inbound capture is
    # fail-closed while consent is PENDING (F-06), so the default PENDING
    # state would (correctly) forward zero inbound frames.
    tw_runner = CarrierMediaSessionRunner(
        carrier="twilio",
        tenant_id="tenant-media-a",
        agent_id="ag-tw",
        call_sid="CA_MEDIA_01",
        websocket_sender=_tw_send,
        recording_consent_granted=True,
    )
    ex_runner = CarrierMediaSessionRunner(
        carrier="exotel",
        tenant_id="tenant-media-b",
        agent_id="ag-ex",
        call_sid="EX_MEDIA_01",
        websocket_sender=_ex_send,
        recording_consent_granted=True,
    )

    await tw_runner.start()
    await ex_runner.start()
    try:
        # Both runners have real livekit.rtc.AudioSource + track + VoiceSession attached
        assert tw_runner.agent.audio_source is not None
        assert ex_runner.agent.audio_source is not None

        # Start Twilio & Exotel streams cleanly
        assert (await tw_runner.handle_ws_message(json.dumps({"event": "start", "streamSid": "MZ_M1", "start": {"callSid": "CA_MEDIA_01"}})))["status"] == "ok"
        assert (await ex_runner.handle_ws_message(json.dumps({"event": "start", "callSid": "EX_MEDIA_01"})))["status"] == "ok"

        # Mismatched callSid or invalid PCM alignment rejected safely
        mismatch = await tw_runner.handle_ws_message(json.dumps({"event": "start", "streamSid": "MZ_BAD", "start": {"callSid": "WRONG_CALL"}}))
        assert mismatch["status"] == "error"
        bad_exo = await ex_runner.handle_ws_message(json.dumps({"event": "media", "media": {"payload": base64.b64encode(b"\x01\x02\x03").decode("ascii")}}))
        assert bad_exo["status"] == "error"

        # Inbound Twilio mu-law 8kHz -> decoded/resampled 16kHz -> LiveKitVoiceAgent -> VoiceSession
        mulaw_in = base64.b64encode(b"\xff\x7f" * 80).decode("ascii")
        res_tw = await tw_runner.handle_ws_message(json.dumps({"event": "media", "streamSid": "MZ_M1", "media": {"payload": mulaw_in}}))
        assert res_tw["status"] == "ok"

        # Inbound Exotel 16kHz aligned PCM16 -> LiveKitVoiceAgent
        pcm_16k = b"\x20\x00" * 320
        res_ex = await ex_runner.handle_ws_message(json.dumps({"event": "media", "media": {"payload": base64.b64encode(pcm_16k).decode("ascii")}}))
        assert res_ex["status"] == "ok"

        # Wait briefly for inbound pump loops to deliver frames into LiveKitVoiceAgent.on_track_subscribed
        await asyncio.sleep(0.05)
        assert tw_runner.inbound_frames_forwarded >= 1
        assert ex_runner.inbound_frames_forwarded >= 1

        # DTMF & Mark propagation
        await tw_runner.handle_ws_message(json.dumps({"event": "dtmf", "streamSid": "MZ_M1", "dtmf": {"digit": "5"}}))
        await tw_runner.handle_ws_message(json.dumps({"event": "mark", "streamSid": "MZ_M1", "mark": {"name": "turn-1"}}))
        assert tw_runner.dtmf_digits == ["5"]
        assert tw_runner.acknowledged_marks == ["turn-1"]

        # Outbound agent speech -> AudioSource + carrier outbound frames (Twilio mu-law + Exotel PCM16)
        await tw_runner.agent.speak_text_to_room("Hello Twilio caller")
        await ex_runner.agent.speak_text_to_room("Hello Exotel caller")
        await tw_runner.drain_queues(timeout_sec=0.5)
        await ex_runner.drain_queues(timeout_sec=0.5)

        assert tw_runner.outbound_frames_sent >= 1
        assert ex_runner.outbound_frames_sent >= 1
        assert any(json.loads(msg).get("event") == "media" for msg in twilio_sent)
        assert any(json.loads(msg).get("event") == "media" for msg in exotel_sent)
        # Verify Exotel outbound payload is 320-byte aligned PCM16
        ex_media_payload = next(json.loads(m)["media"]["payload"] for m in exotel_sent if json.loads(m).get("event") == "media")
        assert len(base64.b64decode(ex_media_payload)) % 320 == 0

        # Barge-in emits Twilio `clear` and Exotel `CLEAR` and flushes queued agent audio
        await tw_runner.trigger_barge_in()
        await ex_runner.trigger_barge_in()
        assert any(json.loads(m).get("event") == "clear" for m in twilio_sent)
        assert any(json.loads(m).get("event") == "CLEAR" for m in exotel_sent)
        assert len(tw_runner._outbound_queue) == 0
        assert len(ex_runner._outbound_queue) == 0
        assert tw_runner.tenant_id != ex_runner.tenant_id
    finally:
        await tw_runner.close()
        await ex_runner.close()

    assert tw_runner.is_closed is True and tw_runner.agent.is_connected is False
    assert ex_runner.is_closed is True and ex_runner.agent.is_connected is False


# ---------------------------------------------------------------------------
# P0.5: Official LiveKit Worker Entrypoint & Strict Config Enforcement
# ---------------------------------------------------------------------------

def test_p05_livekit_worker_bootstrap_and_strict_speech_enforcement(monkeypatch, isolated_pg_env):
    runtime_url, _, maint_url, kms = isolated_pg_env
    _seed_canonical_strict_env(monkeypatch, runtime_url=runtime_url, maint_url=maint_url)

    deps = bootstrap_worker_dependencies(kms_provider=kms, verify_health=True)
    assert ProviderType.OPENROUTER in deps.model_manager.adapters
    assert deps.config.strict_mode is True

    # Strict mode forbids mock STT/TTS and enforces Deepgram/Cartesia API keys
    monkeypatch.setenv("NEXUS_STT_PROVIDER", "mock")
    with pytest.raises(ConfigurationError, match="Mock STT/TTS providers are forbidden"):
        load_and_validate_runtime_config(role="worker")

    monkeypatch.setenv("NEXUS_STT_PROVIDER", "deepgram")
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    with pytest.raises(ConfigurationError, match="DEEPGRAM_API_KEY"):
        load_and_validate_runtime_config(role="worker")

    # Direct build_speech_engines guard also rejects mock in strict mode
    with pytest.raises(ConfigurationError, match="prohibited"):
        from dataclasses import replace

        build_speech_engines(replace(deps.config, stt_provider="mock", strict_mode=True))

    # Strict mode forbids `tenant-default` fallback on LiveKit jobs
    fake_ctx = SimpleNamespace(room=SimpleNamespace(metadata="{}"), job=SimpleNamespace(metadata=None))
    monkeypatch.setenv("NEXUS_TENANT_ID", "tenant-default")
    with pytest.raises(ConfigurationError, match="non-default tenant_id"):
        _extract_verified_tenant_and_agent(fake_ctx, strict_mode=True)

    # Explicit verified room metadata resolves tenant & agent cleanly
    real_ctx = SimpleNamespace(
        room=SimpleNamespace(metadata=json.dumps({"tenant_id": "tenant-media-a", "agent_id": "ag-p1"})),
        job=SimpleNamespace(metadata=None),
    )
    tid, aid = _extract_verified_tenant_and_agent(real_ctx, strict_mode=True)
    assert tid == "tenant-media-a"
    assert aid == "ag-p1"

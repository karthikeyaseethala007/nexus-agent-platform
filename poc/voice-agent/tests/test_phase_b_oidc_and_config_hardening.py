"""
Offline unit tests for Phase B Priority 1:
- OIDC JWKS streaming JSON parsing (json import fix) & build_oidc_authenticator_from_env (DEFAULT_TENANT_CLAIM fix)
- Strict-mode TLS / HTTPS validation in config_schema.load_and_validate_runtime_config
"""

from __future__ import annotations

import json
import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from src.core.auth import (
    AuthenticationBoundaryNotConfiguredError,
    InMemoryJTIRevocationStore,
    JWKSKeyResolver,
    build_oidc_authenticator_from_env,
)
from src.core.config_schema import ConfigurationError, load_and_validate_runtime_config


def _make_rsa_jwk_pair(kid: str = "test-kid-1"):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk_dict = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk_dict["kid"] = kid
    jwk_dict["use"] = "sig"
    jwk_dict["alg"] = "RS256"
    return private_key, jwk_dict


def test_jwks_streaming_json_parse_and_oidc_env_builder_mocked_transport():
    private_key, jwk_dict = _make_rsa_jwk_pair("kid-stream-1")
    jwks_url = "https://auth.example.com/realms/nexus/protocol/openid-connect/certs"
    issuer = "https://auth.example.com/realms/nexus"

    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            content=json.dumps({"keys": [jwk_dict]}).encode("utf-8"),
            headers={"content-type": "application/json"},
        )
    )
    with httpx.Client(transport=transport, follow_redirects=False) as client:
        store = InMemoryJTIRevocationStore()
        auth = build_oidc_authenticator_from_env(
            revocation_store=store,
            http_client=client,
            env={
                "NEXUS_OIDC_ISSUER": issuer,
                "NEXUS_OIDC_JWKS_URL": jwks_url,
                "NEXUS_OIDC_AUDIENCE": "nexus-api",
                "NEXUS_OIDC_ALLOWED_ALGORITHMS": "RS256",
            },
        )
        assert auth is not None
        assert auth.jwks_resolver.health_check() is True

        now = int(time.time())
        token = jwt.encode(
            {
                "sub": "user-123",
                "tenant_id": "tenant-alpha",
                "iss": issuer,
                "aud": "nexus-api",
                "iat": now,
                "nbf": now,
                "exp": now + 300,
                "jti": "jti-phase-b-1",
                "permissions": ["voice:read"],
            },
            private_key,
            algorithm="RS256",
            headers={"kid": "kid-stream-1"},
        )
        principal = auth.verify_token(token)
        assert principal.principal_id == "user-123"
        assert principal.tenant_id == "tenant-alpha"


def test_build_oidc_authenticator_rejects_non_canonical_tenant_claim():
    with pytest.raises(AuthenticationBoundaryNotConfiguredError, match="DEFAULT_TENANT_CLAIM|tenant_id"):
        build_oidc_authenticator_from_env(
            revocation_store=InMemoryJTIRevocationStore(),
            env={
                "NEXUS_OIDC_ISSUER": "https://auth.example.com/realms/nexus",
                "NEXUS_OIDC_JWKS_URL": "https://auth.example.com/realms/nexus/certs",
                "NEXUS_OIDC_TENANT_CLAIM": "tid",
            },
        )


def test_jwks_resolver_rejects_oversized_streaming_response():
    resolver = JWKSKeyResolver(
        jwks_url="https://auth.example.com/certs",
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, content=b'{"keys": [' + b"x" * 300000 + b"]}")
            ),
            follow_redirects=False,
        ),
    )
    assert resolver.health_check() is False


def _base_strict_env() -> dict[str, str]:
    return {
        "NEXUS_ENV": "production",
        "NEXUS_DB_RUNTIME_URL": "postgresql://nexus_app:StrongPass123456!@pgbouncer:6432/nexus_telephony?sslmode=require",
        "NEXUS_REDIS_URL": "rediss://:RedisPass123456!@redis:6379/0",
        "NEXUS_KMS_BACKEND": "oci_vault",
        "NEXUS_OCI_KMS_KEY_ID": "ocid1.key.oc1.ap-hyderabad-1.testkey",
        "NEXUS_OCI_KMS_CRYPTO_ENDPOINT": "https://vault-crypto.kms.ap-hyderabad-1.oraclecloud.com",
        "NEXUS_OCI_KMS_MGMT_ENDPOINT": "https://vault-mgmt.kms.ap-hyderabad-1.oraclecloud.com",
        "NEXUS_MODEL_EXECUTION_MODE": "LIVE_ONLY",
        "LIVEKIT_URL": "wss://rtc.example.com",
        "LIVEKIT_API_KEY": "lk_key",
        "LIVEKIT_API_SECRET": "lk_secret_at_least_32_characters_long",
        "LIVEKIT_AGENT_NAME": "nexus-voice-worker",
        "NEXUS_OIDC_ISSUER": "https://auth.example.com/realms/nexus",
        "NEXUS_OIDC_JWKS_URL": "https://auth.example.com/realms/nexus/certs",
        "NEXUS_OIDC_ALLOWED_ALGORITHMS": "RS256",
        "NEXUS_STREAM_TOKEN_SECRET": "stream-secret-at-least-32-characters-long",
        "NEXUS_METRICS_AUTH_TOKEN": "metrics-token-at-least-16-chars",
    }


def _apply_env(monkeypatch, env_map: dict[str, str]) -> None:
    for k in list(env_map.keys()) + ["NEXUS_DB_MAINTENANCE_URL", "NEXUS_ENABLE_DEV_SIMULATION"]:
        monkeypatch.delenv(k, raising=False)
    for k, v in env_map.items():
        monkeypatch.setenv(k, v)


def test_strict_config_accepts_valid_tls_and_https(monkeypatch):
    env = _base_strict_env()
    env["NEXUS_DB_MAINTENANCE_URL"] = "host=pgbouncer port=6432 dbname=nexus_telephony user=nexus_maintenance sslmode=verify-full"
    _apply_env(monkeypatch, env)
    cfg = load_and_validate_runtime_config(role="control_plane")
    assert cfg.strict_mode is True


@pytest.mark.parametrize(
    "override,expected_msg",
    [
        ({"NEXUS_DB_RUNTIME_URL": "postgresql://nexus_app:Pass123!@pgbouncer:6432/nexus_telephony"}, "sslmode"),
        ({"NEXUS_DB_RUNTIME_URL": "postgresql://nexus_app:Pass123!@pgbouncer:6432/nexus_telephony?sslmode=disable"}, "sslmode"),
        ({"NEXUS_DB_RUNTIME_URL": "postgresql://nexus_app:Pass123!@pgbouncer:6432/nexus_telephony?sslmode=require&sslmode=disable"}, "sslmode"),
        ({"NEXUS_DB_RUNTIME_URL": "postgresql://nexus_app:Pass123!@pgbouncer:6432/nexus_telephony?sslmode=disable&sslmode=require"}, "sslmode"),
        ({"NEXUS_DB_RUNTIME_URL": "host=pgbouncer port=6432 dbname=nexus user=nexus_app sslmode=require sslmode=disable"}, "sslmode"),
        ({"NEXUS_DB_MAINTENANCE_URL": "postgresql://nexus_maintenance:Pass123!@pgbouncer:6432/nexus_telephony?sslmode=prefer"}, "sslmode"),
        ({"NEXUS_REDIS_URL": "redis://:RedisPass123!@redis:6379/0"}, "rediss://"),
        ({"NEXUS_OIDC_ISSUER": "http://auth.example.com/realms/nexus"}, "https://"),
        ({"NEXUS_OIDC_JWKS_URL": "http://auth.example.com/realms/nexus/certs"}, "https://"),
    ],
)
def test_strict_config_rejects_non_tls_urls(monkeypatch, override, expected_msg):
    env = _base_strict_env()
    env.update(override)
    _apply_env(monkeypatch, env)
    with pytest.raises(ConfigurationError, match=expected_msg):
        load_and_validate_runtime_config(role="control_plane")


def test_strict_config_accepts_repeated_secure_libpq_and_colon_slash_password(monkeypatch):
    env = _base_strict_env()
    env["NEXUS_DB_RUNTIME_URL"] = "host=pgbouncer port=6432 dbname=nexus_telephony user=nexus_app password=foo://bar sslmode=require"
    env["NEXUS_DB_MAINTENANCE_URL"] = "host=pgbouncer port=6432 dbname=nexus_telephony user=nexus_maintenance sslmode=require sslmode=verify-full"
    _apply_env(monkeypatch, env)
    cfg = load_and_validate_runtime_config(role="control_plane")
    assert cfg.strict_mode is True


def test_development_config_behavior_preserved(monkeypatch):
    _apply_env(
        monkeypatch,
        {
            "NEXUS_ENV": "development",
            "NEXUS_DB_RUNTIME_URL": "postgresql://nexus_app:DevPass@127.0.0.1:5432/nexus_dev",
            "NEXUS_REDIS_URL": "redis://127.0.0.1:6379/0",
            "NEXUS_OIDC_ISSUER": "http://127.0.0.1:8081/realms/dev",
            "NEXUS_OIDC_JWKS_URL": "http://127.0.0.1:8081/realms/dev/certs",
        },
    )
    cfg = load_and_validate_runtime_config(role="control_plane")
    assert cfg.strict_mode is False

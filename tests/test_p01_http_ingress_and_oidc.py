"""
Phase 3B.2 P0.1 Tests — FastAPI Control Plane, Keycloak OIDC/JWKS RS256,
Redis/In-Memory JTI Revocation, Trusted Proxy Reconstruction, Metrics Isolation,
and Authenticated Human Approval Lifecycle.

Zero external network calls: uses ephemeral RSA keys + httpx.MockTransport JWKS.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from src.core.auth import (
    AuthenticationInfrastructureError,
    CrossTenantPrincipalError,
    InMemoryJTIRevocationStore,
    InsufficientPrincipalPermissionError,
    InvalidPrincipalTokenError,
    JWKSKeyResolver,
    OIDCJWKSUnavailableError,
    OIDCPrincipalAuthenticator,
    RedisJTIRevocationStore,
    RevokedPrincipalTokenError,
)
from src.web.security_middleware import TrustedProxyConfig
from src.web.server import (
    ControlPlaneDependencies,
    create_control_plane_app,
    create_metrics_app,
)

pytestmark = pytest.mark.unit

OIDC_ISSUER = "https://idp.staging.nexus.internal/realms/nexus"
OIDC_JWKS_URL = "https://idp.staging.nexus.internal/realms/nexus/protocol/openid-connect/certs"
OIDC_AUDIENCE = "nexus-api"


def _generate_rsa_keypair_and_jwk(kid: str) -> Tuple[Any, Dict[str, Any]]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_pem = private_key.public_key()
    jwk_dict = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(public_pem))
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
    iat_offset: float = 0.0,
    nbf_offset: float = 0.0,
    exp_offset: float = 300.0,
    jti: Optional[str] = None,
    extra_claims: Optional[Dict[str, Any]] = None,
) -> str:
    now = int(time.time())
    payload: Dict[str, Any] = {
        "sub": sub,
        "permissions": permissions if permissions is not None else ["agent:read", "agent:write", "tool:read", "tool:approve", "tool:reject", "tool:cancel", "credentials:read", "credentials:write", "voice:read", "usage:read", "voice:session:create", "admin:maintenance", "auth:revoke"],
        "roles": ["admin"],
        "iat": now + int(iat_offset),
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


class FakeApprovalPersistence:
    """In-memory tenant-scoped execution repository wired to verify HTTP approval controls."""

    def __init__(self, authenticator: OIDCPrincipalAuthenticator):
        self.authenticator = authenticator
        self.executions: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.credentials: Dict[Tuple[str, str], str] = {}
        self.usage: List[Dict[str, Any]] = []

    def register(self, tenant_id: str, exec_id: str, tool_name: str, args: Dict[str, Any], requested_by: str, ttl_sec: float = 300.0):
        self.executions[(tenant_id, exec_id)] = {
            "tenant_id": tenant_id,
            "tool_execution_id": exec_id,
            "tool_name": tool_name,
            "arguments": args,
            "status": "PENDING_APPROVAL",
            "requested_by": requested_by,
            "approved_by": None,
            "approval_expires_at": time.time() + ttl_sec,
            "rejection_reason": None,
        }

    def get_tool_execution_record(self, tenant_id: str, exec_id: str):
        return self.executions.get((tenant_id, exec_id))

    def list_tool_executions(self, tenant_id: str, status_filter: Optional[str] = None):
        return [
            v for (t, _), v in self.executions.items()
            if t == tenant_id and (status_filter is None or v["status"] == status_filter)
        ]

    def approve_tool_execution(self, tenant_id: str, tool_execution_id: str, approval_token: str, expected_tool_name=None, expected_arguments=None):
        from src.core.auth import InsufficientPrincipalPermissionError
        from src.core.model_persistence import ApprovalReplayError, ConflictingToolExecutionError, InvalidStateTransitionError
        principal = self.authenticator.verify_token(approval_token, expected_tenant_id=tenant_id, required_permission="tool:approve")
        rec = self.executions.get((tenant_id, tool_execution_id))
        if not rec:
            raise ValueError(f"Tool execution '{tool_execution_id}' does not exist.")
        if rec["status"] in ("PENDING", "COMMITTED"):
            raise ApprovalReplayError("already approved")
        if rec["status"] != "PENDING_APPROVAL":
            raise InvalidStateTransitionError(f"status={rec['status']}")
        if rec["requested_by"] == principal.principal_id:
            raise InsufficientPrincipalPermissionError("Separation of duties violation: self-approval forbidden.")
        if expected_tool_name and expected_tool_name != rec["tool_name"]:
            raise ConflictingToolExecutionError("tool name mismatch")
        if expected_arguments is not None and expected_arguments != rec["arguments"]:
            raise ConflictingToolExecutionError("arguments mismatch")
        rec["status"] = "PENDING"
        rec["approved_by"] = principal.principal_id
        rec["approval_token_jti"] = principal.token_jti
        return dict(rec)

    def reject_tool_execution(self, tenant_id: str, tool_execution_id: str, approval_token: str, reason: str = "Rejected"):
        from src.core.model_persistence import InvalidStateTransitionError
        self.authenticator.verify_token(approval_token, expected_tenant_id=tenant_id, required_any_permission=("tool:approve", "tool:reject"))
        rec = self.executions.get((tenant_id, tool_execution_id))
        if not rec or rec["status"] != "PENDING_APPROVAL":
            raise InvalidStateTransitionError("Cannot reject tool execution")
        rec["status"] = "REJECTED"
        rec["rejection_reason"] = reason

    def cancel_tool_execution(self, tenant_id: str, tool_execution_id: str, caller_token: str, reason: str = "Cancelled"):
        from src.core.auth import InsufficientPrincipalPermissionError
        from src.core.model_persistence import InvalidStateTransitionError
        principal = self.authenticator.verify_token(caller_token, expected_tenant_id=tenant_id)
        rec = self.executions.get((tenant_id, tool_execution_id))
        if not rec or rec["status"] not in ("PENDING_APPROVAL", "PENDING"):
            raise InvalidStateTransitionError("Cannot cancel tool execution")
        if principal.principal_id != rec["requested_by"] and "tool:cancel" not in principal.permissions:
            raise InsufficientPrincipalPermissionError("Not permitted to cancel.")
        rec["status"] = "CANCELLED"
        rec["rejection_reason"] = reason

    def store_tenant_credential(self, tenant_id: str, provider: str, secret: str):
        self.credentials[(tenant_id, provider)] = secret

    def get_tenant_credential_metadata(self, tenant_id: str, provider: str):
        if (tenant_id, provider) not in self.credentials:
            return None
        return {"provider": provider, "configured": True, "version": "v2"}

    def delete_tenant_credential(self, tenant_id: str, provider: str):
        self.credentials.pop((tenant_id, provider), None)

    def query_tenant_usage(self, tenant_id: str):
        return [u for u in self.usage if u["tenant_id"] == tenant_id]


def _make_oidc_fixture():
    priv1, jwk1 = _generate_rsa_keypair_and_jwk("key-v1")
    priv2, jwk2 = _generate_rsa_keypair_and_jwk("key-v2")
    state = {"keys": [jwk1], "fail": False, "calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        if state["fail"]:
            return httpx.Response(503, json={"error": "idp_down"})
        return httpx.Response(200, json={"keys": state["keys"]})

    mock_http = httpx.Client(transport=httpx.MockTransport(handler))
    resolver = JWKSKeyResolver(
        jwks_url=OIDC_JWKS_URL,
        cache_ttl_sec=60.0,
        outage_grace_sec=30.0,
        refresh_cooldown_sec=0.0,
        http_client=mock_http,
    )
    revocation_store = InMemoryJTIRevocationStore()
    auth = OIDCPrincipalAuthenticator(
        issuer=OIDC_ISSUER,
        jwks_resolver=resolver,
        audience=OIDC_AUDIENCE,
        revocation_store=revocation_store,
        require_revocation_store=True,
    )
    return auth, resolver, revocation_store, state, priv1, priv2, jwk2


def test_oidc_jwt_negative_validation_and_strict_tenant_id():
    auth, _, revocation_store, _, priv1, _, _ = _make_oidc_fixture()

    # Valid RS256 token passes
    tok = _mint_rs256_token(priv1, "key-v1")
    principal = auth.verify_token(tok)
    assert principal.principal_id == "user-alice"
    assert principal.tenant_id == "tenant-alpha"
    assert principal.auth_method == "oidc_rs256"

    # Reject missing tenant_id even when legacy `tid` is present (DEC-003 strictness)
    tok_tid_only = _mint_rs256_token(priv1, "key-v1", tenant_id=None, extra_claims={"tid": "tenant-alpha"})
    with pytest.raises(InvalidPrincipalTokenError, match="tenant_id"):
        auth.verify_token(tok_tid_only)

    # Reject alg=none
    none_tok = jwt.encode(
        {"sub": "x", "tenant_id": "tenant-alpha", "permissions": ["tool:read"], "iat": int(time.time()), "nbf": int(time.time()), "exp": int(time.time() + 60), "jti": "1", "iss": OIDC_ISSUER, "aud": OIDC_AUDIENCE},
        None,
        algorithm="none",
    )
    with pytest.raises(InvalidPrincipalTokenError):
        auth.verify_token(none_tok)

    # Reject HS256 algorithm confusion (attacker-crafted raw JWT header alg=HS256)
    import base64, hashlib, hmac
    pub_pem = priv1.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    hdr_b64 = base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "typ": "JWT", "kid": "key-v1"}).encode()).rstrip(b"=")
    pay_b64 = base64.urlsafe_b64encode(json.dumps({
        "sub": "x", "tenant_id": "tenant-alpha", "permissions": ["tool:read"],
        "iat": int(time.time()), "nbf": int(time.time()), "exp": int(time.time() + 60),
        "jti": "2", "iss": OIDC_ISSUER, "aud": OIDC_AUDIENCE,
    }).encode()).rstrip(b"=")
    signing_input = hdr_b64 + b"." + pay_b64
    sig_b64 = base64.urlsafe_b64encode(hmac.new(pub_pem, signing_input, hashlib.sha256).digest()).rstrip(b"=")
    confused_tok = (signing_input + b"." + sig_b64).decode("ascii")
    with pytest.raises(InvalidPrincipalTokenError):
        auth.verify_token(confused_tok)

    # Reject wrong issuer / wrong audience / expired / future nbf / future iat / excessive TTL
    with pytest.raises(InvalidPrincipalTokenError):
        auth.verify_token(_mint_rs256_token(priv1, "key-v1", iss="https://evil.idp"))
    with pytest.raises(InvalidPrincipalTokenError):
        auth.verify_token(_mint_rs256_token(priv1, "key-v1", aud="wrong-audience"))
    with pytest.raises(InvalidPrincipalTokenError):
        auth.verify_token(_mint_rs256_token(priv1, "key-v1", exp_offset=-30))
    with pytest.raises(InvalidPrincipalTokenError):
        auth.verify_token(_mint_rs256_token(priv1, "key-v1", nbf_offset=30))
    with pytest.raises(InvalidPrincipalTokenError):
        auth.verify_token(_mint_rs256_token(priv1, "key-v1", iat_offset=30))
    with pytest.raises(InvalidPrincipalTokenError):
        auth.verify_token(_mint_rs256_token(priv1, "key-v1", exp_offset=7200))

    # Reject revoked jti
    tok_revoked = _mint_rs256_token(priv1, "key-v1", jti="revoked-jti-001")
    revocation_store.revoke_jti("revoked-jti-001", time.time() + 300)
    with pytest.raises(RevokedPrincipalTokenError):
        auth.verify_token(tok_revoked)

    # Fail closed on Redis / revocation store outage
    revocation_store.simulate_outage = True
    with pytest.raises(AuthenticationInfrastructureError):
        auth.verify_token(tok)


def test_oidc_jwks_rotation_and_outage_fail_closed():
    auth, resolver, _, state, priv1, priv2, jwk2 = _make_oidc_fixture()

    # Warm cache with key-v1
    assert auth.verify_token(_mint_rs256_token(priv1, "key-v1")).tenant_id == "tenant-alpha"

    # Key rotation: IdP publishes key-v2; unknown kid triggers refresh and passes
    state["keys"].append(jwk2)
    assert auth.verify_token(_mint_rs256_token(priv2, "key-v2")).tenant_id == "tenant-alpha"

    # Simulated IdP outage while cache still inside grace window succeeds for known keys
    state["fail"] = True
    resolver._last_fetched_at = time.time() - 70.0  # past cache_ttl (60s), inside grace (90s)
    assert auth.verify_token(_mint_rs256_token(priv2, "key-v2")).tenant_id == "tenant-alpha"

    # Once beyond cache_ttl + outage_grace, fails closed with OIDCJWKSUnavailableError
    resolver._last_fetched_at = time.time() - 500.0
    with pytest.raises(OIDCJWKSUnavailableError):
        auth.verify_token(_mint_rs256_token(priv2, "key-v2"))


def test_fastapi_control_plane_auth_tenant_isolation_and_approvals():
    auth, _, revocation_store, _, priv1, _, _ = _make_oidc_fixture()
    repo = FakeApprovalPersistence(auth)
    repo.register("tenant-alpha", "exec-001", "send_invoice", {"amount": 250}, requested_by="user-requester")

    deps = ControlPlaneDependencies(
        authenticator=auth,
        model_repo=repo,
        revocation_store=revocation_store,
        trusted_proxies=TrustedProxyConfig(trusted_cidrs=("10.10.0.1/32",)),
    )
    app = create_control_plane_app(deps=deps, enable_dev_simulation=False)
    client = TestClient(app)

    alice_req_tok = _mint_rs256_token(priv1, "key-v1", sub="user-requester", tenant_id="tenant-alpha")
    bob_app_tok = _mint_rs256_token(priv1, "key-v1", sub="user-approver", tenant_id="tenant-alpha")
    tenant_b_tok = _mint_rs256_token(priv1, "key-v1", sub="user-eve", tenant_id="tenant-beta")

    # 1. Unauthenticated access rejected on protected endpoints; /metrics absent on port 8080; /api/simulate_turn disabled
    assert client.get("/api/v1/agents").status_code == 401
    assert client.get("/api/v1/usage").status_code == 401
    assert client.post("/api/v1/tools/exec-001/approve", json={}).status_code == 401
    assert client.get("/metrics").status_code == 404
    assert client.post("/api/simulate_turn", json={"utterance": "hi"}).status_code == 404

    # 2. Metrics exposed strictly on separate internal :9090 listener app (with optional bearer guard)
    metrics_client = TestClient(create_metrics_app(metrics_auth_token="internal-scrape-secret"))
    assert metrics_client.get("/metrics").status_code == 401
    m_ok = metrics_client.get("/metrics", headers={"Authorization": "Bearer internal-scrape-secret"})
    assert m_ok.status_code == 200
    assert m_ok.headers["content-type"].startswith("text/plain")

    # 3. Zero Client Trust: mismatched query or body tenant_id returns HTTP 403 ERR_TENANT_MISMATCH
    r_mismatch = client.get(
        "/api/v1/agents?tenant_id=tenant-beta",
        headers={"Authorization": f"Bearer {alice_req_tok}"},
    )
    assert r_mismatch.status_code == 403
    assert r_mismatch.json()["detail"]["error_code"] == "ERR_TENANT_MISMATCH"

    # 4. Cross-tenant resource access blocked
    assert client.post(
        "/api/v1/agents",
        json={"agent_id": "ag-alpha", "name": "Support", "model_id": "openrouter/test"},
        headers={"Authorization": f"Bearer {alice_req_tok}"},
    ).status_code == 200
    assert client.get("/api/v1/agents/ag-alpha", headers={"Authorization": f"Bearer {tenant_b_tok}"}).status_code == 404

    # 5. Credential PUT never returns secret on GET
    assert client.put(
        "/api/v1/credentials/model/openrouter",
        json={"secret_value": "sk-or-secret-value-123456"},
        headers={"Authorization": f"Bearer {alice_req_tok}"},
    ).status_code == 200
    cred_meta = client.get("/api/v1/credentials/model/openrouter", headers={"Authorization": f"Bearer {alice_req_tok}"})
    assert cred_meta.status_code == 200
    assert "sk-or-secret" not in cred_meta.text

    # 6. Human approval security: rejects arbitrary approver_id field (422), blocks self-approval (403), allows distinct approver (200), blocks replay (409)
    assert client.post(
        "/api/v1/tools/exec-001/approve",
        json={"approver_id": "forged-admin"},
        headers={"Authorization": f"Bearer {bob_app_tok}"},
    ).status_code == 422

    assert client.post(
        "/api/v1/tools/exec-001/approve",
        json={"expected_tool_name": "send_invoice"},
        headers={"Authorization": f"Bearer {alice_req_tok}"},
    ).status_code == 403

    r_ok = client.post(
        "/api/v1/tools/exec-001/approve",
        json={"expected_tool_name": "send_invoice", "expected_arguments": {"amount": 250}},
        headers={"Authorization": f"Bearer {bob_app_tok}"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["execution"]["approved_by"] == "user-approver"

    # Replay fails
    assert client.post(
        "/api/v1/tools/exec-001/approve",
        json={},
        headers={"Authorization": f"Bearer {bob_app_tok}"},
    ).status_code == 409

    # 7. Token revocation via admin route immediately invalidates token (fail-closed)
    tok_to_revoke = _mint_rs256_token(priv1, "key-v1", sub="user-bob", tenant_id="tenant-alpha", jti="jti-revoke-me")
    assert client.get("/api/v1/agents", headers={"Authorization": f"Bearer {tok_to_revoke}"}).status_code == 200
    assert client.post(
        "/api/v1/admin/tokens/revoke",
        json={"jti": "jti-revoke-me"},
        headers={"Authorization": f"Bearer {bob_app_tok}"},
    ).status_code == 200
    assert client.get("/api/v1/agents", headers={"Authorization": f"Bearer {tok_to_revoke}"}).status_code == 401

    # 8. Untrusted peer X-Forwarded-* headers are ignored in URL reconstruction
    who = client.get(
        "/api/v1/runtime/whoami",
        headers={
            "Authorization": f"Bearer {bob_app_tok}",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "evil.attacker.com",
        },
    )
    assert who.status_code == 200
    assert "evil.attacker.com" not in who.json()["external_url"]

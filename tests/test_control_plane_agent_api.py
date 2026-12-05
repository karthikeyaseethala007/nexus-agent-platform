"""
Control-Plane Agent Registry & Lifecycle API Security Tests.
Covers FastAPI ingress auth, tenant isolation, catalog/policy validation,
optimistic concurrency, approval non-weakening, revocation, secret redaction,
durable audit attribution, and PostgreSQL RLS pool reuse.
"""

from __future__ import annotations

import secrets
import uuid
import pytest
from fastapi.testclient import TestClient

from conftest import mint_test_principal_token
from src.core.agent_config import AgentConfigurationError, resolve_authorized_agent_config
from src.core.auth import PrincipalAuthenticator
from src.core.model_manager import (
    ExecutionMode,
    ModelLifecycle,
    ModelManager,
    ModelMetadata,
    ModelPricing,
    ProviderType,
)
from src.core.model_persistence import PostgresModelRepository, SessionOwnershipError
from src.core.schema_migrations import apply_schema_migrations
from src.web.server import ControlPlaneDependencies, create_control_plane_app


def _build_mm() -> ModelManager:
    mm = ModelManager(execution_mode=ExecutionMode.MOCK_ALLOWED, register_default_openrouter=False)
    mm.register_model(
        ModelMetadata(
            model_id="openai/gpt-4o-mini",
            provider=ProviderType.OPENROUTER,
            display_name="GPT-4o Mini",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=128000,
            max_output_tokens=4096,
            pricing=ModelPricing(0.15, 0.075, 0.60),
            supports_tools=True,
            is_voice_certified=True,
        )
    )
    return mm


@pytest.mark.integration
def test_control_plane_agent_api_full_lifecycle_and_rls(migration_url, runtime_url):
    apply_schema_migrations(migration_url)
    auth = PrincipalAuthenticator()
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=auth)
    mm = _build_mm()

    deps = ControlPlaneDependencies(
        strict_mode=True,
        authenticator=auth,
        model_repo=repo,
        model_manager=mm,
    )
    app = create_control_plane_app(deps=deps, enable_dev_simulation=False)
    client = TestClient(app)

    suffix = uuid.uuid4().hex[:8]
    tenant_a = f"tenant-api-a-{suffix}"
    tenant_b = f"tenant-api-b-{suffix}"
    tok_a_write = mint_test_principal_token("admin-a", tenant_a, ["agent:read", "agent:write"])
    tok_a_read = mint_test_principal_token("reader-a", tenant_a, ["agent:read"])
    tok_b_write = mint_test_principal_token("admin-b", tenant_b, ["agent:read", "agent:write"])
    hdr_a = {"Authorization": f"Bearer {tok_a_write}"}
    hdr_a_read = {"Authorization": f"Bearer {tok_a_read}"}
    hdr_b = {"Authorization": f"Bearer {tok_b_write}"}

    # Unauthenticated request rejected
    assert client.get("/api/v1/agents").status_code == 401
    # Missing write permission rejected
    assert client.post(
        "/api/v1/agents",
        headers=hdr_a_read,
        json={"agent_id": f"a-{suffix}", "name": "A", "model_id": "openai/gpt-4o-mini"},
    ).status_code == 403

    # Invalid model catalog rejected
    bad_model = client.post(
        "/api/v1/agents",
        headers=hdr_a,
        json={"agent_id": f"a-{suffix}", "name": "A", "model_id": "unknown/model"},
    )
    assert bad_model.status_code == 400

    # Invalid tool/MCP/n8n config rejected (bad risk_level / SSRF URL)
    bad_policy = client.post(
        "/api/v1/agents",
        headers=hdr_a,
        json={
            "agent_id": f"a-{suffix}",
            "name": "A",
            "model_id": "openai/gpt-4o-mini",
            "voice_config": {
                "n8n_workflow_policies": {"wf1": {"enabled": True, "risk_level": "invalid_risk"}}
            },
        },
    )
    assert bad_policy.status_code == 400

    bad_url = client.post(
        "/api/v1/agents",
        headers=hdr_a,
        json={
            "agent_id": f"a-{suffix}",
            "name": "A",
            "model_id": "openai/gpt-4o-mini",
            "voice_config": {"n8n_webhook_url": "http://127.0.0.1:5678/hook"},
        },
    )
    assert bad_url.status_code == 400

    # Cross-tenant body tenant_id spoofing rejected
    spoof = client.post(
        "/api/v1/agents",
        headers=hdr_a,
        json={
            "agent_id": f"a-{suffix}",
            "name": "A",
            "model_id": "openai/gpt-4o-mini",
            "tenant_id": tenant_b,
        },
    )
    assert spoof.status_code == 403

    # Create agent in tenant_a (with a secret-like field in voice_config to verify redaction)
    agent_id = f"agent-{suffix}"
    created = client.post(
        "/api/v1/agents",
        headers=hdr_a,
        json={
            "agent_id": agent_id,
            "name": "Support Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "voice_config": {
                "enabled_tools": ["get_store_hours"],
                "mcp_servers": ["srv-a"],
                "n8n_workflows": ["refund"],
                "n8n_webhook_url": "https://n8n.example.com/hook",
                "n8n_workflow_policies": {
                    "refund": {"enabled": True, "risk_level": "high", "requires_human_approval": True}
                },
                "webhook_secret": "super-secret-value",
            },
        },
    )
    assert created.status_code == 200
    body = created.json()["agent"]
    assert body["tenant_id"] == tenant_a
    assert body["version"] == 1
    assert body["voice_config"]["webhook_secret"] == "[REDACTED]"
    assert "super-secret-value" not in created.text

    # Retrieve & list scoped to tenant_a; tenant_b cannot read or update (pool reuse + RLS)
    assert client.get(f"/api/v1/agents/{agent_id}", headers=hdr_a).status_code == 200
    assert client.get(f"/api/v1/agents/{agent_id}", headers=hdr_b).status_code == 404
    list_a = client.get("/api/v1/agents", headers=hdr_a).json()["agents"]
    list_b = client.get("/api/v1/agents", headers=hdr_b).json()["agents"]
    assert any(a["agent_id"] == agent_id for a in list_a)
    assert not any(a["agent_id"] == agent_id for a in list_b)

    # Approval policy cannot be weakened via update
    weaken = client.put(
        f"/api/v1/agents/{agent_id}",
        headers=hdr_a,
        json={
            "expected_version": 1,
            "voice_config": {
                "n8n_workflow_policies": {
                    "refund": {"enabled": True, "risk_level": "low", "requires_human_approval": False}
                }
            },
        },
    )
    assert weaken.status_code == 400

    # Valid update increments version 1 -> 2; stale expected_version=1 conflicts (409)
    upd = client.patch(
        f"/api/v1/agents/{agent_id}",
        headers=hdr_a,
        json={"name": "Support Agent v2", "expected_version": 1},
    )
    assert upd.status_code == 200
    assert upd.json()["agent"]["version"] == 2

    conflict = client.patch(
        f"/api/v1/agents/{agent_id}",
        headers=hdr_a,
        json={"name": "Stale Update", "expected_version": 1},
    )
    assert conflict.status_code == 409

    # Disablement blocks update without allow_disabled_update, then re-enable works
    dis = client.post(f"/api/v1/agents/{agent_id}/disable", headers=hdr_a, json={"expected_version": 2})
    assert dis.status_code == 200
    assert dis.json()["agent"]["enabled"] is False
    assert dis.json()["agent"]["version"] == 3

    upd_dis = client.patch(
        f"/api/v1/agents/{agent_id}",
        headers=hdr_a,
        json={"name": "Blocked While Disabled", "expected_version": 3},
    )
    assert upd_dis.status_code == 409

    en = client.post(f"/api/v1/agents/{agent_id}/enable", headers=hdr_a, json={"expected_version": 3})
    assert en.status_code == 200
    assert en.json()["agent"]["enabled"] is True
    assert en.json()["agent"]["version"] == 4

    # Runtime status & audit trail
    st = client.get(f"/api/v1/agents/{agent_id}/status", headers=hdr_a)
    assert st.status_code == 200
    assert st.json()["status"]["enabled"] is True
    assert st.json()["status"]["revoked"] is False

    # Revoke agent -> durable, cannot re-enable, cannot resolve config, cannot reserve session
    rev = client.post(
        f"/api/v1/agents/{agent_id}/revoke",
        headers=hdr_a,
        json={"reason": "Compromised workflow", "expected_version": 4},
    )
    assert rev.status_code == 200
    assert rev.json()["agent"]["revoked"] is True
    assert rev.json()["agent"]["enabled"] is False

    assert client.post(f"/api/v1/agents/{agent_id}/enable", headers=hdr_a, json={}).status_code == 409

    with pytest.raises(AgentConfigurationError, match="revoked"):
        resolve_authorized_agent_config(tenant_id=tenant_a, agent_id=agent_id, model_repo=repo, strict_mode=True)

    with pytest.raises(SessionOwnershipError):
        repo.reserve_agent_session(
            session_id=f"sid-rev-{suffix}",
            tenant_id=tenant_a,
            agent_id=agent_id,
            worker_id="w1",
            require_active_agent=True,
        )

    audit = client.get(f"/api/v1/agents/{agent_id}/audit", headers=hdr_a)
    assert audit.status_code == 200
    ops = [e["operation"] for e in audit.json()["events"]]
    assert "REVOKE" in ops and "CREATE" in ops and "UPDATE" in ops
    assert all(e["actor_id"] == "admin-a" and e["tenant_id"] == tenant_a for e in audit.json()["events"])
    assert "super-secret-value" not in audit.text

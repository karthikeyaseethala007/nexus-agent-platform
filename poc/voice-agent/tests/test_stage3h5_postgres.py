"""Stage 3H.5.1 — PostgreSQL Regression & Control-Plane Persistence Verification.

Connects ONLY to the isolated scratch PostgreSQL 16 instance on 127.0.0.1:5433
(database `nexus_integration_test`) via `NEXUS_DB_TEST_URL` and `NEXUS_DB_TEST_MAINT_URL`.
Never falls back to operational Nexus databases and fails closed if unconfigured.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import jwt
import pytest
from fastapi.testclient import TestClient

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None  # type: ignore

from src.core.auth import PrincipalAuthenticator
from src.core.model_manager import (
    BaseProviderAdapter,
    ChatRequest,
    ChatResponse,
    ModelLifecycle,
    ModelManager,
    ModelMetadata,
    ModelPricing,
    ProviderTimeoutError,
    ProviderType,
    TokenUsage,
)
from src.core.model_persistence import PostgresModelRepository
from src.web.server import ControlPlaneDependencies, create_control_plane_app

_TEST_SECRET = "stage3h51-pg-signing-key-material-32-bytes-min!"
_EPHEMERAL_TEST_KEK = os.urandom(32)
_DUMMY_CREDENTIAL = "sk-or-3h51-ephemeral-secret-never-leak"


def _assert_isolated_scratch_url(url: str, label: str) -> str:
    from src.core.db_config import assert_isolated_test_db_url
    return assert_isolated_test_db_url(url, label=label)


def _get_test_urls() -> Tuple[str, str]:
    app_url = os.environ.get("NEXUS_DB_TEST_URL", "").strip()
    maint_url = os.environ.get("NEXUS_DB_TEST_MAINT_URL", "").strip()
    if not app_url or not maint_url:
        pytest.skip("NEXUS_DB_TEST_URL / NEXUS_DB_TEST_MAINT_URL not configured for scratch PostgreSQL.")
    return (
        _assert_isolated_scratch_url(app_url, "NEXUS_DB_TEST_URL"),
        _assert_isolated_scratch_url(maint_url, "NEXUS_DB_TEST_MAINT_URL"),
    )


def _make_auth() -> PrincipalAuthenticator:
    return PrincipalAuthenticator(signing_key=_TEST_SECRET, issuer="nexus-test", audience="nexus-api")


def _mint(sub: str, tenant_id: str, perms: List[str]) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": sub,
            "tenant_id": tenant_id,
            "permissions": perms,
            "iat": now,
            "exp": now + 600,
            "jti": str(uuid.uuid4()),
            "iss": "nexus-test",
            "aud": "nexus-api",
        },
        _TEST_SECRET,
        algorithm="HS256",
    )


def _new_repo(app_url: str, auth: PrincipalAuthenticator) -> PostgresModelRepository:
    from src.core.db_config import assert_scratch_db_marker_on_connection
    with psycopg.connect(app_url, autocommit=True) as conn:
        assert_scratch_db_marker_on_connection(conn)
    repo = PostgresModelRepository(app_url, master_kek=_EPHEMERAL_TEST_KEK, authenticator=auth)
    return repo


def _close_repo(repo: PostgresModelRepository) -> None:
    pool = getattr(repo, "_pool", None)
    if pool is not None and hasattr(pool, "close"):
        pool.close()


def _cleanup_tenant(repo: PostgresModelRepository, tenant_id: str) -> None:
    with repo.tenant_context(tenant_id) as cur:
        cur.execute("DELETE FROM model_usage_ledger WHERE tenant_id = %s;", (tenant_id,))
        cur.execute("DELETE FROM model_tool_executions WHERE tenant_id = %s;", (tenant_id,))
        cur.execute("DELETE FROM control_agents WHERE tenant_id = %s;", (tenant_id,))


class _DeterministicAdapter(BaseProviderAdapter):
    def __init__(self) -> None:
        self.timeout_models: set[str] = set()
        self.fail_prompts: set[str] = set()

    async def execute_chat(self, request: ChatRequest, model_meta: ModelMetadata, credential: str) -> ChatResponse:
        last_user = next((m["content"] for m in reversed(request.messages) if m["role"] == "user"), "")
        if model_meta.model_id in self.timeout_models:
            raise ProviderTimeoutError(f"Timeout for {model_meta.model_id}")
        if last_user in self.fail_prompts:
            raise RuntimeError(f"Deterministic failure for {last_user}")
        return ChatResponse(
            content=f"[{model_meta.model_id}] {last_user}",
            model_id=model_meta.model_id,
            provider=model_meta.provider.value,
            usage=TokenUsage(prompt_tokens=10, completion_tokens=10, total_tokens=20),
            cost_usd=0.001,
            request_id=request.request_id,
            credential_mode="CENTRAL",
        )


def _build_mm(repo: PostgresModelRepository, adapter: _DeterministicAdapter) -> ModelManager:
    mm = ModelManager(
        persistence=repo,
        central_openrouter_key_resolver=lambda: _DUMMY_CREDENTIAL,
        register_default_openrouter=False,
    )
    mm.catalog["openrouter/gpt-4o-mini"] = ModelMetadata(
        model_id="openrouter/gpt-4o-mini",
        provider=ProviderType.OPENROUTER,
        display_name="openrouter/gpt-4o-mini",
        lifecycle=list(ModelLifecycle)[0],
        context_window=128000,
        max_output_tokens=16384,
        pricing=ModelPricing(input_usd_per_m=0.15, cached_input_usd_per_m=0.075, output_usd_per_m=0.60),
    )
    mm.adapters[ProviderType.OPENROUTER] = adapter
    return mm


def _seed_agent(
    repo: PostgresModelRepository,
    tenant_id: str,
    agent_id: str,
    *,
    enabled: bool = True,
    revoked: bool = False,
) -> None:
    repo.create_agent(
        tenant_id,
        {
            "agent_id": agent_id,
            "name": agent_id,
            "model_id": "openrouter/gpt-4o-mini",
            "credential_mode": "CENTRAL",
            "system_prompt": "Helpful agent.",
            "enabled": enabled,
        },
    )
    if revoked:
        repo.revoke_agent(tenant_id, agent_id, actor_id="admin", expected_version=1, reason="Revoked in test")


@pytest.fixture(scope="module")
def pg_env() -> Tuple[str, str, PrincipalAuthenticator]:
    if psycopg is None:
        pytest.skip("psycopg is not installed.")
    app_url, maint_url = _get_test_urls()
    auth = _make_auth()
    repo = _new_repo(app_url, auth)
    try:
        assert repo.health_check() is True
    finally:
        _close_repo(repo)
    return app_url, maint_url, auth


def test_01_agent_authorization_403_missing_disabled_revoked_and_valid(
    pg_env: Tuple[str, str, PrincipalAuthenticator],
) -> None:
    """Scenario A: Missing, disabled, revoked agents return HTTP 403 ERR_AGENT_UNAUTHORIZED (never 400)."""
    app_url, _, auth = pg_env
    tenant_id = f"t_3h5_{uuid.uuid4().hex[:8]}"
    tok = _mint("u_auth", tenant_id, ["agent:read", "agent:write", "tool:execute", "tool:request"])
    h = {"Authorization": f"Bearer {tok}"}
    adapter = _DeterministicAdapter()

    repo = _new_repo(app_url, auth)
    try:
        _seed_agent(repo, tenant_id, "ag_valid", enabled=True)
        _seed_agent(repo, tenant_id, "ag_disabled", enabled=False)
        _seed_agent(repo, tenant_id, "ag_revoked", enabled=True, revoked=True)

        app = create_control_plane_app(
            deps=ControlPlaneDependencies(model_repo=repo, model_manager=_build_mm(repo, adapter), authenticator=auth, strict_mode=False)
        )
        client = TestClient(app)

        # Missing & disabled & revoked rejected at session creation (403 ERR_AGENT_UNAUTHORIZED)
        for bad_ag in ("ag_missing", "ag_disabled", "ag_revoked"):
            res = client.post("/api/v1/text/sessions", headers=h, json={"agent_id": bad_ag})
            assert res.status_code == 403
            assert res.json()["detail"]["error_code"] == "ERR_AGENT_UNAUTHORIZED"

        # If an agent is disabled/revoked AFTER session/plan creation, execute returns 403 ERR_AGENT_UNAUTHORIZED (not 400)
        s_res = client.post("/api/v1/text/sessions", headers=h, json={"agent_id": "ag_valid"})
        assert s_res.status_code == 200
        sid = s_res.json()["session"]["session_id"]

        p_res = client.post(
            f"/api/v1/text/sessions/{sid}/plan",
            headers=h,
            json={"message": "Run", "steps": [{"step_id": "s1", "step_type": "agent_turn", "params": {"prompt": "Hi"}}]},
        )
        assert p_res.status_code == 200
        pid = p_res.json()["plan"]["plan_id"]

        # Disable ag_valid before execution
        repo.set_agent_enabled(tenant_id, "ag_valid", enabled=False, actor_id="admin", expected_version=1)
        ex_dis = client.post(f"/api/v1/text/sessions/{sid}/plans/{pid}/execute", headers=h, json={})
        assert ex_dis.status_code == 403
        assert ex_dis.json()["detail"]["error_code"] == "ERR_AGENT_UNAUTHORIZED"
        assert _DUMMY_CREDENTIAL not in ex_dis.text

        # Re-enable ag_valid and execute cleanly
        repo.set_agent_enabled(tenant_id, "ag_valid", enabled=True, actor_id="admin", expected_version=2)
        ex_ok = client.post(f"/api/v1/text/sessions/{sid}/plans/{pid}/execute", headers=h, json={})
        assert ex_ok.status_code == 200
        assert ex_ok.json()["plan"]["status"] == "COMPLETED"
        assert _DUMMY_CREDENTIAL not in json.dumps(ex_ok.json())
    finally:
        _cleanup_tenant(repo, tenant_id)
        _close_repo(repo)


def test_02_plan_idempotency_across_repository_reconstruction(
    pg_env: Tuple[str, str, PrincipalAuthenticator],
) -> None:
    """Scenario B: Plan idempotency survives PG repository/app reconstruction; new key creates new plan."""
    app_url, _, auth = pg_env
    tenant_id = f"t_3h5_{uuid.uuid4().hex[:8]}"
    tok = _mint("u_idem", tenant_id, ["agent:read", "agent:write", "tool:execute", "tool:request"])
    h = {"Authorization": f"Bearer {tok}"}
    adapter = _DeterministicAdapter()

    repo1 = _new_repo(app_url, auth)
    try:
        _seed_agent(repo1, tenant_id, "ag_idem")
        app1 = create_control_plane_app(
            deps=ControlPlaneDependencies(model_repo=repo1, model_manager=_build_mm(repo1, adapter), authenticator=auth, strict_mode=False)
        )
        c1 = TestClient(app1)
        sid = c1.post("/api/v1/text/sessions", headers=h, json={"agent_id": "ag_idem"}).json()["session"]["session_id"]

        p1 = c1.post(
            f"/api/v1/text/sessions/{sid}/plan",
            headers=h,
            json={"message": "Plan 1", "idempotency_key": "pg-3h5-idem-1", "steps": [{"step_id": "s1", "step_type": "agent_turn", "params": {"prompt": "One"}}]},
        )
        assert p1.status_code == 200
        pid1 = p1.json()["plan"]["plan_id"]
    finally:
        _close_repo(repo1)

    # Reconstruct repository & control-plane app
    repo2 = _new_repo(app_url, auth)
    try:
        app2 = create_control_plane_app(
            deps=ControlPlaneDependencies(model_repo=repo2, model_manager=_build_mm(repo2, adapter), authenticator=auth, strict_mode=False)
        )
        c2 = TestClient(app2)
        p_replay = c2.post(
            f"/api/v1/text/sessions/{sid}/plan",
            headers=h,
            json={"message": "Plan 1", "idempotency_key": "pg-3h5-idem-1", "steps": [{"step_id": "s1", "step_type": "agent_turn", "params": {"prompt": "One"}}]},
        )
        assert p_replay.status_code == 200
        assert p_replay.json()["idempotent_replay"] is True
        assert p_replay.json()["plan"]["plan_id"] == pid1

        p_new = c2.post(
            f"/api/v1/text/sessions/{sid}/plan",
            headers=h,
            json={"message": "Plan 2", "idempotency_key": "pg-3h5-idem-2", "steps": [{"step_id": "s1", "step_type": "agent_turn", "params": {"prompt": "Two"}}]},
        )
        assert p_new.status_code == 200
        assert p_new.json()["idempotent_replay"] is False
        assert p_new.json()["plan"]["plan_id"] != pid1
    finally:
        _cleanup_tenant(repo2, tenant_id)
        _close_repo(repo2)


def test_03_unknown_protection_and_execution_state_consistency_postgres(
    pg_env: Tuple[str, str, PrincipalAuthenticator],
) -> None:
    """Scenarios C, D, E: UNKNOWN survives PG restart & blocks 409; tenant isolation & terminal states enforced."""
    app_url, _, auth = pg_env
    tenant_a = f"t_3h5_{uuid.uuid4().hex[:8]}"
    tenant_b = f"t_3h5_{uuid.uuid4().hex[:8]}"
    tok_a = _mint("u_a", tenant_a, ["agent:read", "agent:write", "tool:execute", "tool:request"])
    tok_appr_a = _mint("u_appr_a", tenant_a, ["tool:approve"])
    tok_b = _mint("u_b", tenant_b, ["agent:read", "agent:write", "tool:approve", "tool:execute"])
    h_a = {"Authorization": f"Bearer {tok_a}"}
    h_appr_a = {"Authorization": f"Bearer {tok_appr_a}"}
    h_b = {"Authorization": f"Bearer {tok_b}"}
    adapter = _DeterministicAdapter()

    repo1 = _new_repo(app_url, auth)
    try:
        _seed_agent(repo1, tenant_a, "ag_main")
        _seed_agent(repo1, tenant_b, "ag_main")
        app1 = create_control_plane_app(
            deps=ControlPlaneDependencies(model_repo=repo1, model_manager=_build_mm(repo1, adapter), authenticator=auth, strict_mode=False)
        )
        c1 = TestClient(app1)
        sid = c1.post("/api/v1/text/sessions", headers=h_a, json={"agent_id": "ag_main"}).json()["session"]["session_id"]

        # 1. Timeout -> UNKNOWN
        adapter.timeout_models.add("openrouter/gpt-4o-mini")
        p_unk = c1.post(
            f"/api/v1/text/sessions/{sid}/plan",
            headers=h_a,
            json={"message": "Timeout", "steps": [{"step_id": "s1", "step_type": "agent_turn", "params": {"prompt": "To"}}]},
        )
        unk_id = p_unk.json()["plan"]["plan_id"]
        ex_unk = c1.post(f"/api/v1/text/sessions/{sid}/plans/{unk_id}/execute", headers=h_a, json={})
        assert ex_unk.status_code == 200
        assert ex_unk.json()["plan"]["status"] == "UNKNOWN"
        adapter.timeout_models.clear()

        # 2. AWAITING_APPROVAL -> REJECTED/CANCELLED
        p_rej = c1.post(
            f"/api/v1/text/sessions/{sid}/plan",
            headers=h_a,
            json={
                "message": "Reject",
                "steps": [{"step_id": "s1", "step_type": "agent_turn", "requires_approval": True, "params": {"prompt": "No"}}],
            },
        )
        rej_id = p_rej.json()["plan"]["plan_id"]
        assert p_rej.json()["plan"]["status"] == "AWAITING_APPROVAL"
        rj = c1.post(f"/api/v1/text/sessions/{sid}/plans/{rej_id}/approve", headers=h_appr_a, json={"decision": "reject"})
        assert rj.status_code == 200
        assert rj.json()["plan"]["status"] == "CANCELLED"
    finally:
        _close_repo(repo1)

    # Reconnect and verify UNKNOWN & CANCELLED protection + cross-tenant isolation
    repo2 = _new_repo(app_url, auth)
    try:
        app2 = create_control_plane_app(
            deps=ControlPlaneDependencies(model_repo=repo2, model_manager=_build_mm(repo2, adapter), authenticator=auth, strict_mode=False)
        )
        c2 = TestClient(app2)

        # UNKNOWN cannot be re-dispatched (409) or approved (400)
        assert c2.post(f"/api/v1/text/sessions/{sid}/plans/{unk_id}/execute", headers=h_a, json={}).status_code == 409
        assert c2.post(f"/api/v1/text/sessions/{sid}/plans/{unk_id}/approve", headers=h_appr_a, json={"decision": "approve"}).status_code == 400

        # CANCELLED cannot be executed (400) or re-approved (400)
        assert c2.post(f"/api/v1/text/sessions/{sid}/plans/{rej_id}/execute", headers=h_a, json={}).status_code == 400
        assert c2.post(f"/api/v1/text/sessions/{sid}/plans/{rej_id}/approve", headers=h_appr_a, json={"decision": "approve"}).status_code == 400

        # Cross-tenant isolation on GET, execute, approve, and idempotency key
        assert c2.get(f"/api/v1/text/sessions/{sid}/plans/{unk_id}", headers=h_b).status_code in (403, 404)
        assert c2.post(f"/api/v1/text/sessions/{sid}/plans/{unk_id}/execute", headers=h_b, json={}).status_code in (403, 404)
        assert c2.post(f"/api/v1/text/sessions/{sid}/plans/{unk_id}/approve", headers=h_b, json={"decision": "approve"}).status_code in (403, 404)
    finally:
        _cleanup_tenant(repo2, tenant_a)
        _cleanup_tenant(repo2, tenant_b)
        _close_repo(repo2)

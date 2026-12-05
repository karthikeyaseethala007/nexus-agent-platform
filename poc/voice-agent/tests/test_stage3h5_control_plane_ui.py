"""Stage 3H.5 — Authenticated Control-Plane & /platform UI Offline Acceptance Tests.

Tests the full authenticated user -> session -> agent -> ModelManager -> plan ->
approval/execution/UNKNOWN -> session end HTTP path via FastAPI TestClient and
verifies /platform static UI guards (pendingPlanIdemKey, UNKNOWN retry disable,
clearSessionState reset). Live browser acceptance remains blocked until secure
runtime configuration and local server startup authorization are provided.
"""

from __future__ import annotations

import json
import sys
import time
import uuid
from pathlib import Path

import jwt
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.core.auth import PrincipalAuthenticator
from src.core.model_manager import ProviderTimeoutError
from src.web.server import ControlPlaneDependencies, create_control_plane_app
from tests.test_stage3h4_real_agent_execution import (
    _RealRuntimeRepo,
    _StubExternalLLMAdapter,
    _build_real_model_manager,
)


def _mint(secret: str, sub: str, tenant_id: str, perms: list[str]) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": sub,
            "tenant_id": tenant_id,
            "permissions": perms,
            "iat": now,
            "exp": now + 300,
            "jti": str(uuid.uuid4()),
            "iss": "nexus-test",
            "aud": "nexus-api",
        },
        secret,
        algorithm="HS256",
    )


def test_authenticated_control_plane_journey_security_and_unknown_state() -> None:
    class _SessionRuntimeRepo(_RealRuntimeRepo):
        def reserve_agent_session(self, *, session_id: str, tenant_id: str, agent_id: str, worker_id: str, **kwargs: object) -> dict:
            rec = {
                "session_id": session_id,
                "tenant_id": tenant_id,
                "agent_id": agent_id,
                "worker_id": worker_id,
                "lifecycle_state": "ACTIVE",
            }
            self.sessions[f"{tenant_id}::{session_id}"] = rec
            return dict(rec)

    repo = _SessionRuntimeRepo()
    repo.put_agent("tenant_a", "agent_ok", model_id="openrouter/gpt-4o-mini")
    repo.put_agent("tenant_a", "agent_off", model_id="openrouter/gpt-4o-mini", enabled=False)
    repo.put_agent("tenant_b", "agent_b", model_id="openrouter/gpt-4o-mini")

    adapter = _StubExternalLLMAdapter()
    mm = _build_real_model_manager(repo, adapter)

    secret = "stage3h5-signing-key-material-32-bytes-minimum!!"
    auth = PrincipalAuthenticator(signing_key=secret, issuer="nexus-test", audience="nexus-api")
    tok_a = _mint(secret, "user_a", "tenant_a", ["agent:read", "agent:write", "tool:approve", "tool:execute", "tool:read"])
    tok_b = _mint(secret, "user_b", "tenant_b", ["agent:read", "agent:write", "tool:approve", "tool:execute", "tool:read"])
    h_a = {"Authorization": f"Bearer {tok_a}"}
    h_b = {"Authorization": f"Bearer {tok_b}"}

    app = create_control_plane_app(
        deps=ControlPlaneDependencies(model_repo=repo, model_manager=mm, authenticator=auth, strict_mode=False)
    )
    client = TestClient(app)

    # 1. Unauthenticated request rejected (401)
    assert client.post("/api/v1/text/sessions", json={"agent_id": "agent_ok"}).status_code == 401

    # 2. Tenant spoofing in body is rejected
    spoof = client.post("/api/v1/text/sessions", headers=h_a, json={"agent_id": "agent_ok", "tenant_id": "tenant_b"})
    assert spoof.status_code == 403

    # 3. Create session -> plan -> execute -> end
    s_res = client.post("/api/v1/text/sessions", headers=h_a, json={"agent_id": "agent_ok"})
    assert s_res.status_code == 200
    sid = s_res.json()["session"]["session_id"]

    p_res = client.post(
        f"/api/v1/text/sessions/{sid}/plan",
        headers=h_a,
        json={
            "message": "Run turn",
            "idempotency_key": "ui-plan-idem-1",
            "steps": [{"step_id": "s1", "step_type": "agent_turn", "params": {"prompt": "Verify 3H.5"}}],
        },
    )
    assert p_res.status_code == 200
    pid = p_res.json()["plan"]["plan_id"]

    # Idempotent replay returns same plan_id
    p_replay = client.post(
        f"/api/v1/text/sessions/{sid}/plan",
        headers=h_a,
        json={
            "message": "Run turn",
            "idempotency_key": "ui-plan-idem-1",
            "steps": [{"step_id": "s1", "step_type": "agent_turn", "params": {"prompt": "Verify 3H.5"}}],
        },
    )
    assert p_replay.status_code == 200
    assert p_replay.json()["idempotent_replay"] is True
    assert p_replay.json()["plan"]["plan_id"] == pid

    # Cross-tenant access rejected
    assert client.get(f"/api/v1/text/sessions/{sid}/plans/{pid}", headers=h_b).status_code in (403, 404)
    assert client.post(f"/api/v1/text/sessions/{sid}/plans/{pid}/execute", headers=h_b, json={}).status_code in (403, 404)

    ex_res = client.post(f"/api/v1/text/sessions/{sid}/plans/{pid}/execute", headers=h_a, json={})
    assert ex_res.status_code == 200
    plan_json = ex_res.json()["plan"]
    assert plan_json["status"] == "COMPLETED"
    assert "sk-or-test-ephemeral-secret-do-not-leak" not in json.dumps(plan_json)

    # 4. Provider timeout transitions to UNKNOWN and blocks ordinary re-dispatch (409)
    adapter.timeout_models.add("openrouter/gpt-4o-mini")
    p_unk = client.post(
        f"/api/v1/text/sessions/{sid}/plan",
        headers=h_a,
        json={"message": "Timeout", "steps": [{"step_id": "s1", "step_type": "agent_turn", "params": {"prompt": "Timeout"}}]},
    )
    unk_id = p_unk.json()["plan"]["plan_id"]
    unk_ex = client.post(f"/api/v1/text/sessions/{sid}/plans/{unk_id}/execute", headers=h_a, json={})
    assert unk_ex.status_code == 200
    assert unk_ex.json()["plan"]["status"] == "UNKNOWN"
    adapter.timeout_models.clear()

    re_ex = client.post(f"/api/v1/text/sessions/{sid}/plans/{unk_id}/execute", headers=h_a, json={})
    assert re_ex.status_code == 409

    # 5. Disabled agent rejected (403)
    repo.sessions["tenant_a::sess_disabled"] = {"session_id": "sess_disabled", "tenant_id": "tenant_a", "agent_id": "agent_off"}
    p_off = client.post(
        "/api/v1/text/sessions/sess_disabled/plan",
        headers=h_a,
        json={"message": "Hi", "steps": [{"step_id": "s1", "step_type": "agent_turn", "params": {"prompt": "Hi"}}]},
    )
    assert p_off.status_code == 200
    off_ex = client.post(f"/api/v1/text/sessions/sess_disabled/plans/{p_off.json()['plan']['plan_id']}/execute", headers=h_a, json={})
    assert off_ex.status_code == 403


def test_platform_static_ui_unknown_guard_and_idempotency_hooks() -> None:
    html = (ROOT / "src" / "web" / "static" / "platform.html").read_text(encoding="utf-8")
    js = (ROOT / "src" / "web" / "static" / "platform.js").read_text(encoding="utf-8")

    for elem in ("plan-id-input", "plan-status-summary", "btn-chat-create-plan", "btn-chat-inspect-plan", "btn-chat-approve-plan", "btn-chat-reject-plan", "btn-chat-execute-plan"):
        assert elem in html

    assert "pendingPlanIdemKey" in js
    assert "state.pendingPlanIdemKey = null;" in js
    assert "Reconciliation required: ordinary retry disabled" in js
    assert "execBtn.disabled = terminalOrAmbiguous" in js
    assert "approveBtn.disabled = terminalOrAmbiguous" in js
    assert "rejectBtn.disabled = terminalOrAmbiguous" in js
    assert 'if ($("btn-chat-execute-plan")) $("btn-chat-execute-plan").disabled = false;' in js
    assert "401" in js and "clearSessionState" in js

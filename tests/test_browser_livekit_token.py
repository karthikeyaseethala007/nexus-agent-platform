"""
Browser LiveKit Token Issuance & Authorization Tests.
Covers:
- Valid authenticated token issuance bound to an authorized session & room.
- Missing authentication (401).
- Invalid or expired JWT (401).
- Unknown tenant / cross-tenant access (403/404).
- Unknown or disabled agent (403).
- Missing/invalid LiveKit credentials (500, no secret leak).
- Browser static JS (`app.js`) has no hardcoded bogus token or hardcoded room.
"""

from __future__ import annotations

import secrets
import time
import uuid
from pathlib import Path

import jwt as pyjwt
import pytest
from fastapi.testclient import TestClient

from src.core.auth import InMemoryJTIRevocationStore, PrincipalAuthenticator
from src.core.model_manager import ExecutionMode, ModelManager
from src.core.model_persistence import PostgresModelRepository
from src.core.pricing_catalogue import PricingCatalogue
from src.core.schema_migrations import apply_schema_migrations
from src.speech.mock_speech import MockSTT, MockTTS
from src.telephony.persistence import PostgresTelephonyRepository
from src.web.server import ControlPlaneDependencies, _tenant_room_prefix, create_control_plane_app


def _mint_jwt(signing_key: str, *, tenant_id: str, issuer: str, audience: str, sub: str = "caller-1", exp_offset: int = 300) -> str:
    now = int(time.time())
    return pyjwt.encode(
        {
            "sub": sub,
            "tenant_id": tenant_id,
            "permissions": ["voice:session:create", "voice:read", "agents:read", "agents:write"],
            "iss": issuer,
            "aud": audience,
            "iat": now,
            "exp": now + exp_offset,
            "jti": uuid.uuid4().hex,
        },
        signing_key,
        algorithm="HS256",
    )


def _make_client(monkeypatch, migration_url: str, runtime_url: str, maintenance_url: str):
    apply_schema_migrations(migration_url)
    signing_key = secrets.token_hex(32)
    monkeypatch.setenv("LIVEKIT_URL", "ws://127.0.0.1:7880")
    monkeypatch.setenv("LIVEKIT_API_KEY", "devkey")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "secret-for-test-only-0123456789abcdef")

    rev = InMemoryJTIRevocationStore()
    auth = PrincipalAuthenticator(signing_key=signing_key, revocation_store=rev)
    m_repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=auth)
    t_repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maintenance_url, crypto_engine=m_repo.crypto)
    mm = ModelManager(persistence=m_repo, pricing_catalogue=PricingCatalogue(), execution_mode=ExecutionMode.MOCK_ALLOWED)

    deps = ControlPlaneDependencies(
        authenticator=auth,
        model_repo=m_repo,
        telephony_repo=t_repo,
        model_manager=mm,
        stt_factory=lambda: MockSTT(),
        tts_factory=lambda: MockTTS(),
        strict_mode=False,
    )
    app = create_control_plane_app(deps=deps, enable_dev_simulation=False, mount_static_ui=True)
    return TestClient(app), m_repo, signing_key, auth


@pytest.mark.integration
def test_browser_token_authorization_and_fail_closed_checks(monkeypatch, migration_url, runtime_url, maintenance_url):
    client, repo, signing_key, auth = _make_client(monkeypatch, migration_url, runtime_url, maintenance_url)
    suffix = uuid.uuid4().hex[:8]
    tenant_a = f"tenant-tok-a-{suffix}"
    tenant_b = f"tenant-tok-b-{suffix}"
    agent_a = f"agent-tok-a-{suffix}"
    wid_a = f"worker-tok-a-{suffix}"
    sid_a = f"vs-tok-a-{suffix}"

    repo.upsert_agent(
        tenant_a,
        {"agent_id": agent_a, "name": "TokA", "model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True},
    )
    repo.register_worker(worker_id=wid_a, tenant_id=tenant_a, runtime_instance_id="inst-a", max_capacity=5)
    repo.assign_session_to_worker(session_id=sid_a, tenant_id=tenant_a, agent_id=agent_a, worker_id=wid_a)
    expected_room = f"{_tenant_room_prefix(tenant_a)}{sid_a}"

    jwt_a = _mint_jwt(signing_key, tenant_id=tenant_a, issuer=auth.issuer, audience=auth.audience)
    jwt_b = _mint_jwt(signing_key, tenant_id=tenant_b, issuer=auth.issuer, audience=auth.audience)

    # 1. Valid authenticated token issuance bound to authorized session & room
    res_ok = client.get(
        f"/api/token?session_id={sid_a}&room={expected_room}",
        headers={"Authorization": f"Bearer {jwt_a}"},
    )
    assert res_ok.status_code == 200, res_ok.text
    body = res_ok.json()
    assert body["room"] == expected_room
    assert body["url"] == "ws://127.0.0.1:7880"
    decoded_lk = pyjwt.decode(body["token"], "secret-for-test-only-0123456789abcdef", algorithms=["HS256"])
    assert decoded_lk["video"]["room"] == expected_room
    assert decoded_lk["video"]["roomJoin"] is True

    # 2. Missing authentication -> 401
    res_noauth = client.get(f"/api/token?session_id={sid_a}")
    assert res_noauth.status_code == 401

    # 3. Invalid / legacy static token & expired JWT -> 401
    res_bad = client.get("/api/token?room=nexus-voice-demo", headers={"X-Nexus-Auth": "nexus-dev-authorized-token-2026"})
    assert res_bad.status_code == 401
    expired_jwt = _mint_jwt(signing_key, tenant_id=tenant_a, issuer=auth.issuer, audience=auth.audience, exp_offset=-60)
    res_exp = client.get(f"/api/token?session_id={sid_a}", headers={"Authorization": f"Bearer {expired_jwt}"})
    assert res_exp.status_code == 401

    # 4 & 6. Unknown tenant / cross-tenant access -> 404 / 403
    res_cross = client.get(f"/api/token?session_id={sid_a}", headers={"Authorization": f"Bearer {jwt_b}"})
    assert res_cross.status_code == 404
    res_cross_room = client.get(f"/api/token?room={expected_room}", headers={"Authorization": f"Bearer {jwt_b}"})
    assert res_cross_room.status_code == 403

    # 5. Disabled agent -> 403 ERR_AGENT_UNAUTHORIZED
    repo.upsert_agent(
        tenant_a,
        {"agent_id": agent_a, "name": "TokA", "model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": False},
    )
    res_disabled = client.get(f"/api/token?session_id={sid_a}", headers={"Authorization": f"Bearer {jwt_a}"})
    assert res_disabled.status_code == 403
    assert res_disabled.json()["detail"]["error_code"] == "ERR_AGENT_UNAUTHORIZED"

    # Re-enable agent for LiveKit credential check
    repo.upsert_agent(
        tenant_a,
        {"agent_id": agent_a, "name": "TokA", "model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True},
    )

    # 7. Missing/invalid LiveKit credentials -> 500 ERR_LIVEKIT_UNCONFIGURED (no secret leak)
    monkeypatch.delenv("LIVEKIT_API_SECRET", raising=False)
    res_nolk = client.get(f"/api/token?session_id={sid_a}", headers={"Authorization": f"Bearer {jwt_a}"})
    assert res_nolk.status_code == 500
    assert res_nolk.json()["detail"]["error_code"] == "ERR_LIVEKIT_UNCONFIGURED"
    assert "devkey" not in res_nolk.text


def test_browser_app_js_has_no_hardcoded_credentials_or_static_room():
    """8. Browser frontend JS must not contain hardcoded auth tokens or hardcoded rooms."""
    app_js = Path(__file__).parent.parent / "poc" / "voice-agent" / "src" / "web" / "static" / "app.js"
    text = app_js.read_text(encoding="utf-8")
    assert "nexus-dev-authorized-token-2026" not in text
    assert "nexus-voice-demo" not in text
    assert "Authorization" in text
    assert "/api/v1/sessions" in text
    assert "/api/token" in text

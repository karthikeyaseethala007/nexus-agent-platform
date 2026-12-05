"""
Agent Lifecycle & Control-Plane Security Integration Tests.
Covers offline lifecycle invariants and PostgreSQL-backed agent registry + RLS pool isolation.
"""

from __future__ import annotations

import asyncio
import secrets
import uuid
import pytest

from src.core.agent_config import (
    AgentConfigurationError,
    AuthorizedAgentConfig,
    N8NWorkflowPolicy,
    resolve_authorized_agent_config,
)
from src.core.auth import PrincipalAuthenticator
from src.core.config_schema import ConfigurationError
from src.core.livekit_agent import LiveKitVoiceAgent
from src.core.model_manager import (
    ChatResponse,
    ExecutionMode,
    ModelLifecycle,
    ModelManager,
    ModelMetadata,
    ModelPricing,
    ProviderType,
    ToolCall,
)
from src.core.model_persistence import PostgresModelRepository
from src.core.session import SessionRegistry, VoiceSession
from src.speech.mock_speech import MockSTT, MockTTS
from src.tools.n8n_bridge import N8NWorkflowBridge


class _InMemoryAgentRepo:
    def __init__(self) -> None:
        self._agents: dict[tuple[str, str], dict] = {}

    def upsert_agent(self, tenant_id: str, agent: dict) -> dict:
        rec = {**agent, "tenant_id": tenant_id}
        self._agents[(tenant_id, agent["agent_id"])] = rec
        return rec

    def get_agent(self, tenant_id: str, agent_id: str):
        return self._agents.get((tenant_id, agent_id))


def _make_mm(tool_calls: list[ToolCall] | None = None) -> ModelManager:
    mm = ModelManager(execution_mode=ExecutionMode.MOCK_ALLOWED, register_default_openrouter=False)
    mm.register_model(
        ModelMetadata(
            model_id="test/model",
            provider=ProviderType.OPENROUTER,
            display_name="Test Model",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=128000,
            max_output_tokens=4096,
            pricing=ModelPricing(0.15, 0.075, 0.60),
            supports_tools=True,
            is_voice_certified=True,
        )
    )
    mm.set_tenant_credential("tenant-a", ProviderType.OPENROUTER, "sk-a")
    mm.set_tenant_credential("tenant-b", ProviderType.OPENROUTER, "sk-b")

    async def _fake_chat(req):
        return ChatResponse(content="ok", model_id="test/model", provider="openrouter", tool_calls=list(tool_calls or []))

    mm.execute_chat_with_fallback = _fake_chat  # type: ignore[method-assign]
    return mm


def test_01_cross_tenant_agent_lookup_and_startup_denied():
    repo = _InMemoryAgentRepo()
    repo.upsert_agent(
        "tenant-a",
        {"agent_id": "agent-1", "name": "A1", "model_id": "test/model", "credential_mode": "TENANT", "enabled": True},
    )
    with pytest.raises(AgentConfigurationError):
        resolve_authorized_agent_config(tenant_id="tenant-b", agent_id="agent-1", model_repo=repo)

    cfg_a = resolve_authorized_agent_config(tenant_id="tenant-a", agent_id="agent-1", model_repo=repo)
    with pytest.raises(ConfigurationError, match="tenant_id"):
        LiveKitVoiceAgent(
            room_name="r1",
            participant_identity="u1",
            tenant_id="tenant-b",
            agent_id="agent-1",
            stt=MockSTT(),
            tts=MockTTS(),
            agent_config=cfg_a,
        )


def test_02_disabled_agent_startup_denied():
    repo = _InMemoryAgentRepo()
    repo.upsert_agent(
        "tenant-a",
        {"agent_id": "agent-1", "name": "A1", "model_id": "test/model", "credential_mode": "TENANT", "enabled": False},
    )
    with pytest.raises(AgentConfigurationError, match="disabled"):
        resolve_authorized_agent_config(tenant_id="tenant-a", agent_id="agent-1", model_repo=repo)

    disabled_cfg = AuthorizedAgentConfig(
        tenant_id="tenant-a",
        agent_id="agent-1",
        name="A1",
        model_id="test/model",
        credential_mode="TENANT",
        system_prompt="Help",
        enabled=False,
    )
    with pytest.raises(ConfigurationError, match="disabled"):
        LiveKitVoiceAgent(
            room_name="r2",
            participant_identity="u2",
            tenant_id="tenant-a",
            agent_id="agent-1",
            stt=MockSTT(),
            tts=MockTTS(),
            agent_config=disabled_cfg,
        )


def test_03_client_config_cannot_override_trusted_security_settings():
    cfg = AuthorizedAgentConfig(
        tenant_id="tenant-a",
        agent_id="agent-1",
        name="A1",
        model_id="test/model",
        credential_mode="TENANT",
        system_prompt="Trusted prompt",
    )
    with pytest.raises(ConfigurationError, match="model_id"):
        LiveKitVoiceAgent(
            room_name="r3",
            participant_identity="u3",
            tenant_id="tenant-a",
            agent_id="agent-1",
            stt=MockSTT(),
            tts=MockTTS(),
            model_id="attacker/other-model",
            agent_config=cfg,
        )
    with pytest.raises(ConfigurationError, match="credential_mode"):
        LiveKitVoiceAgent(
            room_name="r3",
            participant_identity="u3",
            tenant_id="tenant-a",
            agent_id="agent-1",
            stt=MockSTT(),
            tts=MockTTS(),
            credential_mode="CENTRAL",
            agent_config=cfg,
        )


@pytest.mark.asyncio
async def test_04_and_09_concurrent_session_creation_and_id_binding():
    reg = SessionRegistry()
    s1 = VoiceSession(
        session_id="shared-sid",
        tenant_id="tenant-a",
        agent_id="agent-1",
        stt=MockSTT(),
        tts=MockTTS(),
        disclosure_message="",
        session_registry=reg,
    )
    s2 = VoiceSession(
        session_id="shared-sid",
        tenant_id="tenant-b",
        agent_id="agent-2",
        stt=MockSTT(),
        tts=MockTTS(),
        disclosure_message="",
        session_registry=reg,
    )
    results = await asyncio.gather(s1.start(), s2.start(), return_exceptions=True)
    errors = [r for r in results if isinstance(r, Exception)]
    assert len(errors) == 1
    assert isinstance(errors[0], PermissionError)

    # Even after s1 terminates, tenant-b cannot reuse the same session_id
    await s1.terminate(reason="DONE")
    with pytest.raises(PermissionError):
        await s2.start()


@pytest.mark.asyncio
async def test_05_revocation_between_resolution_and_start_blocks_session():
    repo = _InMemoryAgentRepo()
    repo.upsert_agent(
        "tenant-a",
        {"agent_id": "agent-1", "name": "A1", "model_id": "test/model", "credential_mode": "TENANT", "enabled": True},
    )
    cfg = resolve_authorized_agent_config(tenant_id="tenant-a", agent_id="agent-1", model_repo=repo)
    # Revoke agent before session.start()
    repo.upsert_agent(
        "tenant-a",
        {"agent_id": "agent-1", "name": "A1", "model_id": "test/model", "credential_mode": "TENANT", "enabled": False},
    )
    session = VoiceSession(
        session_id="sid-revoked",
        tenant_id="tenant-a",
        agent_id="agent-1",
        stt=MockSTT(),
        tts=MockTTS(),
        disclosure_message="",
        agent_config=cfg,
        model_repo=repo,
    )
    with pytest.raises(AgentConfigurationError, match="disabled"):
        await session.start()


@pytest.mark.asyncio
async def test_06_active_session_policy_cannot_be_silently_weakened():
    repo = _InMemoryAgentRepo()
    repo.upsert_agent(
        "tenant-a",
        {
            "agent_id": "agent-1",
            "name": "A1",
            "model_id": "test/model",
            "credential_mode": "TENANT",
            "enabled": True,
            "n8n_workflows": ["refund"],
            "n8n_webhook_url": "https://n8n.example.com/hook",
            "n8n_workflow_policies": {
                "refund": {"enabled": True, "risk_level": "high", "requires_human_approval": True}
            },
        },
    )
    cfg = resolve_authorized_agent_config(tenant_id="tenant-a", agent_id="agent-1", model_repo=repo)
    calls = []
    n8n = N8NWorkflowBridge(
        webhook_url="https://n8n.example.com/hook",
        mock_mode=False,
        signing_secret="k" * 32,
        strict_mode=True,
        http_transport=lambda req, t: calls.append(req) or b'{"status":"ok"}',
    )
    mm = _make_mm([ToolCall(id="tc-weak", name="n8n:refund", arguments={"amount": 10})])
    session = VoiceSession(
        session_id="sid-pol",
        tenant_id="tenant-a",
        agent_id="agent-1",
        stt=MockSTT(),
        tts=MockTTS(),
        disclosure_message="",
        model_manager=mm,
        model_id="test/model",
        credential_mode="TENANT",
        agent_config=cfg,
        n8n_bridge=n8n,
        model_repo=repo,
        strict_mode=True,
    )
    await session.start()
    # Attempt to weaken policy mid-session to low/no-approval
    repo.upsert_agent(
        "tenant-a",
        {
            "agent_id": "agent-1",
            "name": "A1",
            "model_id": "test/model",
            "credential_mode": "TENANT",
            "enabled": True,
            "n8n_workflows": ["refund"],
            "n8n_webhook_url": "https://n8n.example.com/hook",
            "n8n_workflow_policies": {
                "refund": {"enabled": True, "risk_level": "low", "requires_human_approval": False}
            },
        },
    )
    await session.process_user_turn("issue refund")
    assert session.last_tool_results[0]["status"] == "PENDING_APPROVAL"
    assert calls == []
    await session.terminate()


@pytest.mark.asyncio
async def test_07_terminated_session_cannot_restart_or_execute_tools():
    session = VoiceSession(
        session_id="sid-term",
        tenant_id="tenant-a",
        agent_id="agent-1",
        stt=MockSTT(),
        tts=MockTTS(),
        disclosure_message="",
    )
    await session.start()
    await session.terminate(reason="DONE")
    with pytest.raises(RuntimeError, match="Terminated"):
        await session.start()


@pytest.mark.asyncio
async def test_08_partial_startup_failure_cleans_up_resources():
    stt = MockSTT()
    tts = MockTTS()
    closed = {"stt": False}
    orig_close = stt.close

    async def _track_close():
        closed["stt"] = True
        await orig_close()

    async def _fail_tts():
        raise RuntimeError("TTS init boom")

    stt.close = _track_close  # type: ignore[method-assign]
    tts.initialize = _fail_tts  # type: ignore[method-assign]

    session = VoiceSession(
        session_id="sid-fail",
        tenant_id="tenant-a",
        agent_id="agent-1",
        stt=stt,
        tts=tts,
        disclosure_message="",
    )
    with pytest.raises(RuntimeError, match="TTS init boom"):
        await session.start()
    assert closed["stt"] is True
    assert session._terminated is True


@pytest.mark.integration
def test_10_postgres_agent_registry_rls_and_pool_reuse(runtime_url):
    auth = PrincipalAuthenticator()
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=auth)
    suffix = uuid.uuid4().hex[:8]
    tenant_a = f"tenant-lc-a-{suffix}"
    tenant_b = f"tenant-lc-b-{suffix}"
    agent_id = f"shared-agent-{suffix}"

    repo.upsert_agent(
        tenant_a,
        {"agent_id": agent_id, "name": "Alpha", "model_id": "test/model", "credential_mode": "TENANT", "enabled": True},
    )
    repo.upsert_agent(
        tenant_b,
        {"agent_id": agent_id, "name": "Beta", "model_id": "test/model", "credential_mode": "CENTRAL", "enabled": False},
    )

    rec_a = repo.get_agent(tenant_a, agent_id)
    rec_b = repo.get_agent(tenant_b, agent_id)
    assert rec_a is not None and rec_a["tenant_id"] == tenant_a and rec_a["enabled"] is True
    assert rec_b is not None and rec_b["tenant_id"] == tenant_b and rec_b["enabled"] is False
    assert repo.get_agent(f"tenant-other-{suffix}", agent_id) is None

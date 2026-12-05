"""
Distributed Session Ownership & Fail-Closed Runtime Construction Tests.
Covers RuntimeConstructionMode, PostgreSQL agent_session_ownership RLS, and lifecycle races.
"""

from __future__ import annotations

import asyncio
import secrets
import uuid
import pytest

from src.core.agent_config import AuthorizedAgentConfig
from src.core.auth import PrincipalAuthenticator
from src.core.config_schema import ConfigurationError, RuntimeConstructionMode
from src.core.livekit_agent import LiveKitVoiceAgent
from src.core.model_persistence import PostgresModelRepository, SessionOwnershipError
from src.core.schema_migrations import apply_schema_migrations
from src.core.session import VoiceSession
from src.speech.base import BaseSTT, BaseTTS
from src.speech.mock_speech import MockSTT, MockTTS


class _NonMockStubSTT(BaseSTT):
    def __init__(self, fail_init: bool = False):
        self.fail_init = fail_init
        self.initialized = False
        self.closed = False

    async def initialize(self) -> None:
        if self.fail_init:
            raise RuntimeError("STT init failed")
        self.initialized = True

    async def push_audio(self, chunk: bytes) -> None:
        pass

    async def stream_results(self):
        if False:
            yield None

    async def close(self) -> None:
        self.closed = True


class _NonMockStubTTS(BaseTTS):
    def __init__(self, fail_init: bool = False):
        self.fail_init = fail_init
        self.initialized = False
        self.closed = False

    async def initialize(self) -> None:
        if self.fail_init:
            raise RuntimeError("TTS init failed")
        self.initialized = True

    async def synthesize_stream(self, text: str):
        if False:
            yield None

    async def interrupt(self) -> None:
        pass

    async def close(self) -> None:
        self.closed = True


def test_01_production_mode_fails_closed_without_required_dependencies(monkeypatch):
    cfg = AuthorizedAgentConfig(
        tenant_id="tenant-a",
        agent_id="agent-1",
        name="A1",
        model_id="test/model",
        credential_mode="TENANT",
        system_prompt="Help",
    )
    # Missing agent_config
    with pytest.raises(ConfigurationError, match="AuthorizedAgentConfig"):
        VoiceSession(
            session_id="s1",
            tenant_id="tenant-a",
            agent_id="agent-1",
            stt=_NonMockStubSTT(),
            tts=_NonMockStubTTS(),
            runtime_mode=RuntimeConstructionMode.PRODUCTION,
        )
    # Missing model_repo
    with pytest.raises(ConfigurationError, match="model_repo"):
        LiveKitVoiceAgent(
            room_name="r1",
            participant_identity="u1",
            tenant_id="tenant-a",
            agent_id="agent-1",
            stt=_NonMockStubSTT(),
            tts=_NonMockStubTTS(),
            agent_config=cfg,
            runtime_mode=RuntimeConstructionMode.PRODUCTION,
        )
    # Missing PostgreSQL session_ownership_store
    class _RepoNoOwnership:
        def get_agent(self, t, a):
            return {"tenant_id": t, "agent_id": a, "enabled": True}

    with pytest.raises(ConfigurationError, match="session_ownership_store"):
        VoiceSession(
            session_id="s1",
            tenant_id="tenant-a",
            agent_id="agent-1",
            stt=_NonMockStubSTT(),
            tts=_NonMockStubTTS(),
            agent_config=cfg,
            model_repo=_RepoNoOwnership(),
            runtime_mode=RuntimeConstructionMode.PRODUCTION,
        )

    # TEST_INJECTED rejected in production environment
    monkeypatch.setenv("NEXUS_ENV", "production")
    with pytest.raises(ConfigurationError, match="TEST_INJECTED"):
        VoiceSession(
            session_id="s1",
            tenant_id="tenant-a",
            agent_id="agent-1",
            stt=_NonMockStubSTT(),
            tts=_NonMockStubTTS(),
            runtime_mode=RuntimeConstructionMode.TEST_INJECTED,
        )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_02_concurrent_workers_cannot_reserve_same_session_id(migration_url, runtime_url):
    apply_schema_migrations(migration_url)
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=PrincipalAuthenticator())
    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-conc-{suffix}"
    agent_id = f"agent-{suffix}"
    sid = f"sid-conc-{suffix}"

    repo.upsert_agent(
        tenant,
        {"agent_id": agent_id, "name": "A", "model_id": "test/model", "credential_mode": "TENANT", "enabled": True},
    )

    async def _try_reserve(worker: str):
        return await asyncio.to_thread(
            repo.reserve_agent_session,
            session_id=sid,
            tenant_id=tenant,
            agent_id=agent_id,
            worker_id=worker,
            require_active_agent=True,
        )

    results = await asyncio.gather(_try_reserve("worker-1"), _try_reserve("worker-2"), return_exceptions=True)
    successes = [r for r in results if isinstance(r, dict)]
    failures = [r for r in results if isinstance(r, SessionOwnershipError)]
    assert len(successes) == 1
    assert len(failures) == 1


@pytest.mark.integration
def test_03_cross_tenant_session_id_uniqueness_and_rls_isolation(migration_url, runtime_url):
    apply_schema_migrations(migration_url)
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=PrincipalAuthenticator())
    suffix = uuid.uuid4().hex[:8]
    tenant_a = f"tenant-a-{suffix}"
    tenant_b = f"tenant-b-{suffix}"
    sid = f"sid-global-{suffix}"

    repo.upsert_agent(tenant_a, {"agent_id": "a1", "name": "A", "model_id": "m", "credential_mode": "TENANT", "enabled": True})
    repo.upsert_agent(tenant_b, {"agent_id": "b1", "name": "B", "model_id": "m", "credential_mode": "TENANT", "enabled": True})

    repo.reserve_agent_session(session_id=sid, tenant_id=tenant_a, agent_id="a1", worker_id="w1", require_active_agent=True)

    # Tenant B cannot read Tenant A's ownership record (RLS) and cannot reserve the same session_id (PK)
    assert repo.get_agent_session_ownership(session_id=sid, tenant_id=tenant_b) is None
    with pytest.raises(SessionOwnershipError):
        repo.reserve_agent_session(session_id=sid, tenant_id=tenant_b, agent_id="b1", worker_id="w2", require_active_agent=True)

    # Connection pool reuse back to tenant_a still sees tenant_a's row cleanly
    rec_a = repo.get_agent_session_ownership(session_id=sid, tenant_id=tenant_a)
    assert rec_a is not None and rec_a["tenant_id"] == tenant_a


@pytest.mark.integration
def test_04_and_05_revocation_at_reservation_and_before_activation_fails_closed(migration_url, runtime_url):
    apply_schema_migrations(migration_url)
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=PrincipalAuthenticator())
    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-rev-{suffix}"
    agent_id = f"agent-{suffix}"

    # Disabled agent cannot reserve
    repo.upsert_agent(tenant, {"agent_id": agent_id, "name": "A", "model_id": "m", "credential_mode": "TENANT", "enabled": False})
    with pytest.raises(SessionOwnershipError, match="disabled"):
        repo.reserve_agent_session(
            session_id=f"sid-dis-{suffix}",
            tenant_id=tenant,
            agent_id=agent_id,
            worker_id="w1",
            require_active_agent=True,
        )

    # Agent enabled at reserve, disabled before activate -> activate fails closed
    repo.upsert_agent(tenant, {"agent_id": agent_id, "name": "A", "model_id": "m", "credential_mode": "TENANT", "enabled": True})
    sid = f"sid-race-{suffix}"
    repo.reserve_agent_session(session_id=sid, tenant_id=tenant, agent_id=agent_id, worker_id="w1", require_active_agent=True)
    repo.upsert_agent(tenant, {"agent_id": agent_id, "name": "A", "model_id": "m", "credential_mode": "TENANT", "enabled": False})
    with pytest.raises(SessionOwnershipError, match="disabled"):
        repo.activate_agent_session(
            session_id=sid,
            tenant_id=tenant,
            agent_id=agent_id,
            worker_id="w1",
            expected_generation=1,
            require_active_agent=True,
        )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_06_07_08_production_session_lifecycle_startup_failure_and_idempotent_termination(migration_url, runtime_url):
    apply_schema_migrations(migration_url)
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=PrincipalAuthenticator())
    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-prod-{suffix}"
    agent_id = f"agent-{suffix}"

    repo.upsert_agent(tenant, {"agent_id": agent_id, "name": "A", "model_id": "test/model", "credential_mode": "TENANT", "enabled": True})
    cfg = AuthorizedAgentConfig(
        tenant_id=tenant,
        agent_id=agent_id,
        name="A",
        model_id="test/model",
        credential_mode="TENANT",
        system_prompt="Help",
    )

    # Startup failure marks ownership FAILED and prevents reuse
    sid_fail = f"sid-fail-{suffix}"
    stt = _NonMockStubSTT()
    tts_fail = _NonMockStubTTS(fail_init=True)
    s_fail = VoiceSession(
        session_id=sid_fail,
        tenant_id=tenant,
        agent_id=agent_id,
        stt=stt,
        tts=tts_fail,
        disclosure_message="",
        agent_config=cfg,
        model_repo=repo,
        runtime_mode=RuntimeConstructionMode.PRODUCTION,
        worker_id="w-prod-1",
        session_ownership_store=repo,
    )
    with pytest.raises(RuntimeError, match="TTS init failed"):
        await s_fail.start()
    assert stt.closed is True
    rec_fail = repo.get_agent_session_ownership(session_id=sid_fail, tenant_id=tenant)
    assert rec_fail is not None and rec_fail["lifecycle_state"] == "FAILED"
    with pytest.raises(SessionOwnershipError):
        repo.reserve_agent_session(session_id=sid_fail, tenant_id=tenant, agent_id=agent_id, worker_id="w-prod-2")

    # Happy path PRODUCTION lifecycle: RESERVED -> ACTIVE -> TERMINATED (idempotent), no reuse
    sid_ok = f"sid-ok-{suffix}"
    s_ok = VoiceSession(
        session_id=sid_ok,
        tenant_id=tenant,
        agent_id=agent_id,
        stt=_NonMockStubSTT(),
        tts=_NonMockStubTTS(),
        disclosure_message="",
        agent_config=cfg,
        model_repo=repo,
        runtime_mode=RuntimeConstructionMode.PRODUCTION,
        worker_id="w-prod-1",
        session_ownership_store=repo,
    )
    await s_ok.start()
    rec_active = repo.get_agent_session_ownership(session_id=sid_ok, tenant_id=tenant)
    assert rec_active is not None and rec_active["lifecycle_state"] == "ACTIVE"

    await s_ok.terminate(reason="DONE")
    await s_ok.terminate(reason="DUPLICATE")  # idempotent
    rec_term = repo.get_agent_session_ownership(session_id=sid_ok, tenant_id=tenant)
    assert rec_term is not None and rec_term["lifecycle_state"] == "TERMINATED"
    assert rec_term["termination_reason"] == "DONE"

    with pytest.raises(SessionOwnershipError):
        repo.reserve_agent_session(session_id=sid_ok, tenant_id=tenant, agent_id=agent_id, worker_id="w-prod-1")

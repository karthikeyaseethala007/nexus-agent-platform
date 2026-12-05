"""
Crash-Safe Distributed Session Reservation Recovery & Lease Fencing Tests.
Uses PostgreSQL time, nexus_maintenance role, and deterministic DB timestamps (no long sleeps).
"""

from __future__ import annotations

import asyncio
import secrets
import uuid
import psycopg
import pytest

from src.core.agent_config import AuthorizedAgentConfig
from src.core.auth import PrincipalAuthenticator
from src.core.config_schema import RuntimeConstructionMode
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
from src.core.model_persistence import PostgresModelRepository, SessionOwnershipError
from src.core.schema_migrations import apply_schema_migrations
from src.core.session import VoiceSession
from src.speech.base import BaseSTT, BaseTTS


class _StubSTT(BaseSTT):
    async def initialize(self) -> None:
        pass

    async def push_audio(self, chunk: bytes) -> None:
        pass

    async def stream_results(self):
        if False:
            yield None

    async def close(self) -> None:
        pass


class _StubTTS(BaseTTS):
    async def initialize(self) -> None:
        pass

    async def synthesize_stream(self, text: str):
        if False:
            yield None

    async def interrupt(self) -> None:
        pass

    async def close(self) -> None:
        pass


def _expire_lease_in_db(migration_url: str, session_id: str, seconds_ago: float) -> None:
    with psycopg.connect(migration_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE agent_session_ownership
                SET lease_expires_at = EXTRACT(EPOCH FROM clock_timestamp()) - %s
                WHERE session_id = %s;
                """,
                (float(seconds_ago), session_id),
            )


@pytest.mark.integration
def test_01_02_04_05_07_crash_reclaim_fences_stale_worker_and_protects_active(migration_url, runtime_url, maintenance_url):
    apply_schema_migrations(migration_url)
    auth = PrincipalAuthenticator()
    kek = secrets.token_bytes(32)
    app_repo = PostgresModelRepository(runtime_url, master_kek=kek, maintenance_pg_uri=maintenance_url, authenticator=auth)
    maint_repo = app_repo

    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-rec-{suffix}"
    agent_id = f"agent-{suffix}"
    app_repo.upsert_agent(
        tenant,
        {"agent_id": agent_id, "name": "A", "model_id": "test/model", "credential_mode": "TENANT", "enabled": True},
    )

    # 1. Worker crashes after reserving sid_abandoned; lease expires beyond grace_period_sec
    sid_abandoned = f"sid-abandoned-{suffix}"
    res1 = app_repo.reserve_agent_session(
        session_id=sid_abandoned,
        tenant_id=tenant,
        agent_id=agent_id,
        worker_id="worker-dead",
        require_active_agent=True,
        lease_ttl_sec=30.0,
    )
    assert res1["fencing_generation"] == 1
    _expire_lease_in_db(migration_url, sid_abandoned, seconds_ago=60.0)

    # 2. Active session with delayed heartbeat is NEVER reclaimed
    sid_active = f"sid-active-{suffix}"
    app_repo.reserve_agent_session(
        session_id=sid_active,
        tenant_id=tenant,
        agent_id=agent_id,
        worker_id="worker-live",
        require_active_agent=True,
        lease_ttl_sec=30.0,
    )
    app_repo.activate_agent_session(
        session_id=sid_active,
        tenant_id=tenant,
        agent_id=agent_id,
        worker_id="worker-live",
        expected_generation=1,
        require_active_agent=True,
    )
    _expire_lease_in_db(migration_url, sid_active, seconds_ago=60.0)

    # Maintenance sweep reclaims ONLY sid_abandoned (and bumps generation 1 -> 2)
    reclaimed = maint_repo.reclaim_abandoned_reservations(grace_period_sec=5.0)
    reclaimed_ids = [r["session_id"] for r in reclaimed]
    assert sid_abandoned in reclaimed_ids
    assert sid_active not in reclaimed_ids

    rec_ab = app_repo.get_agent_session_ownership(session_id=sid_abandoned, tenant_id=tenant)
    assert rec_ab is not None
    assert rec_ab["lifecycle_state"] == "RECLAIMED"
    assert rec_ab["fencing_generation"] == 2

    # 4 & 5. Stale worker cannot activate or renew after reclamation
    with pytest.raises(SessionOwnershipError):
        app_repo.activate_agent_session(
            session_id=sid_abandoned,
            tenant_id=tenant,
            agent_id=agent_id,
            worker_id="worker-dead",
            expected_generation=1,
        )
    with pytest.raises(SessionOwnershipError):
        app_repo.renew_agent_session_lease(
            session_id=sid_abandoned,
            tenant_id=tenant,
            agent_id=agent_id,
            worker_id="worker-dead",
            expected_generation=1,
        )

    # 7. Duplicate maintenance sweep does not re-reclaim or bump generation again
    reclaimed_2 = maint_repo.reclaim_abandoned_reservations(tenant_id=tenant, grace_period_sec=5.0)
    assert reclaimed_2 == []
    rec_ab_2 = app_repo.get_agent_session_ownership(session_id=sid_abandoned, tenant_id=tenant)
    assert rec_ab_2 is not None and rec_ab_2["fencing_generation"] == 2


@pytest.mark.integration
def test_03_09_10_live_worker_renewal_tenant_scoped_maintenance_and_fail_closed(migration_url, runtime_url):
    apply_schema_migrations(migration_url)
    auth = PrincipalAuthenticator()
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=auth)

    suffix = uuid.uuid4().hex[:8]
    tenant_a = f"tenant-ma-{suffix}"
    tenant_b = f"tenant-mb-{suffix}"
    repo.upsert_agent(tenant_a, {"agent_id": "a1", "name": "A", "model_id": "m", "credential_mode": "TENANT", "enabled": True})
    repo.upsert_agent(tenant_b, {"agent_id": "b1", "name": "B", "model_id": "m", "credential_mode": "TENANT", "enabled": True})

    sid_a = f"sid-ma-{suffix}"
    sid_b = f"sid-mb-{suffix}"
    r_a = repo.reserve_agent_session(session_id=sid_a, tenant_id=tenant_a, agent_id="a1", worker_id="w-a", lease_ttl_sec=10.0)
    repo.reserve_agent_session(session_id=sid_b, tenant_id=tenant_b, agent_id="b1", worker_id="w-b", lease_ttl_sec=10.0)

    # Live worker renews lease -> lease_expires_at moves forward
    renewed = repo.renew_agent_session_lease(
        session_id=sid_a,
        tenant_id=tenant_a,
        agent_id="a1",
        worker_id="w-a",
        expected_generation=1,
        lease_ttl_sec=60.0,
    )
    assert renewed["lease_expires_at"] > r_a["lease_expires_at"]

    # Expire tenant_b and run tenant_a-scoped maintenance -> tenant_b is untouched
    _expire_lease_in_db(migration_url, sid_b, seconds_ago=60.0)
    res_a = repo.reclaim_abandoned_reservations(tenant_id=tenant_a, grace_period_sec=5.0)
    assert res_a == []
    rec_b = repo.get_agent_session_ownership(session_id=sid_b, tenant_id=tenant_b)
    assert rec_b is not None and rec_b["lifecycle_state"] == "RESERVED"

    # Negative grace_period_sec fails closed
    with pytest.raises(SessionOwnershipError):
        repo.reclaim_abandoned_reservations(tenant_id=tenant_a, grace_period_sec=-1.0)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_06_concurrent_maintenance_sweep_and_activation(migration_url, runtime_url, maintenance_url):
    apply_schema_migrations(migration_url)
    auth = PrincipalAuthenticator()
    kek = secrets.token_bytes(32)
    app_repo = PostgresModelRepository(runtime_url, master_kek=kek, maintenance_pg_uri=maintenance_url, authenticator=auth)
    maint_repo = app_repo

    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-race-{suffix}"
    app_repo.upsert_agent(tenant, {"agent_id": "a1", "name": "A", "model_id": "m", "credential_mode": "TENANT", "enabled": True})
    sid = f"sid-race-{suffix}"
    app_repo.reserve_agent_session(session_id=sid, tenant_id=tenant, agent_id="a1", worker_id="w1", lease_ttl_sec=10.0)
    _expire_lease_in_db(migration_url, sid, seconds_ago=20.0)

    async def _do_reclaim():
        return await asyncio.to_thread(maint_repo.reclaim_abandoned_reservations, tenant_id=tenant, grace_period_sec=5.0)

    async def _do_activate():
        return await asyncio.to_thread(
            app_repo.activate_agent_session,
            session_id=sid,
            tenant_id=tenant,
            agent_id="a1",
            worker_id="w1",
            expected_generation=1,
        )

    rec_res, act_res = await asyncio.gather(_do_reclaim(), _do_activate(), return_exceptions=True)
    # Activation MUST fail (either because lease expired or because maintenance reclaimed it)
    assert isinstance(act_res, SessionOwnershipError)
    assert isinstance(rec_res, list)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_08_db_outage_during_heartbeat_renewal_fences_session(migration_url, runtime_url):
    apply_schema_migrations(migration_url)
    auth = PrincipalAuthenticator()
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=auth)

    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-hb-{suffix}"
    agent_id = f"agent-{suffix}"
    repo.upsert_agent(
        tenant,
        {"agent_id": agent_id, "name": "A", "model_id": "test/model", "credential_mode": "TENANT", "enabled": True},
    )
    cfg = AuthorizedAgentConfig(
        tenant_id=tenant,
        agent_id=agent_id,
        name="A",
        model_id="test/model",
        credential_mode="TENANT",
        system_prompt="Help",
        enabled_tools=("alpha_lookup",),
    )

    mm = ModelManager(execution_mode=ExecutionMode.MOCK_ALLOWED, register_default_openrouter=False)
    mm.register_model(
        ModelMetadata(
            model_id="test/model",
            provider=ProviderType.OPENROUTER,
            display_name="Test",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=128000,
            max_output_tokens=4096,
            pricing=ModelPricing(0.15, 0.075, 0.60),
            supports_tools=True,
            is_voice_certified=True,
        )
    )
    mm.set_tenant_credential(tenant, ProviderType.OPENROUTER, "sk-test")

    async def _fake_chat(req):
        return ChatResponse(content="ok", model_id="test/model", provider="openrouter", tool_calls=[ToolCall(id="tc-1", name="alpha_lookup", arguments={})])

    mm.execute_chat_with_fallback = _fake_chat  # type: ignore[method-assign]

    events = []
    session = VoiceSession(
        session_id=f"sid-hb-{suffix}",
        tenant_id=tenant,
        agent_id=agent_id,
        stt=_StubSTT(),
        tts=_StubTTS(),
        disclosure_message="",
        on_event=lambda e: events.append(e),
        model_manager=mm,
        agent_config=cfg,
        model_repo=repo,
        runtime_mode=RuntimeConstructionMode.PRODUCTION,
        worker_id="w-hb-1",
        session_ownership_store=repo,
        lease_ttl_sec=30.0,
        heartbeat_interval_sec=0.05,
    )

    # Simulate DB outage on renewal
    def _failing_renew(**kwargs):
        raise RuntimeError("Simulated DB outage")

    repo.renew_agent_session_lease = _failing_renew  # type: ignore[method-assign]
    await session.start()
    await asyncio.sleep(0.15)

    assert session._lease_fenced is True
    assert session._terminated is True
    assert any(e.payload.get("error_code") == "SESSION_LEASE_FENCED" for e in events)

    # Subsequent turn must not dispatch tools
    session.last_tool_results = []
    await session.process_user_turn("hello")
    assert session.last_tool_results == []

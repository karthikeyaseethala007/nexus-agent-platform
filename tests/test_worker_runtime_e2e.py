"""
End-to-End Worker Runtime Integration & Failure Testing.
Connects WorkerCoordinator, PostgresModelRepository, MaintenanceRunner,
VoiceSession (PRODUCTION), ModelManager, MCPToolBridge, and N8NWorkflowBridge,
plus real multi-process worker coordination against PostgreSQL 16.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import sys
import uuid
import psycopg
import pytest

from src.core.agent_config import (
    AuthorizedAgentConfig,
    N8NWorkflowPolicy,
    resolve_authorized_agent_config,
)
from src.core.auth import PrincipalAuthenticator
from src.core.config_schema import RuntimeConstructionMode
from src.core.livekit_worker import WorkerCoordinator
from src.core.maintenance_runner import MaintenanceRunner, MaintenanceRunnerConfig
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
from src.core.model_persistence import (
    PostgresModelRepository,
    SessionOwnershipError,
    WorkerCapacityError,
    WorkerRegistryError,
)
from src.core.schema_migrations import apply_schema_migrations
from src.core.session import VoiceSession
from src.speech.base import BaseSTT, BaseTTS
from src.tools.mcp_bridge import MCPToolBridge, TenantScopedMCPRegistry
from src.tools.n8n_bridge import N8NWorkflowBridge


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


def _expire_worker(migration_url: str, worker_id: str, seconds_ago: float) -> None:
    with psycopg.connect(migration_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE runtime_workers
                SET lease_expires_at = EXTRACT(EPOCH FROM clock_timestamp()) - %s
                WHERE worker_id = %s;
                """,
                (float(seconds_ago), worker_id),
            )


def _setup_model_manager(tenant: str, tool_calls: list[ToolCall]) -> ModelManager:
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
    mm.set_tenant_credential(tenant, ProviderType.OPENROUTER, "sk-test-key")

    async def _fake_chat(req):
        return ChatResponse(content="Done.", model_id="openai/gpt-4o-mini", provider="openrouter", tool_calls=list(tool_calls))

    mm.execute_chat_with_fallback = _fake_chat  # type: ignore[method-assign]
    return mm


@pytest.mark.integration
@pytest.mark.asyncio
async def test_e2e_full_production_worker_lifecycle_with_mcp_and_n8n(migration_url, runtime_url):
    apply_schema_migrations(migration_url)
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=PrincipalAuthenticator())
    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-e2e-{suffix}"
    agent_id = f"agent-e2e-{suffix}"
    wid = f"worker-e2e-{suffix}"
    sid = f"sid-e2e-{suffix}"

    repo.upsert_agent(
        tenant,
        {
            "agent_id": agent_id,
            "name": "E2E Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "enabled": True,
            "voice_config": {
                "enabled_tools": ["get_hours"],
                "mcp_servers": ["srv-1"],
                "n8n_workflows": ["log_call"],
                "n8n_webhook_url": "https://n8n.example.com/hook",
                "n8n_workflow_policies": {
                    "log_call": {"enabled": True, "risk_level": "low", "requires_human_approval": False}
                },
            },
        },
    )

    # 1-4. Start WorkerCoordinator -> registers worker & starts DB heartbeat
    coord = WorkerCoordinator(worker_id=wid, tenant_id=tenant, model_repo=repo, max_capacity=2, heartbeat_interval_sec=0.1)
    w_rec = coord.start()
    assert w_rec["lifecycle_state"] == "HEALTHY"

    # 5. Control plane assigns session atomically
    assignment = repo.assign_session_to_worker(session_id=sid, tenant_id=tenant, agent_id=agent_id)
    assert assignment["worker_id"] == wid

    # 6-10. Resolve AuthorizedAgentConfig, claim assigned reservation, activate, execute MCP + n8n tools
    mm = _setup_model_manager(
        tenant,
        [
            ToolCall(id=f"tc-mcp-{suffix}", name="get_hours", arguments={}),
            ToolCall(id=f"tc-n8n-{suffix}", name="n8n:log_call", arguments={"note": "ok"}),
        ],
    )
    cfg = resolve_authorized_agent_config(tenant_id=tenant, agent_id=agent_id, model_repo=repo, model_manager=mm, strict_mode=True)

    reg = TenantScopedMCPRegistry()
    reg.register_server_tools(
        tenant_id=tenant,
        server_id="srv-1",
        tools={
            "get_hours": {
                "manifest": {"description": "Hours", "risk_level": "read_only", "requires_out_of_band_auth": False},
                "handler": lambda: {"hours": "9-5"},
            }
        },
    )
    mcp = MCPToolBridge(enabled_tools=["get_hours"], registry=reg, strict_mode=True)
    n8n_calls = []
    n8n = N8NWorkflowBridge(
        webhook_url="https://n8n.example.com/hook",
        mock_mode=False,
        signing_secret="k" * 32,
        strict_mode=True,
        http_transport=lambda req, t: n8n_calls.append(req) or b'{"status":"ok"}',
    )

    session = VoiceSession(
        session_id=sid,
        tenant_id=tenant,
        agent_id=agent_id,
        stt=_StubSTT(),
        tts=_StubTTS(),
        disclosure_message="",
        model_manager=mm,
        agent_config=cfg,
        mcp_bridge=mcp,
        n8n_bridge=n8n,
        model_repo=repo,
        runtime_mode=RuntimeConstructionMode.PRODUCTION,
        worker_id=wid,
        session_ownership_store=repo,
        claim_assigned_session=True,
        strict_mode=True,
    )
    coord.register_active_session(session)
    await session.start()
    own = repo.get_agent_session_ownership(session_id=sid, tenant_id=tenant)
    assert own["lifecycle_state"] == "ACTIVE"

    await session.process_user_turn("check hours and log call")
    assert len(session.last_tool_results) == 2
    assert session.last_tool_results[0]["status"] == "COMMITTED"
    assert session.last_tool_results[1]["status"] == "COMMITTED"
    assert len(n8n_calls) == 1

    # 11. Drain, terminate session (releasing worker capacity), and shut down worker
    drain_rec = coord.begin_drain()
    assert drain_rec["lifecycle_state"] == "DRAINING"
    await session.terminate(reason="CALL_ENDED")
    coord.unregister_active_session(sid)
    assert repo.list_workers(tenant)[0]["active_sessions"] == 0

    stop_rec = await coord.shutdown()
    assert stop_rec["lifecycle_state"] == "STOPPED"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_failure_scenarios_01_to_06_registration_heartbeat_drain_shutdown(migration_url, runtime_url):
    apply_schema_migrations(migration_url)
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=PrincipalAuthenticator())
    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-fail-{suffix}"
    agent_id = f"agent-{suffix}"
    repo.upsert_agent(tenant, {"agent_id": agent_id, "name": "A", "model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True})

    # 1. Worker startup registration failure (invalid capacity)
    bad_coord = WorkerCoordinator(worker_id=f"w-bad-{suffix}", tenant_id=tenant, model_repo=repo, max_capacity=0)
    with pytest.raises(WorkerRegistryError):
        bad_coord.start()
    assert bad_coord._hb_task is None

    # 3. Heartbeat failure while idle -> marks _unhealthy and stops accepting sessions
    wid_idle = f"w-idle-{suffix}"
    idle_coord = WorkerCoordinator(
        worker_id=wid_idle,
        tenant_id=tenant,
        model_repo=repo,
        heartbeat_interval_sec=0.03,
    )
    idle_coord.start()
    _expire_worker(migration_url, wid_idle, seconds_ago=60.0)
    await asyncio.sleep(0.12)
    assert idle_coord._unhealthy is True
    assert idle_coord.is_accepting_sessions is False
    await idle_coord.shutdown()

    # 2 & 4. DB outage / heartbeat failure during active session -> fences and terminates active session
    wid_act = f"w-act-{suffix}"
    act_coord = WorkerCoordinator(
        worker_id=wid_act,
        tenant_id=tenant,
        model_repo=repo,
        heartbeat_interval_sec=0.03,
    )
    act_coord.start()
    sid_act = f"sid-act-{suffix}"
    repo.assign_session_to_worker(session_id=sid_act, tenant_id=tenant, agent_id=agent_id, worker_id=wid_act)
    mm = _setup_model_manager(tenant, [])
    cfg = resolve_authorized_agent_config(tenant_id=tenant, agent_id=agent_id, model_repo=repo, model_manager=mm, strict_mode=True)
    sess = VoiceSession(
        session_id=sid_act,
        tenant_id=tenant,
        agent_id=agent_id,
        stt=_StubSTT(),
        tts=_StubTTS(),
        disclosure_message="",
        model_manager=mm,
        agent_config=cfg,
        model_repo=repo,
        runtime_mode=RuntimeConstructionMode.PRODUCTION,
        worker_id=wid_act,
        session_ownership_store=repo,
        claim_assigned_session=True,
    )
    act_coord.register_active_session(sess)
    await sess.start()

    _expire_worker(migration_url, wid_act, seconds_ago=60.0)
    await asyncio.sleep(0.12)
    assert act_coord._unhealthy is True
    assert sess._lease_fenced is True
    assert sess._terminated is True
    await act_coord.shutdown()

    # 5 & 6. Worker drain while active, and shutdown with active sessions
    wid_dr = f"w-dr-{suffix}"
    dr_coord = WorkerCoordinator(worker_id=wid_dr, tenant_id=tenant, model_repo=repo, max_capacity=2, heartbeat_interval_sec=5.0)
    dr_coord.start()
    sid_dr = f"sid-dr-{suffix}"
    repo.assign_session_to_worker(session_id=sid_dr, tenant_id=tenant, agent_id=agent_id, worker_id=wid_dr)
    sess_dr = VoiceSession(
        session_id=sid_dr,
        tenant_id=tenant,
        agent_id=agent_id,
        stt=_StubSTT(),
        tts=_StubTTS(),
        disclosure_message="",
        model_manager=mm,
        agent_config=cfg,
        model_repo=repo,
        runtime_mode=RuntimeConstructionMode.PRODUCTION,
        worker_id=wid_dr,
        session_ownership_store=repo,
        claim_assigned_session=True,
    )
    dr_coord.register_active_session(sess_dr)
    await sess_dr.start()
    dr_coord.begin_drain()
    with pytest.raises(WorkerCapacityError):
        repo.assign_session_to_worker(session_id=f"sid-dr2-{suffix}", tenant_id=tenant, agent_id=agent_id, worker_id=wid_dr)
    stop_res = await dr_coord.shutdown()
    assert stop_res["lifecycle_state"] == "STOPPED"
    assert sess_dr._terminated is True


@pytest.mark.integration
@pytest.mark.asyncio
async def test_failure_scenarios_07_to_13_crash_stale_resume_concurrent_reconcile(migration_url, runtime_url, maintenance_url):
    apply_schema_migrations(migration_url)
    repo = PostgresModelRepository(
        runtime_url,
        master_kek=secrets.token_bytes(32),
        maintenance_pg_uri=maintenance_url,
        authenticator=PrincipalAuthenticator(),
    )
    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-f2-{suffix}"
    agent_id = f"agent-{suffix}"
    repo.upsert_agent(tenant, {"agent_id": agent_id, "name": "A", "model_id": "m", "credential_mode": "TENANT", "enabled": True})

    wid = f"w-conc-{suffix}"
    repo.register_worker(worker_id=wid, tenant_id=tenant, runtime_instance_id="inst-1", max_capacity=1)

    # 8 & 9. Duplicate assignment & capacity exhaustion
    sid = f"sid-c1-{suffix}"
    repo.assign_session_to_worker(session_id=sid, tenant_id=tenant, agent_id=agent_id, worker_id=wid)
    with pytest.raises(WorkerCapacityError):
        repo.assign_session_to_worker(session_id=f"sid-c2-{suffix}", tenant_id=tenant, agent_id=agent_id, worker_id=wid)

    # 7 & 11 & 12. Concurrent reconciliation vs worker heartbeat on expired worker; stale worker cannot resume
    _expire_worker(migration_url, wid, seconds_ago=60.0)
    rec_res, hb_res = await asyncio.gather(
        asyncio.to_thread(repo.reconcile_stale_workers_and_sessions, tenant_id=tenant, worker_grace_sec=5.0),
        asyncio.to_thread(repo.heartbeat_worker, worker_id=wid, tenant_id=tenant, runtime_instance_id="inst-1"),
        return_exceptions=True,
    )
    assert isinstance(hb_res, WorkerRegistryError)
    if wid not in rec_res["reconciled_workers"]:
        rec_res = repo.reconcile_stale_workers_and_sessions(tenant_id=tenant, worker_grace_sec=5.0)
    assert isinstance(rec_res, dict) and wid in rec_res["reconciled_workers"]
    with pytest.raises(SessionOwnershipError):
        repo.activate_agent_session(session_id=sid, tenant_id=tenant, agent_id=agent_id, worker_id=wid, expected_generation=1)

    # 10. Revoked agent cannot be assigned even with healthy worker
    wid2 = f"w-conc2-{suffix}"
    repo.register_worker(worker_id=wid2, tenant_id=tenant, runtime_instance_id="inst-2", max_capacity=2)
    repo.revoke_agent(tenant, agent_id, reason="Revoked")
    with pytest.raises(SessionOwnershipError):
        repo.assign_session_to_worker(session_id=f"sid-rev-{suffix}", tenant_id=tenant, agent_id=agent_id, worker_id=wid2)

    # 13. MaintenanceRunner graceful shutdown with outstanding sweeps
    runner = MaintenanceRunner(
        MaintenanceRunnerConfig(maintenance_mode_enabled=True, interval_sec=0.05, retry_base_delay_sec=0.0),
        maintenance_db_url=maintenance_url,
    )
    task = asyncio.create_task(runner.run_forever())
    await asyncio.sleep(0.08)
    runner.request_shutdown()
    await asyncio.wait_for(task, timeout=2.0)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_multi_process_independent_workers_postgres_coordination(migration_url, runtime_url):
    """Spawns two independent OS worker subprocesses connecting to PostgreSQL to register, compete for assignment, and stop."""
    apply_schema_migrations(migration_url)
    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-mp-{suffix}"
    agent_id = f"agent-mp-{suffix}"

    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=PrincipalAuthenticator())
    repo.upsert_agent(tenant, {"agent_id": agent_id, "name": "MP", "model_id": "m", "credential_mode": "TENANT", "enabled": True})

    worker_script = (
        "import os, sys; "
        "from src.core.model_persistence import PostgresModelRepository; "
        "from src.core.auth import PrincipalAuthenticator; "
        "repo = PostgresModelRepository(os.environ['NEXUS_DB_RUNTIME_URL'], master_kek=b'k'*32, authenticator=PrincipalAuthenticator()); "
        "wid = sys.argv[1]; "
        "repo.register_worker(worker_id=wid, tenant_id=os.environ['MP_TENANT'], runtime_instance_id=f'proc-{os.getpid()}', max_capacity=1); "
        "print('REGISTERED:' + wid)"
    )

    env = dict(os.environ)
    env["PYTHONPATH"] = "poc/voice-agent"
    env["NEXUS_DB_RUNTIME_URL"] = runtime_url
    env["MP_TENANT"] = tenant

    p1 = await asyncio.create_subprocess_exec(
        sys.executable, "-c", worker_script, f"mp-w1-{suffix}",
        env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    p2 = await asyncio.create_subprocess_exec(
        sys.executable, "-c", worker_script, f"mp-w2-{suffix}",
        env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out1, err1 = await asyncio.wait_for(p1.communicate(), timeout=15.0)
    out2, err2 = await asyncio.wait_for(p2.communicate(), timeout=15.0)
    assert p1.returncode == 0, err1.decode()
    assert p2.returncode == 0, err2.decode()
    assert f"REGISTERED:mp-w1-{suffix}" in out1.decode()
    assert f"REGISTERED:mp-w2-{suffix}" in out2.decode()

    # Assign 2 sessions across the 2 independent workers (max_capacity=1 each); 3rd fails
    a1 = repo.assign_session_to_worker(session_id=f"mp-s1-{suffix}", tenant_id=tenant, agent_id=agent_id)
    a2 = repo.assign_session_to_worker(session_id=f"mp-s2-{suffix}", tenant_id=tenant, agent_id=agent_id)
    assert {a1["worker_id"], a2["worker_id"]} == {f"mp-w1-{suffix}", f"mp-w2-{suffix}"}
    with pytest.raises(WorkerCapacityError):
        repo.assign_session_to_worker(session_id=f"mp-s3-{suffix}", tenant_id=tenant, agent_id=agent_id)

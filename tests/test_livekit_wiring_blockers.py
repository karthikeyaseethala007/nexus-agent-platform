"""
LiveKit Production Wiring & Worker Lifecycle Tests.
Verifies:
- Single canonical LIVEKIT_AGENT_NAME propagation across control plane & worker.
- Fail-closed strict validation when LIVEKIT_AGENT_NAME is missing or invalid.
- WorkerCoordinator PostgreSQL registration before accepting jobs, heartbeats,
  registration/heartbeat failures, SIGTERM/cancellation, draining, and STOPPED shutdown.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import signal
import uuid
from types import SimpleNamespace
import pytest

from src.core.auth import InMemoryJTIRevocationStore, OIDCPrincipalAuthenticator, PrincipalAuthenticator
from src.core.config_schema import (
    ConfigurationError,
    DEFAULT_LIVEKIT_AGENT_NAME,
    load_and_validate_runtime_config,
)
from src.core.kms import LocalDevKMSProvider
from src.core.livekit_dispatch import LiveKitSessionDispatcher
from src.core.livekit_worker import (
    WorkerCoordinator,
    WorkerRuntimeDependencies,
    build_worker_options,
    nexus_voice_entrypoint,
    run_worker_async,
)
from src.core.model_manager import ExecutionMode, ModelManager
from src.core.model_persistence import PostgresModelRepository
from src.core.pricing_catalogue import PricingCatalogue
from src.core.schema_migrations import apply_schema_migrations
from src.speech.mock_speech import MockSTT, MockTTS
from src.telephony.persistence import PostgresTelephonyRepository
from src.web.server import bootstrap_control_plane_dependencies


def _seed_strict_env(monkeypatch, *, runtime_url: str, maint_url: str, agent_name: str | None = "nexus-custom-worker"):
    env_vars = {
        "NEXUS_ENV": "production",
        "NEXUS_DB_RUNTIME_URL": runtime_url,
        "NEXUS_DB_MAINTENANCE_URL": maint_url,
        "NEXUS_REDIS_URL": "redis://:pass@127.0.0.1:6379/0",
        "NEXUS_OIDC_ISSUER": "https://issuer.example.com",
        "NEXUS_OIDC_JWKS_URL": "https://issuer.example.com/.well-known/jwks.json",
        "NEXUS_OIDC_AUDIENCE": "nexus-api",
        "NEXUS_OIDC_TENANT_CLAIM": "tenant_id",
        "NEXUS_OIDC_ALLOWED_ALGORITHMS": "RS256",
        "NEXUS_KMS_BACKEND": "oci_vault",
        "NEXUS_OCI_KMS_KEY_ID": "ocid1.key.oc1.phx.example001",
        "NEXUS_OCI_KMS_CRYPTO_ENDPOINT": "https://kms-crypto.example.oraclecloud.com",
        "NEXUS_OCI_KMS_MGMT_ENDPOINT": "https://kms-mgmt.example.oraclecloud.com",
        "NEXUS_OCI_KMS_AUTH_MODE": "instance_principal",
        "NEXUS_MODEL_EXECUTION_MODE": "LIVE_ONLY",
        "NEXUS_ALLOW_DIRECT_PROVIDER_FALLBACK": "false",
        "NEXUS_STREAM_TOKEN_SECRET": "stream-hmac-secret-at-least-32-bytes-long",
        "NEXUS_METRICS_AUTH_TOKEN": "metrics-secret-token-0123456789abcdef",
        "LIVEKIT_URL": "wss://lk.example.com",
        "LIVEKIT_API_KEY": "lk_prod_key",
        "LIVEKIT_API_SECRET": "lk_prod_secret",
        "NEXUS_STT_PROVIDER": "deepgram",
        "NEXUS_TTS_PROVIDER": "cartesia",
        "DEEPGRAM_API_KEY": "dg_key",
        "CARTESIA_API_KEY": "ct_key",
    }
    for k, v in env_vars.items():
        monkeypatch.setenv(k, v)
    if agent_name is None:
        monkeypatch.delenv("LIVEKIT_AGENT_NAME", raising=False)
    else:
        monkeypatch.setenv("LIVEKIT_AGENT_NAME", agent_name)


def _make_dev_kms():
    prev_nx = os.environ.pop("NEXUS_ENV", None)
    prev_ev = os.environ.pop("ENVIRONMENT", None)
    try:
        return LocalDevKMSProvider({"dev-kms-v1": secrets.token_bytes(32)}, is_online=True)
    finally:
        if prev_nx is not None:
            os.environ["NEXUS_ENV"] = prev_nx
        if prev_ev is not None:
            os.environ["ENVIRONMENT"] = prev_ev


@pytest.mark.integration
def test_01_02_canonical_agent_name_propagation_and_strict_missing_invalid_fails_closed(
    monkeypatch, migration_url, runtime_url, maintenance_url
):
    """
    1. Control-plane LiveKitSessionDispatcher and worker WorkerOptions receive the exact same
       CanonicalRuntimeConfig.livekit_agent_name, with no conflicting default.
    2. Missing or invalid LIVEKIT_AGENT_NAME fails closed in strict production mode.
    """
    apply_schema_migrations(migration_url)
    kms = _make_dev_kms()

    # Missing in strict mode -> fail closed
    _seed_strict_env(monkeypatch, runtime_url=runtime_url, maint_url=maintenance_url, agent_name=None)
    with pytest.raises(ConfigurationError, match="LIVEKIT_AGENT_NAME"):
        load_and_validate_runtime_config(role="worker")
    with pytest.raises(ConfigurationError, match="LIVEKIT_AGENT_NAME"):
        load_and_validate_runtime_config(role="control_plane")

    # Whitespace / invalid characters -> fail closed
    monkeypatch.setenv("LIVEKIT_AGENT_NAME", "   ")
    with pytest.raises(ConfigurationError, match="LIVEKIT_AGENT_NAME"):
        load_and_validate_runtime_config(role="worker")

    monkeypatch.setenv("LIVEKIT_AGENT_NAME", "bad agent/name!")
    with pytest.raises(ConfigurationError, match="Invalid LIVEKIT_AGENT_NAME"):
        load_and_validate_runtime_config(role="control_plane")

    # Valid custom name -> control plane dispatcher & worker options match identically
    _seed_strict_env(monkeypatch, runtime_url=runtime_url, maint_url=maintenance_url, agent_name="nexus-voice-prod-1")
    cp_cfg = load_and_validate_runtime_config(role="control_plane")
    wk_cfg = load_and_validate_runtime_config(role="worker")
    assert cp_cfg.livekit_agent_name == wk_cfg.livekit_agent_name == "nexus-voice-prod-1"

    m_repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=PrincipalAuthenticator())
    t_repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maintenance_url, crypto_engine=m_repo.crypto)
    rev = InMemoryJTIRevocationStore()
    oidc_auth = OIDCPrincipalAuthenticator(
        issuer="https://issuer.example.com",
        jwks_resolver=SimpleNamespace(get_key=lambda _kid: None),
        revocation_store=rev,
    )
    cp_deps = bootstrap_control_plane_dependencies(
        strict_mode=True,
        kms_provider=kms,
        revocation_store=rev,
        authenticator=oidc_auth,
        model_repo=m_repo,
        telephony_repo=t_repo,
        livekit_health_checker=lambda: True,
        verify_health=False,
    )
    assert isinstance(cp_deps.session_dispatcher, LiveKitSessionDispatcher)
    assert cp_deps.session_dispatcher.agent_name == "nexus-voice-prod-1"

    worker_deps = WorkerRuntimeDependencies(
        config=wk_cfg,
        kms_provider=kms,
        model_repo=cp_deps.model_repo,
        telephony_repo=cp_deps.telephony_repo,
        model_manager=cp_deps.model_manager,
    )
    opts = build_worker_options(worker_deps)
    assert opts.agent_name == "nexus-voice-prod-1"
    assert opts.agent_name == cp_deps.session_dispatcher.agent_name

    # Non-strict fallback defaults match CANONICAL DEFAULT_LIVEKIT_AGENT_NAME
    disp_default = LiveKitSessionDispatcher(
        livekit_url="wss://lk.example.com",
        api_key="k",
        api_secret="s",
        model_repo=cp_deps.model_repo,
    )
    assert disp_default.agent_name == DEFAULT_LIVEKIT_AGENT_NAME


def _make_dev_worker_deps(monkeypatch, runtime_url: str, maint_url: str) -> WorkerRuntimeDependencies:
    monkeypatch.setenv("NEXUS_ENV", "development")
    monkeypatch.setenv("NEXUS_DB_RUNTIME_URL", runtime_url)
    monkeypatch.setenv("NEXUS_DB_MAINTENANCE_URL", maint_url)
    monkeypatch.setenv("LIVEKIT_URL", "wss://lk.example.com")
    monkeypatch.setenv("LIVEKIT_API_KEY", "k")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "s")
    monkeypatch.setenv("LIVEKIT_AGENT_NAME", "nexus-voice-worker")
    cfg = load_and_validate_runtime_config(role="worker")
    kms = _make_dev_kms()
    m_repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=PrincipalAuthenticator())
    t_repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, crypto_engine=m_repo.crypto)
    mm = ModelManager(persistence=m_repo, pricing_catalogue=PricingCatalogue(), execution_mode=ExecutionMode.MOCK_ALLOWED)
    return WorkerRuntimeDependencies(config=cfg, kms_provider=kms, model_repo=m_repo, telephony_repo=t_repo, model_manager=mm)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_03_04_07_worker_registration_before_accepting_heartbeat_assignment_and_graceful_shutdown(
    monkeypatch, migration_url, runtime_url, maintenance_url
):
    """
    3. Worker registers in PostgreSQL BEFORE server_runner runs, and control-plane assignment finds it.
    4. Heartbeat loop updates last_heartbeat_at while running.
    7. Graceful shutdown stops heartbeat and transitions worker to STOPPED.
    """
    apply_schema_migrations(migration_url)
    deps = _make_dev_worker_deps(monkeypatch, runtime_url, maintenance_url)
    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-wk-{suffix}"
    agent_id = f"agent-wk-{suffix}"
    wid = f"worker-wk-{suffix}"

    deps.model_repo.upsert_agent(
        tenant,
        {"agent_id": agent_id, "name": "WK", "model_id": "m", "credential_mode": "TENANT", "enabled": True},
    )

    observed = {}

    async def _fake_server_runner(d: WorkerRuntimeDependencies, coord: WorkerCoordinator) -> None:
        # Must ALREADY be registered as HEALTHY in PostgreSQL before accepting assignments
        workers = d.model_repo.list_workers(tenant_id=tenant)
        w = next((x for x in workers if x["worker_id"] == wid), None)
        assert w is not None and w["lifecycle_state"] == "HEALTHY"
        observed["initial_hb"] = w["last_heartbeat_at"]

        # Control-plane session assignment can discover and assign to this worker
        assigned = d.model_repo.assign_session_to_worker(
            session_id=f"sess-{suffix}",
            tenant_id=tenant,
            agent_id=agent_id,
        )
        assert assigned["worker_id"] == wid

        # Wait long enough for at least one heartbeat tick
        await asyncio.sleep(0.18)
        w_after = next(x for x in d.model_repo.list_workers(tenant_id=tenant) if x["worker_id"] == wid)
        assert w_after["last_heartbeat_at"] > observed["initial_hb"]

    await run_worker_async(
        deps=deps,
        server_runner=_fake_server_runner,
        worker_id=wid,
        tenant_id=tenant,
        heartbeat_ttl_sec=5.0,
        heartbeat_interval_sec=0.05,
    )

    # After graceful shutdown, worker is STOPPED in PostgreSQL
    w_stopped = next(x for x in deps.model_repo.list_workers(tenant_id=tenant) if x["worker_id"] == wid)
    assert w_stopped["lifecycle_state"] == "STOPPED"


@pytest.mark.asyncio
async def test_05_06_registration_failure_and_heartbeat_failure_fence_sessions():
    """
    5. Registration failure aborts run_worker_async without starting LiveKit server.
    6. Heartbeat failure marks worker unhealthy, stops accepting sessions, and fences active sessions.
    """
    class _FailRegRepo:
        def register_worker(self, **kwargs):
            raise RuntimeError("pg_registration_failed")

    deps_reg = SimpleNamespace(config=SimpleNamespace(strict_mode=False, livekit_agent_name="nexus-voice-worker"), model_repo=_FailRegRepo())
    server_called = False

    async def _never_called(_d, _c):
        nonlocal server_called
        server_called = True

    with pytest.raises(RuntimeError, match="pg_registration_failed"):
        await run_worker_async(deps=deps_reg, server_runner=_never_called, worker_id="w-fail", tenant_id="t1")
    assert server_called is False

    # 6. Heartbeat failure fences active sessions and sets is_accepting_sessions=False
    class _FailHBRepo:
        def register_worker(self, **kwargs):
            return {"worker_id": kwargs["worker_id"], "lifecycle_state": "HEALTHY"}

        def heartbeat_worker(self, **kwargs):
            raise RuntimeError("hb_db_down")

        def transition_worker_state(self, **kwargs):
            return {"lifecycle_state": kwargs["target_state"]}

    terminated = []

    class _FakeSession:
        session_id = "sess-hb-1"
        _lease_fenced = False

        async def terminate(self, reason: str = ""):
            terminated.append((self.session_id, reason, self._lease_fenced))

    coord = WorkerCoordinator(
        worker_id="w-hb",
        tenant_id="t1",
        model_repo=_FailHBRepo(),
        heartbeat_ttl_sec=1.0,
        heartbeat_interval_sec=0.03,
    )
    coord.start()
    coord.register_active_session(_FakeSession())
    await asyncio.sleep(0.12)
    assert coord.is_accepting_sessions is False
    assert terminated == [("sess-hb-1", "WORKER_HEARTBEAT_FAILED", True)]
    await coord.shutdown()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_08_09_sigterm_cancellation_drain_rejects_new_assignments_and_stops_cleanly(
    monkeypatch, migration_url, runtime_url, maintenance_url
):
    """
    8. SIGTERM / task cancellation drains worker, stops heartbeat, and marks STOPPED.
    9. No new assignments accepted (both coordinator/entrypoint and PostgreSQL assign_session_to_worker) after draining.
    """
    apply_schema_migrations(migration_url)
    deps = _make_dev_worker_deps(monkeypatch, runtime_url, maintenance_url)
    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-sig-{suffix}"
    agent_id = f"agent-sig-{suffix}"
    wid = f"worker-sig-{suffix}"

    deps.model_repo.upsert_agent(
        tenant,
        {"agent_id": agent_id, "name": "SIG", "model_id": "m", "credential_mode": "TENANT", "enabled": True},
    )

    entered = asyncio.Event()
    coord_holder = {}

    async def _blocking_runner(d: WorkerRuntimeDependencies, coord: WorkerCoordinator) -> None:
        coord_holder["coord"] = coord
        entered.set()
        await asyncio.sleep(10.0)

    task = asyncio.create_task(
        run_worker_async(
            deps=deps,
            server_runner=_blocking_runner,
            worker_id=wid,
            tenant_id=tenant,
            heartbeat_ttl_sec=5.0,
            heartbeat_interval_sec=0.2,
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=3.0)

    # Deliver SIGTERM to current process -> triggers drain & cancellation
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, timeout=3.0)

    coord = coord_holder["coord"]
    assert coord.is_accepting_sessions is False

    # Entrypoint refuses new sessions when coordinator is draining/stopped
    fake_ctx = SimpleNamespace(room=SimpleNamespace(name="r", metadata="{}"), job=SimpleNamespace(id="j1", metadata=None))
    with pytest.raises(RuntimeError, match="draining or unhealthy"):
        await nexus_voice_entrypoint(fake_ctx, deps=deps, coordinator=coord, stt=MockSTT(), tts=MockTTS())

    # PostgreSQL assignment refuses STOPPED worker
    w_final = next(x for x in deps.model_repo.list_workers(tenant_id=tenant) if x["worker_id"] == wid)
    assert w_final["lifecycle_state"] == "STOPPED"
    with pytest.raises(Exception):
        deps.model_repo.assign_session_to_worker(
            session_id=f"sess-after-{suffix}",
            tenant_id=tenant,
            agent_id=agent_id,
        )

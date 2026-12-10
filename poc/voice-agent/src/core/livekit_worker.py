"""
Official LiveKit Agents Worker process entrypoint for production & container deployments.
Phase 3B.2.1 P0.5 Hardening:
- Matches Docker Compose worker command (`python -m src.core.livekit_worker`).
- Explicit fail-closed dependency initialization (`load_and_validate_runtime_config`,
  KMSProvider, PostgresModelRepository, PostgresTelephonyRepository, ModelManager + OpenRouter).
- Strictly prohibits MockSTT / MockTTS fallback or `tenant-default` fallback in staging/production.
"""

from __future__ import annotations

import asyncio
from collections import deque
import json
import logging
import os
import signal
import socket
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional, Tuple

from livekit import agents, rtc
from livekit.agents import AgentServer, JobContext, WorkerOptions

from src.core.agent_config import resolve_authorized_agent_config
from src.core.config_schema import (
    CanonicalRuntimeConfig,
    ConfigurationError,
    RuntimeConstructionMode,
    build_openrouter_budget_dependencies,
    load_and_validate_runtime_config,
)
from src.core.events import VoiceEventType
from src.core.kms import KMSProvider, KMSUnavailableError, build_kms_provider_from_env
from src.core.livekit_agent import LiveKitVoiceAgent
from src.core.model_manager import ExecutionMode, ModelManager, ProviderType
from src.core.model_persistence import PostgresModelRepository
from src.core.pricing_catalogue import PricingCatalogue
from src.core.security import VoiceSecurityValidator
from src.speech.base import BaseSTT, BaseTTS
from src.speech.factory import build_speech_engines
from src.telephony.persistence import PostgresTelephonyRepository

logger = logging.getLogger("nexus.voice_agent.worker")


@dataclass
class WorkerRuntimeDependencies:
    config: CanonicalRuntimeConfig
    kms_provider: KMSProvider
    model_repo: PostgresModelRepository
    telephony_repo: PostgresTelephonyRepository
    model_manager: ModelManager
    owns_model_repo: bool = False
    owns_telephony_repo: bool = False


_WORKER_DEPS: Optional[WorkerRuntimeDependencies] = None
_WORKER_COORDINATOR: Optional["WorkerCoordinator"] = None


def _close_owned_repository(deps: Optional[WorkerRuntimeDependencies]) -> None:
    """Idempotently closes internally constructed repositories without leaking credentials or masking errors."""
    if deps is None:
        return
    if getattr(deps, "owns_telephony_repo", False):
        t_repo = getattr(deps, "telephony_repo", None)
        if t_repo is not None and hasattr(t_repo, "close"):
            try:
                t_repo.close()
            except Exception as exc:
                logger.warning("Failed to close worker telephony repository cleanly: %s", type(exc).__name__)
    if getattr(deps, "owns_model_repo", False):
        repo = getattr(deps, "model_repo", None)
        if repo is not None and hasattr(repo, "close"):
            try:
                repo.close()
            except Exception as exc:
                logger.warning("Failed to close worker model repository cleanly: %s", type(exc).__name__)


def bootstrap_worker_dependencies(
    *,
    kms_provider: Optional[KMSProvider] = None,
    model_repo: Optional[PostgresModelRepository] = None,
    telephony_repo: Optional[PostgresTelephonyRepository] = None,
    model_manager: Optional[ModelManager] = None,
    bootstrap_keks_from_db: Optional[bool] = None,
    verify_health: bool = True,
) -> WorkerRuntimeDependencies:
    """
    Explicitly initializes and validates all required worker dependencies before
    accepting any LiveKit rooms. Fails closed in staging/production when any dependency is missing or unhealthy.
    """
    cfg = load_and_validate_runtime_config(role="worker")

    kms = kms_provider or build_kms_provider_from_env(strict_mode=cfg.strict_mode)
    if verify_health and not kms.health_check():
        raise KMSUnavailableError("Worker startup aborted: KMS provider health_check failed.")

    owns_model_repo = model_repo is None
    owns_telephony_repo = telephony_repo is None
    t_repo = telephony_repo
    m_repo = model_repo
    if m_repo is None:
        resolved_bootstrap_keks = cfg.strict_mode if bootstrap_keks_from_db is None else bool(bootstrap_keks_from_db)
        m_repo = PostgresModelRepository(
            pg_uri=cfg.db_runtime_url,
            maintenance_pg_uri=cfg.db_maintenance_url,
            kms_provider=kms if (cfg.strict_mode or resolved_bootstrap_keks) else None,
            bootstrap_keks_from_db=resolved_bootstrap_keks,
        )
    try:
        if verify_health and not m_repo.health_check():
            raise RuntimeError("Worker startup aborted: PostgresModelRepository connectivity failed.")

        if t_repo is None:
            shared_crypto = getattr(m_repo, "crypto", None)
            t_repo = PostgresTelephonyRepository(
                conninfo=cfg.db_runtime_url,
                maintenance_conninfo=cfg.db_maintenance_url,
                crypto_engine=shared_crypto,
                kms_provider=None if shared_crypto is not None else kms,
            )
        if verify_health and not t_repo.health_check():
            raise RuntimeError("Worker startup aborted: PostgresTelephonyRepository connectivity failed.")
        VoiceSecurityValidator.set_durable_telephony_repo(t_repo)

        mm = model_manager
        if mm is None:
            budget_policy, guardrail_ctrl, settlement_ledger = build_openrouter_budget_dependencies(cfg)
            mm = ModelManager(
                persistence=m_repo,
                pricing_catalogue=PricingCatalogue(),
                execution_mode=ExecutionMode(cfg.model_execution_mode),
                require_persistence=cfg.strict_mode,
                allow_direct_provider_fallback=cfg.allow_direct_provider_fallback,
                register_default_openrouter=True,
                openrouter_base_url=cfg.openrouter_base_url,
                budget_policy=budget_policy,
                guardrail_controller=guardrail_ctrl,
                settlement_ledger=settlement_ledger,
                require_budget_enforcement=True,
            )
        if ProviderType.OPENROUTER not in mm.adapters:
            raise RuntimeError("Worker startup aborted: OpenRouterAdapter not registered on ModelManager.")
    except BaseException:
        if owns_telephony_repo and t_repo is not None and hasattr(t_repo, "close"):
            try:
                t_repo.close()
            except Exception:
                pass
        if owns_model_repo and hasattr(m_repo, "close"):
            try:
                m_repo.close()
            except Exception:
                pass
        raise

    deps = WorkerRuntimeDependencies(
        config=cfg,
        kms_provider=kms,
        model_repo=m_repo,
        telephony_repo=t_repo,
        model_manager=mm,
        owns_model_repo=owns_model_repo,
        owns_telephony_repo=owns_telephony_repo,
    )
    return deps


def _extract_session_context(ctx: JobContext, strict_mode: bool) -> Tuple[str, str, Optional[str], Optional[str]]:
    """Resolves (tenant_id, agent_id, session_id, worker_id) from room/job metadata."""
    tenant_id = ""
    agent_id = ""
    session_id: Optional[str] = None
    worker_id: Optional[str] = None
    raw_meta = getattr(ctx.room, "metadata", None) or getattr(getattr(ctx, "job", None), "metadata", None) or ""
    if raw_meta:
        try:
            meta = json.loads(raw_meta)
            tenant_id = str(meta.get("tenant_id") or "").strip()
            agent_id = str(meta.get("agent_id") or "").strip()
            raw_sid = str(meta.get("session_id") or "").strip()
            raw_wid = str(meta.get("worker_id") or "").strip()
            session_id = raw_sid or None
            worker_id = raw_wid or None
        except Exception:
            pass
    if not tenant_id:
        tenant_id = (os.environ.get("NEXUS_TENANT_ID") or "").strip()
    if not agent_id:
        agent_id = (os.environ.get("NEXUS_AGENT_ID") or "").strip()
    if strict_mode and (not tenant_id or tenant_id == "tenant-default"):
        raise ConfigurationError("Verified non-default tenant_id is required in staging/production LiveKit rooms.")
    return tenant_id or "tenant-dev", agent_id or "agent-support-01", session_id, worker_id


def _extract_verified_tenant_and_agent(ctx: JobContext, strict_mode: bool) -> Tuple[str, str]:
    """Resolves tenant_id and agent_id from room metadata/name without accepting `tenant-default` in strict mode."""
    t, a, _, _ = _extract_session_context(ctx, strict_mode=strict_mode)
    return t, a


async def nexus_voice_entrypoint(
    ctx: JobContext,
    *,
    deps: Optional[WorkerRuntimeDependencies] = None,
    coordinator: Optional["WorkerCoordinator"] = None,
    stt: Optional[Any] = None,
    tts: Optional[Any] = None,
) -> None:
    """Entrypoint invoked when LiveKit assigns a room to this worker."""
    owns_deps = deps is None and _WORKER_DEPS is None
    resolved_deps = deps or _WORKER_DEPS or bootstrap_worker_dependencies()
    try:
        resolved_coordinator = coordinator or _WORKER_COORDINATOR
        if resolved_coordinator is not None and not resolved_coordinator.is_accepting_sessions:
            raise RuntimeError(
                f"Worker '{resolved_coordinator.worker_id}' is draining or unhealthy and cannot accept new sessions."
            )

        logger.info("Connecting to room '%s' for job '%s'...", ctx.room.name, ctx.job.id)
        tenant_id, agent_id, assigned_sid, assigned_wid = _extract_session_context(
            ctx, strict_mode=resolved_deps.config.strict_mode
        )
        if stt is None or tts is None:
            built_stt, built_tts = build_speech_engines(
                resolved_deps.config,
                tenant_id=tenant_id,
                session_id=(assigned_sid or ctx.job.id),
            )
            stt = stt or built_stt
            tts = tts or built_tts

        agent_cfg = None
        if resolved_deps.config.strict_mode:
            agent_cfg = resolve_authorized_agent_config(
                tenant_id=tenant_id,
                agent_id=agent_id,
                model_repo=resolved_deps.model_repo,
                model_manager=resolved_deps.model_manager,
                strict_mode=True,
            )
            system_prompt = agent_cfg.system_prompt
            model_id: Optional[str] = agent_cfg.model_id
            credential_mode: Optional[str] = agent_cfg.credential_mode
        else:
            agent_rec = resolved_deps.model_repo.get_agent(tenant_id, agent_id)
            if agent_rec is not None:
                agent_cfg = resolve_authorized_agent_config(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    model_repo=resolved_deps.model_repo,
                    model_manager=resolved_deps.model_manager,
                    strict_mode=False,
                )
                system_prompt = agent_cfg.system_prompt
                model_id = agent_cfg.model_id
                credential_mode = agent_cfg.credential_mode
            else:
                system_prompt = "You are a helpful, secure AI voice assistant for Nexus Agent Platform."
                model_id = None
                credential_mode = None

        effective_worker_id = assigned_wid or (
            resolved_coordinator.worker_id if resolved_coordinator is not None else f"livekit-worker-{ctx.job.id}"
        )
        agent = LiveKitVoiceAgent(
            room_name=ctx.room.name,
            participant_identity=f"nexus-agent-{ctx.job.id[:8]}",
            tenant_id=tenant_id,
            agent_id=agent_id,
            stt=stt,
            tts=tts,
            system_prompt=system_prompt,
            disclosure_message="Hello, I am the Nexus AI voice assistant. This call may be recorded.",
            model_manager=resolved_deps.model_manager,
            model_id=model_id,
            credential_mode=credential_mode,
            telephony_repo=resolved_deps.telephony_repo,
            call_sid=ctx.job.id,
            strict_mode=resolved_deps.config.strict_mode,
            agent_config=agent_cfg,
            model_repo=resolved_deps.model_repo,
            runtime_mode=RuntimeConstructionMode.PRODUCTION if resolved_deps.config.strict_mode else RuntimeConstructionMode.TEST_INJECTED,
            worker_id=effective_worker_id,
            session_ownership_store=resolved_deps.model_repo,
            claim_assigned_session=bool(assigned_sid),
            session_id=assigned_sid,
        )

        if resolved_coordinator is not None:
            resolved_coordinator.register_active_session(agent.session)

        audio_tasks: set[asyncio.Task[Any]] = set()
        try:
            # Claim/reserve ownership, start VoiceSession + STT/TTS, and initialize media BEFORE joining room.
            # Defer recording disclosure until ctx.connect + publish_track + caller join so callers hear it.
            await agent.connect_and_start(defer_disclosure=True)
            await ctx.connect(auto_subscribe=agents.AutoSubscribe.AUDIO_ONLY)
            agent.room = ctx.room
            agent_track_pub = None
            if agent.audio_track:
                agent_track_pub = await ctx.room.local_participant.publish_track(agent.audio_track)

            logger.info("Nexus Voice Agent joined room for tenant='%s' agent='%s' session='%s'.", tenant_id, agent_id, agent.session.session_id)

            initial_caller_id: Optional[str] = None
            for p in ctx.room.remote_participants.values():
                pid = str(getattr(p, "identity", "") or "").strip()
                if pid and not pid.startswith("nexus-agent-"):
                    initial_caller_id = pid
                    break

            on_data_received, bind_caller_participant = build_interrupt_data_handler(
                agent=agent,
                local_identity=str(getattr(ctx.room.local_participant, "identity", "") or agent.participant_identity),
                caller_identity=initial_caller_id,
            )

            wait_disconnect = asyncio.Future()
            disclosure_started = False

            async def _run_deferred_disclosure() -> None:
                await execute_deferred_disclosure(
                    agent,
                    track_publication=agent_track_pub,
                    on_failure=lambda exc: (
                        wait_disconnect.set_exception(
                            RuntimeError(f"RECORDING_DISCLOSURE_FAILED:{type(exc).__name__}")
                        )
                        if not wait_disconnect.done()
                        else None
                    ),
                )

            def _maybe_start_disclosure() -> None:
                nonlocal disclosure_started
                if disclosure_started:
                    return
                disclosure_started = True
                t = asyncio.create_task(_run_deferred_disclosure())
                audio_tasks.add(t)
                t.add_done_callback(audio_tasks.discard)

            if initial_caller_id is not None:
                _maybe_start_disclosure()

            @ctx.room.on("participant_connected")
            def on_participant_connected(participant: rtc.RemoteParticipant):
                bind_caller_participant(participant)
                pid = str(getattr(participant, "identity", "") or "").strip()
                if pid and not pid.startswith("nexus-agent-"):
                    _maybe_start_disclosure()

            @ctx.room.on("data_received")
            def on_room_data_received(packet: rtc.DataPacket):
                on_data_received(packet)

            @ctx.room.on("track_subscribed")
            def on_track_subscribed(track: rtc.Track, publication: rtc.TrackPublication, participant: rtc.RemoteParticipant):
                if track.kind == rtc.TrackKind.KIND_AUDIO:
                    audio_stream = rtc.AudioStream(track)
                    t = asyncio.create_task(consume_participant_audio(agent, audio_stream))
                    audio_tasks.add(t)
                    t.add_done_callback(audio_tasks.discard)

            @ctx.room.on("disconnected")
            def on_disconnect():
                if not wait_disconnect.done():
                    wait_disconnect.set_result(None)

            @ctx.room.on("participant_disconnected")
            def on_participant_disconnected(participant: rtc.RemoteParticipant):
                remote_humans = [p for p in ctx.room.remote_participants.values() if not p.identity.startswith("nexus-agent-")]
                if len(remote_humans) == 0 and not wait_disconnect.done():
                    wait_disconnect.set_result(None)

            await wait_disconnect
        finally:
            if resolved_coordinator is not None:
                resolved_coordinator.unregister_active_session(agent.session.session_id)
            for t in list(audio_tasks):
                if not t.done():
                    t.cancel()
            if audio_tasks:
                await asyncio.gather(*list(audio_tasks), return_exceptions=True)
            await agent.disconnect()
            try:
                await ctx.room.disconnect()
            except Exception:
                pass
            logger.info("Nexus Voice Agent disconnected cleanly.")
    finally:
        if owns_deps:
            _close_owned_repository(resolved_deps)


_MAX_INTERRUPT_PAYLOAD_BYTES = 1024
_INTERRUPT_RATE_LIMIT_MAX = 5
_INTERRUPT_RATE_LIMIT_WINDOW_SEC = 1.0


def build_interrupt_data_handler(
    *,
    agent: LiveKitVoiceAgent,
    local_identity: str,
    caller_identity: Optional[str] = None,
    max_payload_bytes: int = _MAX_INTERRUPT_PAYLOAD_BYTES,
    rate_limit_max: int = _INTERRUPT_RATE_LIMIT_MAX,
    rate_limit_window_sec: float = _INTERRUPT_RATE_LIMIT_WINDOW_SEC,
    clock: Callable[[], float] = time.monotonic,
    task_scheduler: Optional[Callable[[Awaitable[Any]], Any]] = None,
    active_tasks: Optional[set[Any]] = None,
) -> Tuple[Callable[[Any], None], Callable[[Any], None]]:
    """
    Builds (on_data_received, bind_caller_participant) for LiveKit room DataChannel
    interrupts with caller-only binding, 1 KB payload cap, strict JSON schema,
    5/s per-session rate limit, strong task tracking, and fail-safe exception isolation.
    """
    bound_caller: Optional[str] = (caller_identity or "").strip() or None
    timestamps: deque[float] = deque()
    schedule = task_scheduler or asyncio.create_task
    tracked_tasks: set[Any] = active_tasks if active_tasks is not None else set()

    def bind_caller_participant(participant: Any) -> None:
        nonlocal bound_caller
        try:
            pid = str(getattr(participant, "identity", "") or "").strip()
            if bound_caller is None and pid and pid != local_identity and not pid.startswith("nexus-agent-"):
                bound_caller = pid
        except Exception as exc:
            logger.warning("Failed to inspect participant for caller binding (%s).", type(exc).__name__)

    async def _dispatch_interrupt() -> None:
        try:
            await agent.handle_user_speech_detected()
        except Exception as exc:
            logger.warning("DataChannel interrupt dispatch failed (%s).", type(exc).__name__)

    def on_data_received(packet: Any) -> None:
        try:
            sender = getattr(packet, "participant", None)
            sender_id = str(getattr(sender, "identity", "") or "").strip()
            if not sender_id or sender_id == local_identity or sender_id.startswith("nexus-agent-"):
                return
            if bound_caller is None or sender_id != bound_caller:
                return

            raw = getattr(packet, "data", None)
            if not isinstance(raw, (bytes, bytearray)) or len(raw) == 0 or len(raw) > max_payload_bytes:
                return

            try:
                parsed = json.loads(bytes(raw).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return

            if not isinstance(parsed, dict) or parsed.get("event") != "interrupt":
                return

            session_obj = getattr(agent, "session", None)
            if session_obj is not None and (
                bool(getattr(session_obj, "_disclosure_in_progress", False))
                or not bool(getattr(session_obj, "disclosure_satisfied", True))
            ):
                return

            now = float(clock())
            while timestamps and (now - timestamps[0]) >= rate_limit_window_sec:
                timestamps.popleft()
            if len(timestamps) >= rate_limit_max:
                return
            timestamps.append(now)

            coro = _dispatch_interrupt()
            try:
                task = schedule(coro)
            except Exception as exc:
                coro.close()
                logger.warning("DataChannel interrupt schedule failed (%s).", type(exc).__name__)
                return
            if task is not None:
                tracked_tasks.add(task)
                if hasattr(task, "add_done_callback"):
                    task.add_done_callback(tracked_tasks.discard)
        except Exception as exc:
            logger.warning("DataChannel interrupt handler error (%s).", type(exc).__name__)

    return on_data_received, bind_caller_participant


async def execute_deferred_disclosure(
    agent: LiveKitVoiceAgent,
    *,
    track_publication: Optional[Any] = None,
    subscription_timeout_sec: float = 10.0,
    disclosure_timeout_sec: float = 15.0,
    on_failure: Optional[Callable[[BaseException], Any]] = None,
) -> None:
    """
    Waits for remote caller subscription on `track_publication` (if provided) and plays
    the deferred recording disclosure within bounded timeouts; on failure or timeout,
    logs an error, fences/disconnects the agent so an undisclosed recording session
    cannot continue silently, and notifies `on_failure`.
    """
    try:
        if track_publication is not None and hasattr(track_publication, "wait_for_subscription"):
            await asyncio.wait_for(track_publication.wait_for_subscription(), timeout=subscription_timeout_sec)
        await asyncio.wait_for(agent.session.play_disclosure(), timeout=disclosure_timeout_sec)
    except BaseException as exc:
        logger.error("Deferred recording disclosure failed (%s); terminating session.", type(exc).__name__)
        try:
            await agent.disconnect(reason="DISCLOSURE_FAILED")
        finally:
            if on_failure is not None:
                on_failure(exc)
        if isinstance(exc, asyncio.CancelledError):
            raise


async def consume_participant_audio(agent: LiveKitVoiceAgent, stream: rtc.AudioStream) -> None:
    """Pushes remote participant WebRTC audio stream into agent VAD and STT."""
    try:
        async for frame in stream:
            if not agent.is_connected:
                break
            await agent.push_audio_frame(frame)
    finally:
        if hasattr(stream, "aclose"):
            try:
                await stream.aclose()
            except Exception:
                pass


def build_worker_options(deps: WorkerRuntimeDependencies, *, port: Optional[int] = None) -> WorkerOptions:
    """Constructs WorkerOptions using the single canonical CanonicalRuntimeConfig.livekit_agent_name."""
    kwargs: Dict[str, Any] = {
        "entrypoint_fnc": nexus_voice_entrypoint,
        "agent_name": deps.config.livekit_agent_name,
    }
    if port is not None:
        kwargs["port"] = int(port)
    return WorkerOptions(**kwargs)


async def run_worker_async(
    *,
    deps: Optional[WorkerRuntimeDependencies] = None,
    coordinator: Optional["WorkerCoordinator"] = None,
    server_runner: Optional[Callable[[WorkerRuntimeDependencies, "WorkerCoordinator"], Awaitable[None]]] = None,
    worker_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    max_capacity: int = 10,
    heartbeat_ttl_sec: float = 30.0,
    heartbeat_interval_sec: float = 10.0,
    worker_http_port: Optional[int] = None,
) -> None:
    """
    Runs the LiveKit worker lifecycle:
    1. Validate runtime configuration & bootstrap PostgreSQL/KMS/ModelManager dependencies.
    2. Register worker in PostgreSQL (`runtime_workers`) and start heartbeats BEFORE accepting jobs.
    3. Run LiveKit AgentServer (or injected `server_runner`) using `config.livekit_agent_name`.
    4. On SIGTERM/SIGINT/cancellation/exit: begin drain, stop accepting assignments, fence sessions,
       stop heartbeats, and transition worker to STOPPED.
    """
    global _WORKER_DEPS, _WORKER_COORDINATOR
    owns_deps = deps is None
    resolved_deps = deps or bootstrap_worker_dependencies()
    resolved_tenant = (tenant_id or os.environ.get("NEXUS_TENANT_ID") or "").strip()
    if resolved_deps.config.strict_mode and (not resolved_tenant or resolved_tenant == "tenant-default"):
        raise ConfigurationError("NEXUS_TENANT_ID (non-default) is required to register worker in staging/production.")
    if not resolved_tenant:
        resolved_tenant = "tenant-dev"

    resolved_worker_id = (
        (worker_id or os.environ.get("NEXUS_WORKER_ID") or "").strip()
        or f"worker-{socket.gethostname()}-{os.getpid()}"
    )
    resolved_coordinator = coordinator or WorkerCoordinator(
        worker_id=resolved_worker_id,
        tenant_id=resolved_tenant,
        model_repo=resolved_deps.model_repo,
        max_capacity=max_capacity,
        heartbeat_ttl_sec=heartbeat_ttl_sec,
        heartbeat_interval_sec=heartbeat_interval_sec,
    )

    _WORKER_DEPS = resolved_deps
    _WORKER_COORDINATOR = resolved_coordinator

    # Register in PostgreSQL and start heartbeat BEFORE accepting LiveKit assignments.
    try:
        resolved_coordinator.start()
    except Exception:
        _WORKER_COORDINATOR = None
        raise

    loop = asyncio.get_running_loop()
    installed_signals = []
    active_server: Optional[AgentServer] = None
    runner_task: Optional[asyncio.Task[Any]] = None
    shutdown_task: Optional[asyncio.Task[Any]] = None

    async def _drain_and_close_server(srv: AgentServer) -> None:
        try:
            await srv.drain()
        except Exception as exc:
            logger.warning("Server drain failed for worker '%s': %s", resolved_coordinator.worker_id, type(exc).__name__)
        finally:
            try:
                await srv.aclose()
            except Exception as exc:
                logger.warning("Server close failed for worker '%s': %s", resolved_coordinator.worker_id, type(exc).__name__)

    def _on_shutdown_signal(sig_name: str) -> None:
        nonlocal shutdown_task
        if shutdown_task is not None and not shutdown_task.done():
            return
        logger.info("Worker '%s' received %s; draining before shutdown.", resolved_coordinator.worker_id, sig_name)
        try:
            resolved_coordinator.begin_drain()
        except Exception as exc:
            logger.warning("Failed to transition worker '%s' to DRAINING: %s", resolved_coordinator.worker_id, type(exc).__name__)
        if active_server is not None:
            shutdown_task = loop.create_task(_drain_and_close_server(active_server))
        elif runner_task is not None and not runner_task.done():
            runner_task.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _on_shutdown_signal, sig.name)
            installed_signals.append(sig)
        except (NotImplementedError, RuntimeError):
            pass

    async def _default_server_runner(d: WorkerRuntimeDependencies, _coord: "WorkerCoordinator") -> None:
        nonlocal active_server
        active_server = AgentServer.from_server_options(build_worker_options(d, port=worker_http_port))
        await active_server.run()

    runner = server_runner or _default_server_runner
    try:
        runner_task = asyncio.create_task(runner(resolved_deps, resolved_coordinator))
        await runner_task
    except asyncio.CancelledError:
        try:
            resolved_coordinator.begin_drain()
        except Exception:
            pass
        if runner_task is not None and not runner_task.done():
            runner_task.cancel()
            try:
                await runner_task
            except (asyncio.CancelledError, Exception):
                pass
    finally:
        for sig in installed_signals:
            try:
                loop.remove_signal_handler(sig)
            except Exception:
                pass
        try:
            await resolved_coordinator.shutdown()
        finally:
            if owns_deps:
                _close_owned_repository(resolved_deps)
            _WORKER_DEPS = None
            _WORKER_COORDINATOR = None


def run_worker() -> None:
    """CLI launcher for LiveKit worker daemon with fail-closed startup and coordinator lifecycle."""
    asyncio.run(run_worker_async())


class WorkerCoordinator:
    """Manages worker registration, periodic DB-time heartbeats, drain mode, and graceful shutdown."""

    def __init__(
        self,
        *,
        worker_id: str,
        tenant_id: str,
        model_repo: Any,
        runtime_instance_id: Optional[str] = None,
        capabilities: Optional[list[str]] = None,
        max_capacity: int = 10,
        heartbeat_ttl_sec: float = 30.0,
        heartbeat_interval_sec: float = 10.0,
    ) -> None:
        import uuid
        self.worker_id = worker_id
        self.tenant_id = tenant_id
        self.model_repo = model_repo
        self.runtime_instance_id = runtime_instance_id or f"inst-{uuid.uuid4().hex[:12]}"
        self.capabilities = list(capabilities or ["voice", "mcp", "n8n"])
        self.max_capacity = int(max_capacity)
        self.heartbeat_ttl_sec = float(heartbeat_ttl_sec)
        self.heartbeat_interval_sec = float(heartbeat_interval_sec)
        self._hb_task: Optional[asyncio.Task[Any]] = None
        self._stopping = False
        self._draining = False
        self._unhealthy = False
        self._active_sessions: Dict[str, Any] = {}

    @property
    def is_accepting_sessions(self) -> bool:
        return not (self._stopping or self._draining or self._unhealthy)

    def register_active_session(self, session: Any) -> None:
        if not self.is_accepting_sessions:
            raise RuntimeError(
                f"Worker '{self.worker_id}' is not accepting new sessions "
                f"(draining={self._draining}, stopping={self._stopping}, unhealthy={self._unhealthy})."
            )
        self._active_sessions[session.session_id] = session

    def unregister_active_session(self, session_id: str) -> None:
        self._active_sessions.pop(session_id, None)

    def start(self) -> Dict[str, Any]:
        rec = self.model_repo.register_worker(
            worker_id=self.worker_id,
            tenant_id=self.tenant_id,
            runtime_instance_id=self.runtime_instance_id,
            capabilities=self.capabilities,
            max_capacity=self.max_capacity,
            heartbeat_ttl_sec=self.heartbeat_ttl_sec,
        )
        self._hb_task = asyncio.create_task(self._heartbeat_loop())
        return rec

    async def _fence_active_sessions(self, reason: str) -> None:
        for sess in list(self._active_sessions.values()):
            try:
                sess._lease_fenced = True
                await sess.terminate(reason=reason)
            except Exception:
                pass
        self._active_sessions.clear()

    async def _heartbeat_loop(self) -> None:
        try:
            while not self._stopping:
                await asyncio.sleep(self.heartbeat_interval_sec)
                if self._stopping:
                    break
                try:
                    await asyncio.to_thread(
                        self.model_repo.heartbeat_worker,
                        worker_id=self.worker_id,
                        tenant_id=self.tenant_id,
                        runtime_instance_id=self.runtime_instance_id,
                        heartbeat_ttl_sec=self.heartbeat_ttl_sec,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._unhealthy = True
                    logger.error("Worker heartbeat failed for '%s': %s", self.worker_id, type(exc).__name__)
                    await self._fence_active_sessions(reason="WORKER_HEARTBEAT_FAILED")
                    break
        except asyncio.CancelledError:
            pass

    def begin_drain(self) -> Dict[str, Any]:
        self._draining = True
        return self.model_repo.transition_worker_state(
            worker_id=self.worker_id,
            tenant_id=self.tenant_id,
            target_state="DRAINING",
            runtime_instance_id=self.runtime_instance_id,
        )

    async def shutdown(self) -> Dict[str, Any]:
        self._stopping = True
        if self._hb_task and not self._hb_task.done():
            self._hb_task.cancel()
            try:
                await asyncio.wait_for(self._hb_task, timeout=2.0)
            except (asyncio.CancelledError, TimeoutError, Exception):
                pass
            self._hb_task = None
        await self._fence_active_sessions(reason="WORKER_SHUTDOWN")
        return await asyncio.to_thread(
            self.model_repo.transition_worker_state,
            worker_id=self.worker_id,
            tenant_id=self.tenant_id,
            target_state="STOPPED",
            runtime_instance_id=self.runtime_instance_id,
        )


if __name__ == "__main__":
    run_worker()

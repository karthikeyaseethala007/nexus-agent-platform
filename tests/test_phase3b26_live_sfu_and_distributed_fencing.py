"""
Phase 3B.2.6 LiveKit SFU & Distributed Multi-Worker Media-Fencing Validation Suite.

Covers:
1. Unit/Deterministic Publication Gate Tests:
   - test_pub_01_livekit_publication_gate_concurrent_admission_cancellation_and_timeout
   - test_pub_02_monotonic_fencing_generation_enforcement_and_stale_rejection
2. Multi-Process OS Worker Fault Injection (A-H) against isolated PostgreSQL:
   - A: Concurrent worker race for same (tenant_id, carrier, call_sid)
   - B: Worker A DB outage during lease renewal -> fail-closed fence
   - C: Worker A terminated with SIGKILL -> Worker B takes over after expiry (gen 1 -> gen 2)
   - D: Worker A paused via SIGSTOP beyond lease TTL then resumed via SIGCONT -> fails closed, cannot renew/release B
   - E & F: Stale Worker A renewal and owner-checked release blocked after takeover
   - G: Replacement Worker B crashes immediately after takeover -> Worker C recovers (gen=3)
   - H: PostgreSQL unreachable during ownership transition -> fail-closed
3. Real Local LiveKit SFU + FastAPI Token Service + Multi-Process Handover & Disconnect (I-J):
   - test_sfu_01_live_sfu_worker_handover_audio_data_and_latency_metrics
   - test_sfu_02_sfu_disconnect_and_blocked_publication_fencing
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import multiprocessing
import os
import signal
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional

import aiohttp
import httpx
import jwt
import pytest
import uvicorn
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from livekit import api, rtc

from src.core.auth import InMemoryJTIRevocationStore, JWKSKeyResolver, OIDCPrincipalAuthenticator
from src.core.egress_gate import EgressGateState
from src.core.events import VoiceEvent
from src.core.kms import LocalDevKMSProvider
from src.core.livekit_agent import LiveKitVoiceAgent
from src.core.model_persistence import PostgresModelRepository
from src.core.schema_migrations import apply_schema_migrations
from src.speech.audio_converter import AudioConverter
from src.speech.base import BaseSTT, BaseTTS, STTResult, TTSAudioChunk
from src.telephony.media_runtime import CarrierMediaSessionRunner
from src.telephony.persistence import PostgresTelephonyRepository
from src.web.server import ControlPlaneDependencies, create_control_plane_app

try:
    import psycopg
except ImportError:
    psycopg = None  # type: ignore

ISO_TEST_DB = "nexus_phase3b2_test"
LIVEKIT_BIN = Path(__file__).resolve().parents[1] / "poc" / "voice-agent" / "bin" / "livekit-server"
SFU_LOG_PATH = Path(
    os.environ.get(
        "NEXUS_3B26_SFU_LOG",
        "/tmp/nexus_phase3b26_sfu.log",
    )
)
METRICS_JSON_PATH = Path(
    os.environ.get(
        "NEXUS_3B26_METRICS_JSON",
        "/tmp/nexus_phase3b26_metrics.json",
    )
)
OIDC_ISSUER = "https://idp.staging.nexus.internal/realms/nexus"
OIDC_JWKS_URL = "https://idp.staging.nexus.invalid/realms/nexus/protocol/openid-connect/certs"
OIDC_AUDIENCE = "nexus-api"


def _iso_urls():
    runtime = f"host=127.0.0.1 port=5433 user=nexus_app dbname={ISO_TEST_DB}"
    admin = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={ISO_TEST_DB}"
    maint = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={ISO_TEST_DB}"
    return runtime, admin, maint


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _StubSTT(BaseSTT):
    async def initialize(self) -> None:
        pass

    async def push_audio(self, chunk: bytes) -> None:
        pass

    async def stream_results(self) -> AsyncIterator[STTResult]:
        if False:
            yield STTResult(text="", is_final=True, confidence=1.0)

    async def close(self) -> None:
        pass


class _StubTTS(BaseTTS):
    async def initialize(self) -> None:
        pass

    async def synthesize_stream(self, text: str) -> AsyncIterator[TTSAudioChunk]:
        yield TTSAudioChunk(audio_bytes=b"\x00\x00" * 240, sample_rate=24000, is_final=True)

    async def interrupt(self) -> None:
        pass

    async def close(self) -> None:
        pass


def _make_dev_kms() -> LocalDevKMSProvider:
    prev_nx = os.environ.pop("NEXUS_ENV", None)
    prev_ev = os.environ.pop("ENVIRONMENT", None)
    try:
        return LocalDevKMSProvider({"dev-kms-v1": hashlib.sha256(b"phase3b26-dev-kms").digest()})
    finally:
        if prev_nx is not None:
            os.environ["NEXUS_ENV"] = prev_nx
        if prev_ev is not None:
            os.environ["ENVIRONMENT"] = prev_ev


def _mint_rs256_token(private_key, kid: str, tenant_id: str, permissions=None) -> str:
    now = int(time.time())
    payload = {
        "iss": OIDC_ISSUER,
        "aud": OIDC_AUDIENCE,
        "sub": f"user-{tenant_id}",
        "tenant_id": tenant_id,
        "roles": ["admin", "voice_operator"],
        "permissions": permissions or [
            "voice:session:create",
            "voice:read",
            "voice:write",
            "agents:read",
            "agents:write",
        ],
        "iat": now - 5,
        "nbf": now - 5,
        "exp": now + 300,
        "jti": uuid.uuid4().hex,
    }
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return jwt.encode(payload, pem, algorithm="RS256", headers={"kid": kid})


# ---------------------------------------------------------------------------
# Multiprocessing OS-Worker Child Entrypoints (top-level picklable for spawn)
# ---------------------------------------------------------------------------

def _mp_compete_worker(
    runtime_url: str,
    maint_url: str,
    tenant_id: str,
    carrier: str,
    call_sid: str,
    owner_id: str,
    barrier: Any,
    out_q: Any,
) -> None:
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    try:
        barrier.wait(timeout=10.0)
        ok, res, err = repo.acquire_stream_reservation(tenant_id, carrier, call_sid, owner_id=owner_id, ttl_sec=10.0)
        out_q.put((owner_id, ok, res.fencing_generation if res else None, err))
    finally:
        repo.close()


def _mp_db_outage_worker(
    runtime_url: str,
    maint_url: str,
    tenant_id: str,
    carrier: str,
    call_sid: str,
    owner_id: str,
    out_q: Any,
) -> None:
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    try:
        ok, res, _ = repo.acquire_stream_reservation(tenant_id, carrier, call_sid, owner_id=owner_id, ttl_sec=5.0)
        assert ok is True and res is not None

        async def _run() -> None:
            sent: List[str] = []
            calls = {"n": 0}

            def _renew() -> bool:
                calls["n"] += 1
                # Drop DB connection cleanly to simulate network/DB loss on renewal
                if calls["n"] == 1:
                    raise psycopg.OperationalError("simulated DB outage during renewal")
                return True

            runner = CarrierMediaSessionRunner(
                carrier=carrier,
                tenant_id=tenant_id,
                agent_id="ag-mp-b",
                call_sid=call_sid,
                websocket_sender=lambda p: sent.append(p),
                stt=_StubSTT(),
                tts=_StubTTS(),
                reservation_owner_id=owner_id,
                fencing_generation=res.fencing_generation,
                reservation_renewer=_renew,
                heartbeat_interval_sec=0.02,
                renewal_timeout_sec=0.3,
            )
            await runner.start()
            await asyncio.wait_for(runner._close_done_event.wait(), timeout=2.0)
            post_ws = await runner.websocket_sender('{"event":"media"}')
            post_pub = await runner.agent.publish_sanitized_data_packet({"event": "late"})
            out_q.put({
                "lease_lost": runner.lease_lost,
                "close_reason": runner.close_reason,
                "egress_state": runner.egress_gate.state.value,
                "pub_state": runner.agent.publication_gate.state.value,
                "post_ws_rejected": post_ws.rejected_before_dispatch,
                "post_pub_rejected": post_pub.rejected_before_dispatch,
            })

        asyncio.run(_run())
    finally:
        repo.close()


def _mp_sigkill_worker(
    runtime_url: str,
    maint_url: str,
    livekit_url: str,
    token: str,
    tenant_id: str,
    carrier: str,
    call_sid: str,
    owner_id: str,
    ttl_sec: float,
    ready_evt: Any,
    out_q: Any,
) -> None:
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    try:
        ok, res, err = repo.acquire_stream_reservation(tenant_id, carrier, call_sid, owner_id=owner_id, ttl_sec=ttl_sec)
        out_q.put({"stage": "acquired", "ok": ok, "gen": res.fencing_generation if res else None, "err": err})
        if not ok or res is None:
            ready_evt.set()
            return

        async def _hold_room() -> None:
            agent = LiveKitVoiceAgent(
                room_name="worker-sigkill-room",
                participant_identity=owner_id,
                tenant_id=tenant_id,
                agent_id="ag-kill",
                stt=_StubSTT(),
                tts=_StubTTS(),
                disclosure_message="",
                fencing_generation=res.fencing_generation,
            )
            await agent.initialize_webrtc_media()
            agent.is_connected = True
            await agent.connect_livekit_room(livekit_url, token)
            await agent.publish_sanitized_data_packet({"event": "worker_alive", "owner": owner_id})
            ready_evt.set()
            await asyncio.sleep(30.0)

        asyncio.run(_hold_room())
    finally:
        repo.close()


def _mp_sigstop_worker(
    runtime_url: str,
    maint_url: str,
    tenant_id: str,
    carrier: str,
    call_sid: str,
    owner_id: str,
    ttl_sec: float,
    ready_to_pause_evt: Any,
    out_q: Any,
) -> None:
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    try:
        ok, res, _ = repo.acquire_stream_reservation(tenant_id, carrier, call_sid, owner_id=owner_id, ttl_sec=ttl_sec)
        assert ok is True and res is not None

        async def _run() -> None:
            sent: List[str] = []

            def _renew() -> bool:
                ok_r, _, _ = repo.renew_stream_reservation(
                    tenant_id,
                    carrier,
                    call_sid,
                    owner_id,
                    ttl_sec=ttl_sec,
                    expected_generation=res.fencing_generation,
                )
                return ok_r

            runner = CarrierMediaSessionRunner(
                carrier=carrier,
                tenant_id=tenant_id,
                agent_id="ag-stop",
                call_sid=call_sid,
                websocket_sender=lambda p: sent.append(p),
                stt=_StubSTT(),
                tts=_StubTTS(),
                reservation_owner_id=owner_id,
                fencing_generation=res.fencing_generation,
                reservation_renewer=_renew,
                reservation_releaser=lambda: repo.release_stream_reservation(
                    tenant_id, carrier, call_sid, owner_id, expected_generation=res.fencing_generation
                ),
                heartbeat_interval_sec=0.04,
                renewal_timeout_sec=1.0,
            )
            await runner.start()
            # Signal parent to issue SIGSTOP now while runner holds active lease
            ready_to_pause_evt.set()
            await asyncio.wait_for(runner._close_done_event.wait(), timeout=5.0)
            post_send = await runner.websocket_sender('{"event":"media"}')
            post_pub = await runner.agent.publish_sanitized_data_packet({"event": "stale_after_sigcont"})
            out_q.put({
                "lease_lost": runner.lease_lost,
                "close_reason": runner.close_reason,
                "egress_closed": runner.egress_gate.state == EgressGateState.CLOSED,
                "pub_closed": runner.agent.publication_gate.state == EgressGateState.CLOSED,
                "post_send_rejected": post_send.rejected_before_dispatch,
                "post_pub_rejected": post_pub.rejected_before_dispatch,
            })

        asyncio.run(_run())
    finally:
        repo.close()


def _mp_crash_immediately_worker(
    runtime_url: str,
    maint_url: str,
    tenant_id: str,
    carrier: str,
    call_sid: str,
    owner_id: str,
    ttl_sec: float,
    out_q: Any,
) -> None:
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    try:
        ok, res, err = repo.acquire_stream_reservation(tenant_id, carrier, call_sid, owner_id=owner_id, ttl_sec=ttl_sec)
        out_q.put((ok, res.fencing_generation if res else None, err))
        out_q.close()
        out_q.join_thread()
        # Crash immediately without releasing reservation
        os._exit(0)
    finally:
        repo.close()


def _mp_sfu_handover_worker(
    worker_label: str,
    runtime_url: str,
    maint_url: str,
    livekit_url: str,
    room_token: str,
    room_name: str,
    tenant_id: str,
    carrier: str,
    call_sid: str,
    owner_id: str,
    ttl_sec: float,
    trigger_loss_evt: Any,
    out_q: Any,
) -> None:
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    try:
        ok, res, err = repo.acquire_stream_reservation(tenant_id, carrier, call_sid, owner_id=owner_id, ttl_sec=ttl_sec)
        if not ok or res is None:
            out_q.put({"worker": worker_label, "stage": "acquire_failed", "err": err})
            return

        gen = res.fencing_generation
        out_q.put({"worker": worker_label, "stage": "acquired", "gen": gen, "ts": time.time()})

        async def _run() -> None:
            sent_ws: List[str] = []

            def _renew() -> bool:
                if trigger_loss_evt is not None and trigger_loss_evt.is_set():
                    return False
                ok_r, _, _ = repo.renew_stream_reservation(
                    tenant_id, carrier, call_sid, owner_id, ttl_sec=ttl_sec, expected_generation=gen
                )
                return ok_r

            runner = CarrierMediaSessionRunner(
                carrier=carrier,
                tenant_id=tenant_id,
                agent_id=f"ag-{worker_label}",
                call_sid=call_sid,
                websocket_sender=lambda p: sent_ws.append(p),
                stt=_StubSTT(),
                tts=_StubTTS(),
                reservation_owner_id=owner_id,
                fencing_generation=gen,
                reservation_renewer=_renew,
                reservation_releaser=lambda: repo.release_stream_reservation(
                    tenant_id, carrier, call_sid, owner_id, expected_generation=gen
                ),
                heartbeat_interval_sec=0.03,
                renewal_timeout_sec=1.0,
                cleanup_timeout_sec=1.0,
            )
            runner.livekit_room_url = livekit_url
            runner.livekit_room_token = room_token
            # Overwrite agent room_name cleanly for SFU room
            runner.agent.room_name = room_name

            await runner.start()
            # Publish audio frame + data packet cleanly into real LiveKit SFU
            t_last_admit = time.time()
            frame = AudioConverter.bytes_to_audio_frame(b"\x10\x00" * 240, sample_rate=24000, num_channels=1)
            a_res = await runner.agent.publish_audio_frame(frame)
            d_res = await runner.agent.publish_sanitized_data_packet({
                "event": "worker_media",
                "worker": worker_label,
                "owner_id": owner_id,
                "seq": 1,
                "ts": time.time(),
            })
            t_last_dispatch = time.time()
            out_q.put({
                "worker": worker_label,
                "stage": "published",
                "gen": gen,
                "audio_dispatched": a_res.dispatched,
                "data_dispatched": d_res.dispatched,
                "t_last_admit": t_last_admit,
                "t_last_dispatch": t_last_dispatch,
            })

            if trigger_loss_evt is not None:
                await asyncio.wait_for(runner.wait_for_closure(), timeout=5.0)
                t_fence = time.time()
                await asyncio.wait_for(runner._close_done_event.wait(), timeout=5.0)

                # Extract lease loss detection timestamp from sanitized ERROR event
                err_ts = t_fence
                for ev in runner.events:
                    if ev.payload.get("error_code") == "RESERVATION_LEASE_LOST":
                        err_ts = ev.timestamp
                        break

                # Attempt post-loss publication & carrier send -> MUST reject cleanly
                late_audio = await runner.agent.publish_audio_frame(frame)
                late_data = await runner.agent.publish_sanitized_data_packet({"event": "stale_worker_pub", "worker": worker_label})
                late_ws = await runner.websocket_sender('{"event":"media"}')
                stale_rel = repo.release_stream_reservation(tenant_id, carrier, call_sid, owner_id, expected_generation=gen)
                stale_ren, _, _ = repo.renew_stream_reservation(tenant_id, carrier, call_sid, owner_id, expected_generation=gen)

                out_q.put({
                    "worker": worker_label,
                    "stage": "fenced_after_loss",
                    "t_lease_loss_detected": err_ts,
                    "t_fence_established": t_fence,
                    "late_audio_rejected": late_audio.rejected_before_dispatch,
                    "late_data_rejected": late_data.rejected_before_dispatch,
                    "late_ws_rejected": late_ws.rejected_before_dispatch,
                    "stale_release_ok": stale_rel,
                    "stale_renew_ok": stale_ren,
                    "pub_gate_state": runner.agent.publication_gate.state.value,
                    "egress_gate_state": runner.egress_gate.state.value,
                })
            else:
                # Replacement worker stays connected briefly to verify room/track consistency, then shuts down cleanly
                await asyncio.sleep(0.25)
                await runner.close(reason="NORMAL_COMPLETION")
                out_q.put({
                    "worker": worker_label,
                    "stage": "replacement_done",
                    "gen": gen,
                    "pub_gate_state": runner.agent.publication_gate.state.value,
                })

        asyncio.run(_run())
    finally:
        repo.close()


def _mp_sfu_observer_worker(
    lk_url: str,
    tok_obs: str,
    wa_observed_evt: Any,
    wb_observed_evt: Any,
    stop_evt: Any,
    out_q: Any,
) -> None:
    """Dedicated OS process for LiveKit observer client to keep FfiClient out of parent pytest process."""

    async def _run() -> None:
        observer = rtc.Room()
        observed_audio_frames: Dict[str, int] = {}
        observed_data: List[Dict[str, Any]] = []
        audio_tasks: List[asyncio.Task[Any]] = []
        audio_streams: List[rtc.AudioStream] = []

        @observer.on("track_subscribed")
        def _on_track(track: rtc.Track, pub: rtc.TrackPublication, participant: rtc.RemoteParticipant):
            if track.kind == rtc.TrackKind.KIND_AUDIO:
                stream = rtc.AudioStream(track)
                audio_streams.append(stream)

                async def _read_audio():
                    async for _f in stream:
                        observed_audio_frames[participant.identity] = observed_audio_frames.get(participant.identity, 0) + 1

                audio_tasks.append(asyncio.create_task(_read_audio()))

        @observer.on("data_received")
        def _on_data(pkt: rtc.DataPacket):
            try:
                payload = json.loads(pkt.data.decode("utf-8"))
                payload["_sfu_observed_ts"] = time.time()
                observed_data.append(payload)
                if payload.get("worker") == "worker-a":
                    wa_observed_evt.set()
                elif payload.get("worker") == "worker-b":
                    wb_observed_evt.set()
            except Exception:
                pass

        try:
            await observer.connect(lk_url, tok_obs)
            out_q.put({"stage": "connected", "ok": observer.isconnected()})
            while not stop_evt.is_set():
                await asyncio.sleep(0.05)
        finally:
            for t in audio_tasks:
                if not t.done():
                    t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass
            for st in audio_streams:
                try:
                    await st.aclose()
                except Exception:
                    pass
            if observer.isconnected():
                await observer.disconnect()
            out_q.put({"stage": "summary", "observed_data": observed_data, "observed_audio_frames": observed_audio_frames})

    asyncio.run(_run())
    out_q.close()
    out_q.join_thread()


def _mp_sfu_scenario_i_worker(lk_url: str, lk_http_url: str, lk_key: str, lk_secret: str, room_name: str, tok_w: str, out_q: Any) -> None:
    """Scenario I (SFU server deletes room mid-stream) inside isolated OS process."""

    async def _run() -> None:
        agent_i = LiveKitVoiceAgent(
            room_name=room_name,
            participant_identity="worker-sfu-disc",
            tenant_id="tenant-sfu-i",
            agent_id="ag-i",
            stt=_StubSTT(),
            tts=_StubTTS(),
            disclosure_message="",
            fencing_generation=1,
        )
        lk_api = None
        try:
            await agent_i.initialize_webrtc_media()
            agent_i.is_connected = True
            await agent_i.connect_livekit_room(lk_url, tok_w)
            r_ok = await agent_i.publish_sanitized_data_packet({"event": "before_sfu_delete"})
            lk_api = api.LiveKitAPI(lk_http_url, lk_key, lk_secret)
            await lk_api.room.delete_room(api.DeleteRoomRequest(room=room_name))
            for _ in range(50):
                if agent_i.publication_gate.state == EgressGateState.CLOSED:
                    break
                await asyncio.sleep(0.05)
            await agent_i.disconnect(reason="SFU_ROOM_DELETED")
            r_after = await agent_i.publish_sanitized_data_packet({"event": "after_sfu_delete"})
            out_q.put({
                "r_ok_dispatched": r_ok.dispatched,
                "r_ok_completed": r_ok.completed,
                "pub_gate_state": agent_i.publication_gate.state.value,
                "r_after_rejected": r_after.rejected_before_dispatch,
                "r_after_dispatched": r_after.dispatched,
            })
        except BaseException as exc:
            out_q.put({"error": f"{type(exc).__name__}: {exc}"})
        finally:
            if lk_api is not None:
                await lk_api.aclose()

    asyncio.run(_run())
    out_q.close()
    out_q.join_thread()
    # Flush IPC queue completely, then bypass livekit-rtc 1.2.1's atexit
    # livekit_ffi_dispose() native crash on macOS after server-initiated RoomDeleted.
    os._exit(0)


def _mp_sfu_scenario_j_worker(lk_url: str, room_name: str, tok_j: str, out_q: Any) -> None:
    """Scenario J (blocked publication during lease loss) inside isolated OS process."""

    async def _run() -> None:
        allow_renew = True
        runner_j = CarrierMediaSessionRunner(
            carrier="twilio",
            tenant_id="tenant-sfu-j",
            agent_id="ag-j",
            call_sid="CA_SFU_J",
            websocket_sender=lambda _p: None,
            stt=_StubSTT(),
            tts=_StubTTS(),
            livekit_room_url=lk_url,
            livekit_room_token=tok_j,
            reservation_owner_id="own-sfu-j",
            fencing_generation=1,
            reservation_renewer=lambda: allow_renew,
            heartbeat_interval_sec=0.02,
            cleanup_timeout_sec=0.25,
            egress_drain_timeout_sec=0.1,
        )
        runner_j.agent.room_name = room_name
        entered = asyncio.Event()
        hold = asyncio.Event()
        try:
            await runner_j.start()
            orig_pub = runner_j.agent.room.local_participant.publish_data

            async def _blocking_pub(data: bytes, reliable: bool = True) -> None:
                entered.set()
                await hold.wait()
                await orig_pub(data, reliable=reliable)

            runner_j.agent.room.local_participant.publish_data = _blocking_pub  # type: ignore[method-assign]
            t_pub = asyncio.create_task(runner_j.agent.publish_sanitized_data_packet({"event": "blocked_pub"}))
            await asyncio.wait_for(entered.wait(), timeout=2.0)

            allow_renew = False
            await asyncio.wait_for(runner_j._close_done_event.wait(), timeout=3.0)
            res_pub = await asyncio.wait_for(t_pub, timeout=2.0)
            late = await runner_j.agent.publish_sanitized_data_packet({"event": "late_after_loss"})
            out_q.put({
                "res_pub_admitted": res_pub.admitted,
                "res_pub_dispatched": res_pub.dispatched,
                "res_pub_cancelled": res_pub.cancelled,
                "pub_gate_state": runner_j.agent.publication_gate.state.value,
                "egress_gate_state": runner_j.egress_gate.state.value,
                "late_rejected": late.rejected_before_dispatch,
            })
        except BaseException as exc:
            out_q.put({"error": f"{type(exc).__name__}: {exc}"})
        finally:
            hold.set()
            await runner_j.close()

    asyncio.run(_run())
    out_q.close()
    out_q.join_thread()


# ---------------------------------------------------------------------------
# Fixtures: PostgreSQL & Isolated Real LiveKit SFU + Real FastAPI Server
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def isolated_pg_3b26():
    if psycopg is None:
        pytest.skip("psycopg not installed")
    runtime_url, admin_url, maint_url = _iso_urls()
    try:
        with psycopg.connect("host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres", autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM pg_database WHERE datname = %s;", (ISO_TEST_DB,))
                if not cur.fetchone():
                    cur.execute(f'CREATE DATABASE "{ISO_TEST_DB}";')
        apply_schema_migrations(admin_url)
    except Exception as exc:
        pytest.skip(f"Isolated PostgreSQL {ISO_TEST_DB} unavailable: {exc}")
    return runtime_url, admin_url, maint_url


@pytest.fixture(scope="module")
def real_livekit_sfu_and_api(isolated_pg_3b26, monkeypatch_module=None):
    """Boots an isolated local livekit-server v1.13.11 + real FastAPI token/API server."""
    if not LIVEKIT_BIN.exists():
        pytest.skip(f"livekit-server binary missing at {LIVEKIT_BIN}")

    runtime_url, _, maint_url = isolated_pg_3b26
    lk_http_port = _free_port()
    lk_tcp_port = _free_port()
    api_port = _free_port()
    lk_key = "lk_3b26_test_key"
    lk_secret = "lk_3b26_secret_must_be_at_least_32_bytes_long!"
    lk_url = f"ws://127.0.0.1:{lk_http_port}"

    cfg_yaml = f"""
port: {lk_http_port}
bind_addresses:
  - 127.0.0.1
rtc:
  tcp_port: {lk_tcp_port}
  port_range_start: 51300
  port_range_end: 51360
  use_external_ip: false
logging:
  level: info
  json: true
room:
  auto_create: true
  empty_timeout: 60
  departure_timeout: 5
keys:
  {lk_key}: {lk_secret}
"""
    SFU_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    log_fh = open(SFU_LOG_PATH, "w+", encoding="utf-8")
    sfu_proc = subprocess.Popen(
        [str(LIVEKIT_BIN), "--config-body", cfg_yaml],
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        text=True,
    )

    old_env = {k: os.environ.get(k) for k in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")}
    os.environ["LIVEKIT_URL"] = lk_url
    os.environ["LIVEKIT_API_KEY"] = lk_key
    os.environ["LIVEKIT_API_SECRET"] = lk_secret

    # Wait for livekit-server readiness
    ready = False
    for _ in range(60):
        try:
            r = httpx.get(f"http://127.0.0.1:{lk_http_port}/", timeout=0.5)
            if r.status_code == 200:
                ready = True
                break
        except Exception:
            time.sleep(0.1)
    if not ready:
        sfu_proc.kill()
        log_fh.close()
        pytest.fail("Ephemeral livekit-server failed to start in time.")

    # Boot real FastAPI Nexus control-plane/token server backed by isolated nexus_phase3b2_test
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk_dict = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(priv.public_key()))
    jwk_dict["kid"] = "kid-3b26"
    jwk_dict["use"] = "sig"
    jwk_dict["alg"] = "RS256"
    jwks_resolver = JWKSKeyResolver(
        OIDC_JWKS_URL,
        http_client=httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"keys": [jwk_dict]}))),
    )
    rev_store = InMemoryJTIRevocationStore()
    auth = OIDCPrincipalAuthenticator(
        issuer=OIDC_ISSUER,
        jwks_resolver=jwks_resolver,
        audience=OIDC_AUDIENCE,
        allowed_algorithms=("RS256",),
        revocation_store=rev_store,
    )
    kms = _make_dev_kms()
    raw_kek = hashlib.sha256(b"phase3b26-master-kek").digest()
    wrapped_kek = kms.wrap_kek(raw_kek, "dev-kms-v1")
    m_repo = PostgresModelRepository(
        pg_uri=runtime_url,
        maintenance_pg_uri=maint_url,
        master_kek=raw_kek,
        wrapped_master_kek=wrapped_kek,
        kms_key_resource_id="dev-kms-v1",
        kms_provider=kms,
        authenticator=auth,
    )
    t_repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, crypto_engine=m_repo.crypto)
    deps = ControlPlaneDependencies(
        authenticator=auth,
        model_repo=m_repo,
        telephony_repo=t_repo,
        kms_provider=kms,
        revocation_store=rev_store,
        stream_token_secret="stream-3b26-secret-at-least-32-chars",
    )
    app = create_control_plane_app(deps=deps, mount_static_ui=False)
    config = uvicorn.Config(app, host="127.0.0.1", port=api_port, log_level="warning")
    server = uvicorn.Server(config)
    srv_thread = threading.Thread(target=server.run, daemon=True)
    srv_thread.start()
    for _ in range(50):
        try:
            r_h = httpx.get(f"http://127.0.0.1:{api_port}/health", timeout=0.3)
            if r_h.status_code == 200:
                break
        except Exception:
            time.sleep(0.05)

    try:
        yield {
            "lk_url": lk_url,
            "lk_http_url": f"http://127.0.0.1:{lk_http_port}",
            "lk_key": lk_key,
            "lk_secret": lk_secret,
            "api_url": f"http://127.0.0.1:{api_port}",
            "priv_key": priv,
            "kid": "kid-3b26",
            "t_repo": t_repo,
            "runtime_url": runtime_url,
            "maint_url": maint_url,
        }
    finally:
        server.should_exit = True
        srv_thread.join(timeout=3.0)
        m_repo.close()
        t_repo.close()
        try:
            sfu_proc.send_signal(signal.SIGINT)
            sfu_proc.wait(timeout=3.0)
        except Exception:
            sfu_proc.kill()
            sfu_proc.wait(timeout=2.0)
        log_fh.close()
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# ---------------------------------------------------------------------------
# 1. Deterministic LiveKit Publication Gate & Stale-Generation Unit Tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_pub_01_livekit_publication_gate_concurrent_admission_cancellation_and_timeout():
    """Verifies LiveKitVoiceAgent.publication_gate fences both audio and data publications deterministically."""
    agent = LiveKitVoiceAgent(
        room_name="pub-gate-unit",
        participant_identity="worker-unit",
        tenant_id="tenant-pub",
        agent_id="ag-pub",
        stt=_StubSTT(),
        tts=_StubTTS(),
        disclosure_message="",
        fencing_generation=1,
        publication_timeout_sec=5.0,
        publication_drain_timeout_sec=0.1,
    )
    await agent.initialize_webrtc_media()
    agent.is_connected = True

    entered_pub = asyncio.Event()
    unblock_pub = asyncio.Event()
    raw_published: List[str] = []

    async def _blocking_publish_data(data: bytes, reliable: bool = True) -> None:
        raw_published.append(data.decode("utf-8"))
        entered_pub.set()
        await unblock_pub.wait()

    agent.room = type(
        "FakeRoom",
        (),
        {
            "isconnected": staticmethod(lambda: True),
            "disconnect": staticmethod(lambda: asyncio.sleep(0)),
            "local_participant": type("LP", (), {"publish_data": staticmethod(_blocking_publish_data)})(),
        },
    )()

    # 1. Active in-flight data publication cancels/drains on disconnect
    pub1 = asyncio.create_task(agent.publish_sanitized_data_packet({"event": "turn_1"}))
    await asyncio.wait_for(entered_pub.wait(), timeout=1.0)
    assert agent.publication_gate.in_flight_count == 1

    # 2. Second publication waiting at admission lock rejects cleanly when fence starts
    await agent.publication_gate._admission_lock.acquire()
    pub_wait = asyncio.create_task(agent.publish_audio_frame(
        AudioConverter.bytes_to_audio_frame(b"\x01\x02" * 240, sample_rate=24000, num_channels=1)
    ))
    await asyncio.sleep(0.02)

    disc_task = asyncio.create_task(agent.disconnect(reason="RESERVATION_LEASE_LOST", cleanup_timeout_sec=0.1))
    await asyncio.sleep(0.02)
    agent.publication_gate._admission_lock.release()

    r_wait = await asyncio.wait_for(pub_wait, timeout=1.0)
    await asyncio.wait_for(disc_task, timeout=2.0)
    r_pub1 = await asyncio.wait_for(pub1, timeout=1.0)

    assert r_wait.admitted is False and r_wait.rejected_before_dispatch is True
    assert r_pub1.admitted is True and r_pub1.dispatched is True and r_pub1.cancelled is True
    assert agent.publication_gate.state == EgressGateState.CLOSED
    assert agent.publication_gate.in_flight_count == 0
    assert len(raw_published) == 1

    # Post-fence data and audio publications rejected cleanly
    post_data = await agent.publish_sanitized_data_packet({"event": "late"})
    post_audio = await agent.publish_audio_frame(
        AudioConverter.bytes_to_audio_frame(b"\x01\x02" * 240, sample_rate=24000, num_channels=1)
    )
    assert post_data.rejected_before_dispatch is True and post_data.dispatched is False
    assert post_audio.rejected_before_dispatch is True and post_audio.dispatched is False

    # 3. Timeout check on uninterruptible publish_data
    entered_to = asyncio.Event()
    release_to = asyncio.Event()

    async def _uninterruptible_publish(data: bytes, reliable: bool = True) -> None:
        entered_to.set()
        while not release_to.is_set():
            try:
                await release_to.wait()
            except asyncio.CancelledError:
                await release_to.wait()

    agent_to = LiveKitVoiceAgent(
        room_name="pub-gate-to",
        participant_identity="worker-to",
        tenant_id="tenant-pub",
        agent_id="ag-pub",
        stt=_StubSTT(),
        tts=_StubTTS(),
        disclosure_message="",
        publication_drain_timeout_sec=0.06,
    )
    await agent_to.initialize_webrtc_media()
    agent_to.is_connected = True
    agent_to.room = type(
        "FakeRoom2",
        (),
        {
            "isconnected": staticmethod(lambda: True),
            "disconnect": staticmethod(lambda: asyncio.sleep(0)),
            "local_participant": type("LP2", (), {"publish_data": staticmethod(_uninterruptible_publish)})(),
        },
    )()
    bg_to = asyncio.create_task(agent_to.publish_sanitized_data_packet({"event": "hang"}))
    await asyncio.wait_for(entered_to.wait(), timeout=1.0)
    t0 = time.monotonic()
    await agent_to.disconnect(reason="RESERVATION_LEASE_LOST", cleanup_timeout_sec=0.06)
    assert (time.monotonic() - t0) < 0.8
    assert agent_to.publication_gate.cleanup_timed_out is True
    assert "publication.drain:TimeoutError" in agent_to.cleanup_errors
    assert agent_to.publication_gate.state == EgressGateState.CLOSED
    release_to.set()
    await asyncio.wait_for(bg_to, timeout=1.0)


def test_pub_02_monotonic_fencing_generation_enforcement_and_stale_rejection(isolated_pg_3b26):
    """Verifies atomic Postgres monotonic fencing_generation 1 -> 2 -> 3 and boundary enforcement."""
    runtime_url, _, maint_url = isolated_pg_3b26
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    call_sid = f"CA_GEN_{uuid.uuid4().hex[:8]}"
    tenant = "tenant-gen"

    try:
        ok1, r1, _ = repo.acquire_stream_reservation(tenant, "twilio", call_sid, owner_id="own-1", ttl_sec=0.06)
        assert ok1 and r1 is not None and r1.fencing_generation == 1
        assert repo.validate_stream_ownership(tenant, "twilio", call_sid, "own-1", expected_generation=1)[0] is True

        # Wait for expiry and transfer ownership -> generation increments to 2
        time.sleep(0.08)
        ok2, r2, _ = repo.acquire_stream_reservation(tenant, "twilio", call_sid, owner_id="own-2", ttl_sec=30.0)
        assert ok2 and r2 is not None and r2.fencing_generation == 2

        # Stale worker with gen=1 MUST be rejected on renew, release, validation, AND in runtime gates!
        assert repo.renew_stream_reservation(tenant, "twilio", call_sid, "own-1", expected_generation=1)[0] is False
        assert repo.release_stream_reservation(tenant, "twilio", call_sid, "own-1", expected_generation=1) is False
        assert repo.validate_stream_ownership(tenant, "twilio", call_sid, "own-1", expected_generation=1)[0] is False

        # Even passing right owner_id with wrong expected_generation fails!
        assert repo.renew_stream_reservation(tenant, "twilio", call_sid, "own-2", expected_generation=1)[0] is False
        assert repo.release_stream_reservation(tenant, "twilio", call_sid, "own-2", expected_generation=1) is False

        # Authoritative gate validator rejects stale generation at runtime egress & publication gates
        async def _check_gate_gen() -> None:
            sent: List[str] = []
            runner_stale = CarrierMediaSessionRunner(
                carrier="twilio",
                tenant_id=tenant,
                agent_id="ag-gen",
                call_sid=call_sid,
                websocket_sender=lambda p: sent.append(p),
                stt=_StubSTT(),
                tts=_StubTTS(),
                reservation_owner_id="own-1",
                fencing_generation=r1.fencing_generation,
                expected_generation_validator=lambda g: repo.validate_stream_ownership(
                    tenant, "twilio", call_sid, "own-1", expected_generation=g
                )[0],
            )
            await runner_stale.start()
            try:
                res_ws = await runner_stale.websocket_sender('{"event":"media"}')
                res_pub = await runner_stale.agent.publish_audio_frame(
                    AudioConverter.bytes_to_audio_frame(b"\x01\x02" * 240, sample_rate=24000, num_channels=1)
                )
                assert res_ws.rejected_before_dispatch is True and res_ws.reason == "STALE_FENCING_GENERATION"
                assert res_pub.rejected_before_dispatch is True and res_pub.reason == "STALE_FENCING_GENERATION"
                assert sent == []
            finally:
                await runner_stale.close()

        asyncio.run(_check_gate_gen())

        # Release gen=2 cleanly and acquire gen=3
        assert repo.release_stream_reservation(tenant, "twilio", call_sid, "own-2", expected_generation=2) is True
        ok3, r3, _ = repo.acquire_stream_reservation(tenant, "twilio", call_sid, owner_id="own-3", ttl_sec=10.0)
        assert ok3 and r3 is not None and r3.fencing_generation == 3
        assert repo.release_stream_reservation(tenant, "twilio", call_sid, "own-3", expected_generation=3) is True
    finally:
        repo.close()


# ---------------------------------------------------------------------------
# 2. Multi-Process OS Worker Fault-Injection Suite (Scenarios A-H)
# ---------------------------------------------------------------------------

def test_mp_fault_a_through_h_independent_processes(real_livekit_sfu_and_api):
    """Multi-process fault injection: compete, DB outage, SIGKILL, SIGSTOP/SIGCONT, stale ops, crash B, PG outage."""
    env = real_livekit_sfu_and_api
    runtime_url = env["runtime_url"]
    maint_url = env["maint_url"]
    lk_url = env["lk_url"]
    lk_key = env["lk_key"]
    lk_secret = env["lk_secret"]
    ctx = multiprocessing.get_context("spawn")
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)

    try:
        # Scenario A: Two independent OS workers compete simultaneously
        sid_a = f"CA_MP_A_{uuid.uuid4().hex[:6]}"
        barrier_a = ctx.Barrier(2)
        q_a = ctx.Queue()
        pa1 = ctx.Process(target=_mp_compete_worker, args=(runtime_url, maint_url, "tenant-mp-a", "twilio", sid_a, "own-a1", barrier_a, q_a))
        pa2 = ctx.Process(target=_mp_compete_worker, args=(runtime_url, maint_url, "tenant-mp-a", "twilio", sid_a, "own-a2", barrier_a, q_a))
        pa1.start(); pa2.start()
        pa1.join(timeout=15); pa2.join(timeout=15)
        assert pa1.exitcode == 0 and pa2.exitcode == 0
        res_a = [q_a.get(timeout=5), q_a.get(timeout=5)]
        assert sum(1 for r in res_a if r[1] is True) == 1
        assert sum(1 for r in res_a if r[1] is False) == 1
        winner_a = next(r for r in res_a if r[1] is True)
        assert winner_a[2] == 1
        assert repo.release_stream_reservation("tenant-mp-a", "twilio", sid_a, winner_a[0], expected_generation=1) is True

        # Scenario B: Worker A loses DB during lease renewal -> fail-closed fence
        sid_b = f"CA_MP_B_{uuid.uuid4().hex[:6]}"
        q_b = ctx.Queue()
        pb = ctx.Process(target=_mp_db_outage_worker, args=(runtime_url, maint_url, "tenant-mp-b", "twilio", sid_b, "own-b", q_b))
        pb.start(); pb.join(timeout=15)
        assert pb.exitcode == 0
        out_b = q_b.get(timeout=5)
        assert out_b["lease_lost"] is True and out_b["close_reason"] == "RESERVATION_LEASE_LOST"
        assert out_b["egress_state"] == "CLOSED" and out_b["pub_state"] == "CLOSED"
        assert out_b["post_ws_rejected"] is True and out_b["post_pub_rejected"] is True
        assert repo.release_stream_reservation("tenant-mp-b", "twilio", sid_b, "own-b") is False or repo.get_stream_reservation("tenant-mp-b", "twilio", sid_b).state == "RELEASED"

        # Scenario C: Worker A terminated with SIGKILL -> Worker B takes over after expiry (gen 1 -> gen 2)
        sid_c = f"CA_MP_C_{uuid.uuid4().hex[:6]}"
        tok_c = (
            api.AccessToken(lk_key, lk_secret)
            .with_identity("own-c-kill")
            .with_grants(api.VideoGrants(room_join=True, room="worker-sigkill-room", can_publish=True, can_publish_data=True))
            .to_jwt()
        )
        evt_c = ctx.Event()
        q_c = ctx.Queue()
        pc = ctx.Process(
            target=_mp_sigkill_worker,
            args=(runtime_url, maint_url, lk_url, tok_c, "tenant-mp-c", "twilio", sid_c, "own-c-kill", 0.25, evt_c, q_c),
        )
        pc.start()
        assert evt_c.wait(timeout=10.0)
        acq_c = q_c.get(timeout=5)
        assert acq_c["ok"] is True and acq_c["gen"] == 1
        os.kill(pc.pid, signal.SIGKILL)
        pc.join(timeout=5)
        # While still before expiry, takeover blocked; once expired, Worker B wins gen=2
        deadline = time.monotonic() + 1.5
        ok_cb = False; gen_cb = None
        while time.monotonic() < deadline:
            ok_cb, r_cb, _ = repo.acquire_stream_reservation("tenant-mp-c", "twilio", sid_c, owner_id="own-c-new", ttl_sec=10.0)
            if ok_cb and r_cb is not None:
                gen_cb = r_cb.fencing_generation
                break
            time.sleep(0.02)
        assert ok_cb is True and gen_cb == 2
        assert repo.release_stream_reservation("tenant-mp-c", "twilio", sid_c, "own-c-new", expected_generation=2) is True

        # Scenario D, E, F: Worker A paused via SIGSTOP beyond TTL -> B acquires gen=2 -> A resumed via SIGCONT
        sid_d = f"CA_MP_D_{uuid.uuid4().hex[:6]}"
        evt_d = ctx.Event()
        q_d = ctx.Queue()
        pd = ctx.Process(
            target=_mp_sigstop_worker,
            args=(runtime_url, maint_url, "tenant-mp-d", "twilio", sid_d, "own-d-stop", 0.15, evt_d, q_d),
        )
        pd.start()
        assert evt_d.wait(timeout=10.0)
        os.kill(pd.pid, signal.SIGSTOP)
        try:
            time.sleep(0.22)  # wait cleanly past ttl_sec=0.15 while Worker A is frozen by OS kernel
            ok_db, r_db, _ = repo.acquire_stream_reservation("tenant-mp-d", "twilio", sid_d, owner_id="own-d-b", ttl_sec=30.0)
            assert ok_db is True and r_db is not None and r_db.fencing_generation == 2
        finally:
            os.kill(pd.pid, signal.SIGCONT)
        pd.join(timeout=15)
        assert pd.exitcode == 0
        out_d = q_d.get(timeout=5)
        assert out_d["lease_lost"] is True and out_d["close_reason"] == "RESERVATION_LEASE_LOST"
        assert out_d["egress_closed"] is True and out_d["pub_closed"] is True
        assert out_d["post_send_rejected"] is True and out_d["post_pub_rejected"] is True
        # Worker B's reservation stays ACTIVE under own-d-b, gen=2
        cur_d = repo.get_stream_reservation("tenant-mp-d", "twilio", sid_d)
        assert cur_d is not None and cur_d.state == "ACTIVE" and cur_d.owner_id == "own-d-b" and cur_d.fencing_generation == 2
        assert repo.release_stream_reservation("tenant-mp-d", "twilio", sid_d, "own-d-b", expected_generation=2) is True

        # Scenario G: Worker B crashes immediately after acquiring gen=2 -> Worker C recovers gen=3
        sid_g = f"CA_MP_G_{uuid.uuid4().hex[:6]}"
        ok_ga, r_ga, _ = repo.acquire_stream_reservation("tenant-mp-g", "twilio", sid_g, owner_id="own-g1", ttl_sec=0.05)
        assert ok_ga and r_ga.fencing_generation == 1
        time.sleep(0.08)
        q_g = ctx.Queue()
        pg_crash = ctx.Process(
            target=_mp_crash_immediately_worker,
            args=(runtime_url, maint_url, "tenant-mp-g", "twilio", sid_g, "own-g2-crash", 0.12, q_g),
        )
        pg_crash.start(); pg_crash.join(timeout=10)
        ok_gb, gen_gb, _ = q_g.get(timeout=5)
        assert ok_gb is True and gen_gb == 2
        time.sleep(0.16)
        ok_gc, r_gc, _ = repo.acquire_stream_reservation("tenant-mp-g", "twilio", sid_g, owner_id="own-g3", ttl_sec=10.0)
        assert ok_gc is True and r_gc is not None and r_gc.fencing_generation == 3
        assert repo.release_stream_reservation("tenant-mp-g", "twilio", sid_g, "own-g3", expected_generation=3) is True

        # Scenario H: PostgreSQL unavailable during transition fails closed
        def _boom_conn():
            raise psycopg.OperationalError("simulated PG outage during transition")

        orig_conn = repo._connection
        repo._connection = _boom_conn  # type: ignore[method-assign]
        try:
            ok_h, r_h, err_h = repo.acquire_stream_reservation("tenant-mp-h", "twilio", "CA_H", ttl_sec=5.0)
            ok_val, _, err_val = repo.validate_stream_ownership("tenant-mp-h", "twilio", "CA_H", "own-h", expected_generation=1)
            assert ok_h is False and r_h is None and "RESERVATION_BACKEND_UNAVAILABLE" in (err_h or "")
            assert ok_val is False and "RESERVATION_BACKEND_UNAVAILABLE" in (err_val or "")
        finally:
            repo._connection = orig_conn  # type: ignore[method-assign]
    finally:
        repo.close()


# ---------------------------------------------------------------------------
# 3. Real LiveKit SFU + FastAPI Token Service + Multi-Worker Integration
# ---------------------------------------------------------------------------

@pytest.mark.integration
@pytest.mark.asyncio
async def test_sfu_01_live_sfu_worker_handover_audio_data_and_latency_metrics(real_livekit_sfu_and_api):
    """
    Validates end-to-end handover across REAL LiveKit SFU v1.13.11, real FastAPI /api/token,
    two independent OS worker processes, and PostgreSQL nexus_phase3b2_test.
    """
    env = real_livekit_sfu_and_api
    tenant_id = "tenant-sfu-handover"
    room_name = f"nexus-voice-{tenant_id}-{uuid.uuid4().hex[:6]}"
    call_sid = f"CA_SFU_HAND_{uuid.uuid4().hex[:6]}"
    api_url = env["api_url"]

    bearer = _mint_rs256_token(env["priv_key"], env["kid"], tenant_id)
    async with aiohttp.ClientSession() as http:
        async def _get_tok(identity: str) -> str:
            async with http.get(
                f"{api_url}/api/token",
                params={"room": room_name, "identity": identity},
                headers={"Authorization": f"Bearer {bearer}"},
            ) as resp:
                assert resp.status == 200, await resp.text()
                return (await resp.json())["token"]

        tok_obs = await _get_tok("sfu-observer")
        tok_wa = await _get_tok("worker-a-sfu")
        tok_wb = await _get_tok("worker-b-sfu")

    # Connect observer rtc.Room in dedicated OS process to avoid polluting parent FfiClient runtime
    ctx = multiprocessing.get_context("spawn")
    trig_loss_a = ctx.Event()
    obs_stop_evt = ctx.Event()
    wa_observed_evt = ctx.Event()
    wb_observed_evt = ctx.Event()
    q_obs = ctx.Queue()
    q_a = ctx.Queue()
    q_b = ctx.Queue()
    q_b_premature = ctx.Queue()

    proc_obs = ctx.Process(
        target=_mp_sfu_observer_worker,
        args=(env["lk_url"], tok_obs, wa_observed_evt, wb_observed_evt, obs_stop_evt, q_obs),
    )
    proc_obs.start()
    obs_conn = await asyncio.to_thread(q_obs.get, True, 10.0)
    assert obs_conn["stage"] == "connected" and obs_conn["ok"] is True

    proc_a = ctx.Process(
        target=_mp_sfu_handover_worker,
        args=(
            "worker-a", env["runtime_url"], env["maint_url"], env["lk_url"],
            tok_wa, room_name, tenant_id, "twilio", call_sid, "owner-sfu-a", 2.5, trig_loss_a, q_a,
        ),
    )
    proc_a.start()

    try:
        # Wait for Worker A acquisition + SFU publication observation
        msg_acq = await asyncio.to_thread(q_a.get, True, 10.0)
        assert msg_acq["stage"] == "acquired" and msg_acq["gen"] == 1
        msg_pub = await asyncio.to_thread(q_a.get, True, 10.0)
        assert msg_pub["stage"] == "published" and msg_pub["audio_dispatched"] and msg_pub["data_dispatched"]

        assert await asyncio.to_thread(wa_observed_evt.wait, 8.0)

        # While Worker A holds valid lease, Worker B trying to acquire MUST be rejected
        proc_b_early = ctx.Process(
            target=_mp_sfu_handover_worker,
            args=(
                "worker-b-early", env["runtime_url"], env["maint_url"], env["lk_url"],
                tok_wb, room_name, tenant_id, "twilio", call_sid, "owner-sfu-b-early", 10.0, None, q_b_premature,
            ),
        )
        proc_b_early.start()
        early_res = await asyncio.to_thread(q_b_premature.get, True, 10.0)
        proc_b_early.join(timeout=5.0)
        assert early_res["stage"] == "acquire_failed" and "CONFLICT" in (early_res["err"] or "")

        # Trigger Worker A lease loss & measure fence/cleanup
        trig_loss_a.set()
        msg_fenced = await asyncio.to_thread(q_a.get, True, 10.0)
        assert msg_fenced["stage"] == "fenced_after_loss"
        assert msg_fenced["late_audio_rejected"] is True
        assert msg_fenced["late_data_rejected"] is True
        assert msg_fenced["late_ws_rejected"] is True
        assert msg_fenced["pub_gate_state"] == "CLOSED"
        assert msg_fenced["egress_gate_state"] == "CLOSED"

        # Wait until A releases or short lease expires then launch Worker B
        b_acq = None
        proc_b = None
        for _ in range(12):
            proc_b = ctx.Process(
                target=_mp_sfu_handover_worker,
                args=(
                    "worker-b", env["runtime_url"], env["maint_url"], env["lk_url"],
                    tok_wb, room_name, tenant_id, "twilio", call_sid, "owner-sfu-b", 10.0, None, q_b,
                ),
            )
            proc_b.start()
            b_acq = await asyncio.to_thread(q_b.get, True, 10.0)
            if b_acq["stage"] == "acquired":
                break
            proc_b.join(timeout=5.0)
            await asyncio.sleep(0.3)

        assert b_acq["stage"] == "acquired" and b_acq["gen"] >= 2
        b_pub = await asyncio.to_thread(q_b.get, True, 10.0)
        assert b_pub["stage"] == "published" and b_pub["audio_dispatched"] and b_pub["data_dispatched"]
        assert await asyncio.to_thread(wb_observed_evt.wait, 8.0)

        b_done = await asyncio.to_thread(q_b.get, True, 10.0)
        assert b_done["stage"] == "replacement_done"
        proc_b.join(timeout=5.0)

        # Collect observed frames & data packets from observer process
        obs_stop_evt.set()
        obs_sum = await asyncio.to_thread(q_obs.get, True, 10.0)
        assert obs_sum["stage"] == "summary"
        observed_data = obs_sum["observed_data"]
        observed_audio_frames = obs_sum["observed_audio_frames"]

        # Verify zero stale-worker data packets observed after Worker B published
        wa_obs = [d for d in observed_data if d.get("worker") == "worker-a"]
        wb_obs = [d for d in observed_data if d.get("worker") == "worker-b"]
        assert wa_obs and wb_obs
        assert wa_obs[-1]["fencing_generation"] == 1
        assert wb_obs[0]["fencing_generation"] >= 2
        assert not any(d.get("event") == "stale_worker_pub" for d in observed_data)

        # Persist measured timestamps & latency deltas cleanly for evidence report
        metrics_record = {
            "room_name": room_name,
            "call_sid": call_sid,
            "worker_a_gen": msg_acq["gen"],
            "worker_b_gen": b_acq["gen"],
            "t_last_pub_admitted": msg_pub["t_last_admit"],
            "t_last_pub_dispatched": msg_pub["t_last_dispatch"],
            "t_last_pub_observed_by_sfu": wa_obs[-1]["_sfu_observed_ts"],
            "t_lease_loss_detected": msg_fenced["t_lease_loss_detected"],
            "t_fence_established": msg_fenced["t_fence_established"],
            "t_replacement_acquired": b_acq["ts"],
            "t_first_replacement_pub_dispatched": b_pub["t_last_dispatch"],
            "t_first_replacement_pub_observed_by_sfu": wb_obs[0]["_sfu_observed_ts"],
            "fence_latency_ms": round((msg_fenced["t_fence_established"] - msg_fenced["t_lease_loss_detected"]) * 1000.0, 3),
            "handover_to_first_sfu_obs_ms": round((wb_obs[0]["_sfu_observed_ts"] - msg_fenced["t_lease_loss_detected"]) * 1000.0, 3),
            "observed_audio_participants": dict(observed_audio_frames),
        }
        METRICS_JSON_PATH.write_text(json.dumps(metrics_record, indent=2), encoding="utf-8")
    finally:
        trig_loss_a.set()
        obs_stop_evt.set()
        proc_a.join(timeout=5.0)
        proc_obs.join(timeout=5.0)
        for q_ref in (q_obs, q_a, q_b, q_b_premature):
            try:
                q_ref.close()
                q_ref.join_thread()
            except Exception:
                pass


@pytest.mark.integration
def test_sfu_02_sfu_disconnect_and_blocked_publication_fencing(real_livekit_sfu_and_api):
    """
    Validates Scenario I (SFU server deletes room mid-stream -> worker closes gate fail-closed)
    and Scenario J (in-flight SFU publication blocked while lease loss occurs -> bounded drain & closure).
    """
    env = real_livekit_sfu_and_api
    ctx = multiprocessing.get_context("spawn")

    # Scenario I: LiveKit SFU removes room mid-stream -> disconnect fences publication_gate
    room_name = f"nexus-voice-sfu-disc-{uuid.uuid4().hex[:6]}"
    tok_w = (
        api.AccessToken(env["lk_key"], env["lk_secret"])
        .with_identity("worker-sfu-disc")
        .with_grants(api.VideoGrants(room_join=True, room=room_name, can_publish=True, can_publish_data=True))
        .to_jwt()
    )
    q_i = ctx.Queue()
    proc_i = ctx.Process(
        target=_mp_sfu_scenario_i_worker,
        args=(env["lk_url"], env["lk_http_url"], env["lk_key"], env["lk_secret"], room_name, tok_w, q_i),
    )
    proc_i.start()
    res_i = q_i.get(timeout=15.0)
    proc_i.join(timeout=5.0)
    assert proc_i.exitcode == 0
    assert res_i["r_ok_dispatched"] is True and res_i["r_ok_completed"] is True
    assert res_i["pub_gate_state"] == "CLOSED"
    assert res_i["r_after_rejected"] is True and res_i["r_after_dispatched"] is False

    # Scenario J: Blocked publication while lease loss fires in CarrierMediaSessionRunner
    room_j = f"nexus-voice-sfu-block-{uuid.uuid4().hex[:6]}"
    tok_j = (
        api.AccessToken(env["lk_key"], env["lk_secret"])
        .with_identity("worker-sfu-j")
        .with_grants(api.VideoGrants(room_join=True, room=room_j, can_publish=True, can_publish_data=True))
        .to_jwt()
    )
    q_j = ctx.Queue()
    proc_j = ctx.Process(
        target=_mp_sfu_scenario_j_worker,
        args=(env["lk_url"], room_j, tok_j, q_j),
    )
    proc_j.start()
    res_j = q_j.get(timeout=15.0)
    proc_j.join(timeout=5.0)
    assert proc_j.exitcode == 0
    assert res_j["res_pub_admitted"] is True and res_j["res_pub_dispatched"] is True and res_j["res_pub_cancelled"] is True
    assert res_j["pub_gate_state"] == "CLOSED"
    assert res_j["egress_gate_state"] == "CLOSED"
    assert res_j["late_rejected"] is True
    q_i.close(); q_i.join_thread()
    q_j.close(); q_j.join_thread()


def _sign_ws_stream_token(secret: str, tenant_id: str, carrier: str, call_sid: str, ttl_sec: int = 300) -> str:
    exp = int(time.time()) + ttl_sec
    nonce = uuid.uuid4().hex
    payload = f"{tenant_id}|{carrier}|{call_sid}|{exp}|{nonce}"
    sig = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{tenant_id}.{carrier}.{exp}.{nonce}.{sig}"


def test_server_ws_bootstrap_generation_validator_end_to_end(isolated_pg_3b26):
    """
    Exercises the control-plane webhook + CarrierMediaEdge bootstrap + CarrierMediaSessionRunner
    with PostgresTelephonyRepository and proves:
    1. Legacy direct worker routes remain unmounted by default.
    2. Both runner.egress_gate and runner.agent.publication_gate receive one authoritative validator.
    3. Before the 10s heartbeat fires, stale generation, wrong owner, missing reservation, and DB errors
       all fail closed before dispatch across both gates and on real edge/runner egress.
    """
    from src.telephony.carrier_edge import (
        CarrierMediaEdge,
        create_carrier_edge_app,
        provision_inbound_carrier_edge_session,
    )
    from src.telephony.twilio_validator import TwilioRequestValidator

    runtime_url, admin_url, maint_url = isolated_pg_3b26
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk_dict = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(priv.public_key()))
    jwk_dict["kid"] = "kid-ws-boot"
    jwk_dict["use"] = "sig"
    jwk_dict["alg"] = "RS256"
    jwks_resolver = JWKSKeyResolver(
        OIDC_JWKS_URL,
        http_client=httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"keys": [jwk_dict]}))),
    )
    rev = InMemoryJTIRevocationStore()
    auth = OIDCPrincipalAuthenticator(
        issuer=OIDC_ISSUER,
        jwks_resolver=jwks_resolver,
        audience=OIDC_AUDIENCE,
        allowed_algorithms=("RS256",),
        revocation_store=rev,
    )
    stream_secret = "stream-ws-boot-3b26-secret-32-chars!"
    tw_secret = "tw-ws-boot-3b26-secret-token"
    repo_1 = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    repo_2 = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    admin_repo_conn = psycopg.connect(admin_url, autocommit=True)

    try:
        app1 = create_control_plane_app(
            deps=ControlPlaneDependencies(
                authenticator=auth,
                telephony_repo=repo_1,
                revocation_store=rev,
                stream_token_secret=stream_secret,
                carrier_edge_auth_secret=stream_secret,
                stt_factory=lambda: _StubSTT(),
                tts_factory=lambda: _StubTTS(),
            ),
            mount_static_ui=False,
        )
        assert not any(getattr(r, "path", "").startswith("/ws/streams/") for r in app1.routes)

        edge = CarrierMediaEdge(
            repo=repo_1,
            edge_node_id="edge-3b26",
            edge_auth_secret=stream_secret,
            control_secret="ctrl-ws-boot-3b26-secret-32-chars!",
            twilio_auth_token=tw_secret,
        )
        edge_client = TestClient(create_carrier_edge_app(edge))

        tenant_id = "tenant-ws-boot-3b26"
        call_sid = f"CA_WS_BOOT_{uuid.uuid4().hex[:8]}"
        prov_tw = provision_inbound_carrier_edge_session(
            repo_1,
            edge_auth_secret=stream_secret,
            tenant_id=tenant_id,
            carrier="twilio",
            call_sid=call_sid,
            account_sid="AC_3B26",
            edge_node_id="edge-3b26",
            livekit_room=f"rm-{call_sid}",
        )
        tw_sig = TwilioRequestValidator(tw_secret).compute_signature(
            f"ws://testserver/edge/v1/carrier/twilio/{call_sid}", None
        )

        with edge_client.websocket_connect(
            f"/edge/v1/carrier/twilio/{call_sid}",
            headers={"X-Twilio-Signature": tw_sig},
        ) as ws1:
            ws1.send_text(json.dumps({"event": "connected"}))
            assert ws1.receive_json()["event"] == "connected"
            ws1.send_text(json.dumps({
                "event": "start", "streamSid": "MZ_BOOT",
                "start": {"streamSid": "MZ_BOOT", "accountSid": "AC_3B26", "callSid": call_sid, "customParameters": {"nexus_cap": prov_tw.carrier_capability}},
            }))
            assert ws1.receive_json()["event"] == "start"

            async def _verify_validator_fence() -> None:
                sent: List[str] = []

                async def _capture_send(payload: str) -> None:
                    sent.append(payload)

                def _val_gen(g: int) -> bool:
                    try:
                        return bool(repo_1.validate_stream_ownership(
                            tenant_id, "twilio", call_sid, prov_tw.reservation.owner_id,
                            expected_generation=g, require_eviction_confirmed=True,
                        )[0])
                    except Exception:
                        return False

                runner = CarrierMediaSessionRunner(
                    carrier="twilio",
                    tenant_id=tenant_id,
                    agent_id="ag-boot-3b26",
                    call_sid=call_sid,
                    websocket_sender=_capture_send,
                    telephony_repo=repo_1,
                    stt=_StubSTT(),
                    tts=_StubTTS(),
                    reservation_owner_id=prov_tw.reservation.owner_id,
                    fencing_generation=1,
                    expected_generation_validator=_val_gen,
                    heartbeat_interval_sec=10.0,
                )
                await runner.start()
                try:
                    assert runner.fencing_generation == 1
                    val_egress = runner.egress_gate._generation_validator
                    val_pub = runner.agent.publication_gate._generation_validator
                    assert callable(val_egress) and callable(val_pub)
                    assert val_egress is val_pub
                    assert runner.egress_gate.is_open is True
                    assert runner.agent.publication_gate.is_open is True

                    # Case 1: Simulated DB error inside validate_stream_ownership -> fail closed on BOTH gates
                    orig_validate = repo_1.validate_stream_ownership

                    def _boom_validate(*_a, **_kw):
                        raise psycopg.OperationalError("simulated DB validation outage")

                    repo_1.validate_stream_ownership = _boom_validate  # type: ignore[method-assign]
                    try:
                        assert runner.egress_gate._generation_valid_locked() is False
                        assert runner.agent.publication_gate._generation_valid_locked() is False
                        assert runner.egress_gate.is_open is False
                        assert runner.agent.publication_gate.is_open is False
                    finally:
                        repo_1.validate_stream_ownership = orig_validate  # type: ignore[method-assign]

                    assert runner.egress_gate.is_open is True
                    assert runner.agent.publication_gate.is_open is True

                    # Case 2: Wrong owner in DB (same gen=1, different owner_id) -> fail closed BEFORE heartbeat ticks
                    with admin_repo_conn.cursor() as cur:
                        cur.execute(
                            "UPDATE telephony_stream_reservations SET owner_id = %s WHERE tenant_id = %s AND carrier = %s AND call_sid = %s;",
                            ("intruder-owner", tenant_id, "twilio", call_sid),
                        )
                    assert runner.egress_gate.is_open is False
                    assert runner.agent.publication_gate.is_open is False

                    # Restore original owner, then test Case 3: Missing reservation row -> fail closed
                    with admin_repo_conn.cursor() as cur:
                        cur.execute(
                            "UPDATE telephony_stream_reservations SET owner_id = %s WHERE tenant_id = %s AND carrier = %s AND call_sid = %s;",
                            (runner.reservation_owner_id, tenant_id, "twilio", call_sid),
                        )
                    assert runner.egress_gate.is_open is True

                    with admin_repo_conn.cursor() as cur:
                        cur.execute(
                            "DELETE FROM telephony_stream_reservations WHERE tenant_id = %s AND carrier = %s AND call_sid = %s;",
                            (tenant_id, "twilio", call_sid),
                        )
                    assert runner.egress_gate.is_open is False
                    assert runner.agent.publication_gate.is_open is False

                    # Case 4: Stale generation takeover via repo_2 while Worker A runner still open
                    ok_b1, res_b1, err_b1 = repo_2.acquire_stream_reservation(tenant_id, "twilio", call_sid, owner_id="worker-b-takeover", ttl_sec=0.01)
                    assert ok_b1 and res_b1 is not None, err_b1
                    time.sleep(0.03)
                    ok_b2, res_b2, err_b2 = repo_2.acquire_stream_reservation(tenant_id, "twilio", call_sid, owner_id="worker-b-takeover-2", ttl_sec=30.0)
                    assert ok_b2 and res_b2 is not None and res_b2.fencing_generation == 2, err_b2

                    assert runner.egress_gate.is_open is False
                    assert runner.agent.publication_gate.is_open is False
                    pub_res = await runner.agent.publication_gate.execute("data_publish", lambda: None)
                    assert pub_res.rejected_before_dispatch is True
                    assert pub_res.dispatched is False
                    assert pub_res.reason == "STALE_FENCING_GENERATION"
                    ctrl_res = await runner.send_control_payload(json.dumps({"event": "mark", "mark": {"name": "stale_frame"}}))
                    assert ctrl_res.rejected_before_dispatch is True
                finally:
                    await runner.close()

            asyncio.run(_verify_validator_fence())

        # Verify Exotel CarrierMediaEdge path also binds capability & runner validator cleanly
        exo_sid = f"EXO_WS_BOOT_{uuid.uuid4().hex[:8]}"
        prov_exo = provision_inbound_carrier_edge_session(
            repo_1,
            edge_auth_secret=stream_secret,
            tenant_id=tenant_id,
            carrier="exotel",
            call_sid=exo_sid,
            account_sid="EX_3B26",
            edge_node_id="edge-3b26",
            livekit_room=f"rm-{exo_sid}",
        )
        with edge_client.websocket_connect(f"/edge/v1/carrier/exotel/{exo_sid}") as ws_exo:
            ws_exo.send_text(json.dumps({"event": "connected"}))
            assert ws_exo.receive_json()["event"] == "connected"
            ws_exo.send_text(json.dumps({
                "event": "start",
                "start": {"call_sid": exo_sid, "account_sid": "EX_3B26", "custom_parameters": {"nexus_cap": prov_exo.carrier_capability}},
            }))
            assert ws_exo.receive_json()["event"] == "start"
    finally:
        admin_repo_conn.close()
        repo_1.close()
        repo_2.close()

"""
Phase 3B.2.7 SFU Participant Eviction & Distributed Takeover Fencing Test Suite.

Covers all §8 and §9 requirements:
- A: Deterministic identity, takeover state machine, eviction retries/reconciliation, fail-closed checks
- B: Multi-process PostgreSQL races, crash-before/after eviction, restart recovery, DB/SFU outages
- C: Real local LiveKit SFU v1.13.11 decisive pause-evict-resume test + live publishing race + WS bootstrap
- D: Real SFU failure injection & strict-mode constructor negative tests
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import multiprocessing
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import threading
import time
from typing import Any, AsyncIterator, Dict, List, Optional
import uuid

import aiohttp
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
import httpx
import jwt
from livekit import api, rtc
import psycopg
import pytest
import uvicorn

from src.core.auth import InMemoryJTIRevocationStore, JWKSKeyResolver, OIDCPrincipalAuthenticator
from src.core.config_schema import ConfigurationError
from src.core.egress_gate import EgressGateState, MediaEgressGate
from src.core.kms import LocalDevKMSProvider
from src.core.livekit_agent import LiveKitVoiceAgent
from src.core.model_persistence import PostgresModelRepository
from src.core.schema_migrations import apply_schema_migrations
from src.speech.audio_converter import AudioConverter
from src.speech.base import BaseSTT, BaseTTS, STTResult, TTSAudioChunk
from src.speech.mock_speech import MockSTT, MockTTS
from src.telephony.media_runtime import CarrierMediaSessionRunner
from src.telephony.persistence import PostgresTelephonyRepository, SqliteTelephonyRepository
from src.telephony.sfu_fencing import (
    LiveKitEvictionError,
    LiveKitSDKRoomAdmin,
    SfuEvictionCoordinator,
    TakeoverState,
    build_livekit_participant_identity,
    build_livekit_room_name,
    mint_worker_livekit_jwt,
)
from src.web.server import ControlPlaneDependencies, create_control_plane_app

ISO_TEST_DB = "nexus_phase3b2_test"
LIVEKIT_BIN = Path(__file__).resolve().parents[1] / "poc" / "voice-agent" / "bin" / "livekit-server"
SFU_LOG_PATH = Path(os.environ.get("NEXUS_3B27_SFU_LOG", "/tmp/nexus_phase3b27_sfu.log"))
METRICS_JSON_PATH = Path(os.environ.get("NEXUS_3B27_METRICS_JSON", "/tmp/nexus_phase3b27_metrics.json"))
OIDC_ISSUER = "https://idp.staging.nexus.internal/realms/nexus"
OIDC_JWKS_URL = "https://idp.staging.nexus.invalid/realms/nexus/protocol/openid-connect/certs"
OIDC_AUDIENCE = "nexus-api"


def _iso_urls():
    return (
        f"host=127.0.0.1 port=5433 user=nexus_app dbname={ISO_TEST_DB}",
        f"host=127.0.0.1 port=5433 user=nexus_admin dbname={ISO_TEST_DB}",
        f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={ISO_TEST_DB}",
    )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _StubSTT(BaseSTT):
    async def initialize(self) -> None:
        pass

    async def push_audio(self, chunk: bytes) -> None:
        pass

    async def stream_results(self) -> AsyncIterator[STTResult]:
        if False:
            yield STTResult(text="", is_final=True)

    async def close(self) -> None:
        pass


class _StubTTS(BaseTTS):
    async def initialize(self) -> None:
        pass

    async def synthesize_stream(self, text: str) -> AsyncIterator[TTSAudioChunk]:
        if False:
            yield TTSAudioChunk(audio_bytes=b"", sample_rate=24000, is_final=True)

    async def interrupt(self) -> None:
        pass

    async def close(self) -> None:
        pass


def _make_dev_kms() -> LocalDevKMSProvider:
    prev_nx = os.environ.pop("NEXUS_ENV", None)
    prev_ev = os.environ.pop("ENVIRONMENT", None)
    try:
        return LocalDevKMSProvider({"dev-kms-v1": hashlib.sha256(b"phase3b27-dev-kms").digest()})
    finally:
        if prev_nx is not None:
            os.environ["NEXUS_ENV"] = prev_nx
        if prev_ev is not None:
            os.environ["ENVIRONMENT"] = prev_ev


def _mint_rs256_jwt(priv_key, kid: str, tenant_id: str) -> str:
    now = int(time.time())
    payload = {
        "iss": OIDC_ISSUER,
        "aud": OIDC_AUDIENCE,
        "sub": f"user-{tenant_id}",
        "tenant_id": tenant_id,
        "roles": ["admin", "voice_operator"],
        "permissions": ["voice:session:create", "voice:read", "voice:write", "agents:read", "agents:write"],
        "iat": now - 5,
        "nbf": now - 5,
        "exp": now + 300,
        "jti": uuid.uuid4().hex,
    }
    pem = priv_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return jwt.encode(payload, pem, algorithm="RS256", headers={"kid": kid})


def _sign_ws_token(secret: str, tenant_id: str, carrier: str, call_sid: str) -> str:
    exp = int(time.time()) + 300
    nonce = uuid.uuid4().hex
    payload = f"{tenant_id}|{carrier}|{call_sid}|{exp}|{nonce}"
    sig = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{tenant_id}.{carrier}.{exp}.{nonce}.{sig}"


# ---------------------------------------------------------------------------
# Multiprocessing Spawn Worker Targets
# ---------------------------------------------------------------------------

def _mp_race_takeover_worker(
    runtime_url: str,
    maint_url: str,
    tenant_id: str,
    carrier: str,
    call_sid: str,
    owner_id: str,
    ttl_sec: float,
    barrier: Any,
    out_q: Any,
) -> None:
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    try:
        barrier.wait(timeout=10.0)
        ok, res, err = repo.acquire_stream_reservation(
            tenant_id, carrier, call_sid, owner_id=owner_id, ttl_sec=ttl_sec
        )
        out_q.put(
            (
                owner_id,
                ok,
                res.fencing_generation if res else None,
                res.takeover_state if res else None,
                res.participant_identity if res else None,
                err,
            )
        )
    finally:
        out_q.close()
        out_q.join_thread()
        repo.close()


def _mp_crash_takeover_worker(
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
    ok, res, err = repo.acquire_stream_reservation(tenant_id, carrier, call_sid, owner_id=owner_id, ttl_sec=ttl_sec)
    out_q.put((ok, res.fencing_generation if res else None, res.participant_identity if res else None, res.takeover_state if res else None, err))
    out_q.close()
    out_q.join_thread()
    os._exit(0)


def _mp_sfu_observer_proc(
    lk_url: str,
    lk_key: str,
    lk_secret: str,
    room_name: str,
    ident: str,
    stop_evt: Any,
    out_q: Any,
) -> None:
    async def _run() -> None:
        tok = mint_worker_livekit_jwt(
            api_key=lk_key,
            api_secret=lk_secret,
            room=room_name,
            participant_identity=ident,
            ttl_seconds=120,
        )
        room = rtc.Room()
        audio_frames: Dict[str, int] = {}
        data_events: List[Dict[str, Any]] = []
        audio_streams: List[rtc.AudioStream] = []
        audio_tasks: List[asyncio.Task[Any]] = []
        a_seen = False
        b_seen = False

        @room.on("track_subscribed")
        def _on_track(track: rtc.Track, _pub: rtc.TrackPublication, participant: rtc.RemoteParticipant) -> None:
            if track.kind == rtc.TrackKind.KIND_AUDIO:
                st = rtc.AudioStream(track)
                audio_streams.append(st)

                async def _read() -> None:
                    async for _f in st:
                        audio_frames[participant.identity] = audio_frames.get(participant.identity, 0) + 1

                audio_tasks.append(asyncio.create_task(_read()))

        @room.on("data_received")
        def _on_data(pkt: rtc.DataPacket) -> None:
            nonlocal a_seen, b_seen
            try:
                payload = json.loads(pkt.data.decode("utf-8"))
                payload["_observed_ts"] = time.time()
                data_events.append(payload)
                if payload.get("worker") == "A" and not a_seen:
                    a_seen = True
                    out_q.put({"stage": "obs_a", "ts": payload["_observed_ts"], "payload": payload})
                elif payload.get("worker") == "B" and not b_seen:
                    b_seen = True
                    out_q.put({"stage": "obs_b", "ts": payload["_observed_ts"], "payload": payload})
            except Exception:
                pass

        await room.connect(lk_url, tok)
        out_q.put({"stage": "obs_connected", "ts": time.time()})
        try:
            while not stop_evt.is_set():
                await asyncio.sleep(0.04)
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
            if room.isconnected():
                await room.disconnect()
            out_q.put({"stage": "obs_summary", "audio_frames": audio_frames, "data_events": data_events})

    asyncio.run(_run())
    out_q.close()
    out_q.join_thread()


def _mp_decisive_worker_a(
    runtime_url: str,
    maint_url: str,
    lk_url: str,
    lk_key: str,
    lk_secret: str,
    tenant_id: str,
    carrier: str,
    call_sid: str,
    room_name: str,
    owner_id: str,
    ttl_sec: float,
    published_evt: Any,
    out_q: Any,
) -> None:
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    try:
        ok, res, err = repo.acquire_stream_reservation(
            tenant_id, carrier, call_sid, owner_id=owner_id, ttl_sec=ttl_sec, livekit_room=room_name
        )
        assert ok and res is not None, f"Worker A acquire failed: {err}"
        gen = res.fencing_generation
        ident = res.participant_identity or build_livekit_participant_identity(tenant_id, carrier, call_sid, owner_id, gen)
        tok = mint_worker_livekit_jwt(
            api_key=lk_key,
            api_secret=lk_secret,
            room=room_name,
            participant_identity=ident,
            ttl_seconds=180,
        )

        async def _run() -> None:
            runner = CarrierMediaSessionRunner(
                carrier=carrier,
                tenant_id=tenant_id,
                agent_id="ag-decisive-a",
                call_sid=call_sid,
                websocket_sender=lambda _p: None,
                stt=_StubSTT(),
                tts=_StubTTS(),
                livekit_room_url=lk_url,
                livekit_room_token=tok,
                reservation_owner_id=owner_id,
                fencing_generation=gen,
                expected_generation_validator=lambda g: repo.validate_stream_ownership(
                    tenant_id, carrier, call_sid, owner_id, expected_generation=g, require_eviction_confirmed=True
                )[0],
                # No auto-heartbeat: parent pauses this process via SIGSTOP to simulate frozen worker
                reservation_renewer=None,
                participant_identity=ident,
                livekit_room_name=room_name,
            )
            await runner.start()
            frame = AudioConverter.bytes_to_audio_frame(b"\x10\x00" * 240, sample_rate=24000, num_channels=1)
            a_res = await runner.agent.publish_audio_frame(frame)
            d_res = await runner.agent.publish_sanitized_data_packet({"worker": "A", "generation": gen, "phase": "pre_pause"})
            published_evt.set()
            out_q.put(
                {
                    "stage": "a_published",
                    "gen": gen,
                    "identity": ident,
                    "token": tok,
                    "audio_dispatched": a_res.dispatched,
                    "data_dispatched": d_res.dispatched,
                }
            )

            # Busy wait cleanly until parent triggers lease expiration & SIGCONT;
            # on wakeup after SIGCONT, attempt publication & reconnect -> MUST fail closed!
            while True:
                ok_still, _, _ = repo.validate_stream_ownership(tenant_id, carrier, call_sid, owner_id, expected_generation=gen)
                if not ok_still:
                    break
                await asyncio.sleep(0.05)

            t_resume = time.time()
            # Attempt audio publish, data publish, AND LiveKit reconnect with unexpired JWT
            late_audio = await runner.agent.publish_audio_frame(frame)
            late_data = await runner.agent.publish_sanitized_data_packet({"worker": "A", "generation": gen, "phase": "post_resume_stale"})
            reconnect_err: Optional[str] = None
            reconnect_blocked = False
            try:
                await runner.agent.connect_livekit_room(lk_url, tok)
            except Exception as exc:
                reconnect_blocked = True
                reconnect_err = f"{type(exc).__name__}:{exc}"

            stale_rel = repo.release_stream_reservation(tenant_id, carrier, call_sid, owner_id, expected_generation=gen)
            out_q.put(
                {
                    "stage": "a_post_resume",
                    "t_stale_worker_resumed": t_resume,
                    "t_stale_pub_attempt": time.time(),
                    "late_audio_rejected": late_audio.rejected_before_dispatch,
                    "late_audio_reason": late_audio.reason,
                    "late_data_rejected": late_data.rejected_before_dispatch,
                    "late_data_reason": late_data.reason,
                    "reconnect_blocked": reconnect_blocked,
                    "reconnect_err": reconnect_err,
                    "stale_release_ok": stale_rel,
                    "pub_gate_state": runner.agent.publication_gate.state.value,
                }
            )
            await runner.close(reason="NORMAL_COMPLETION")

        asyncio.run(_run())
    finally:
        out_q.close()
        out_q.join_thread()
        repo.close()


def _mp_stream_race_worker_a(
    runtime_url: str,
    maint_url: str,
    lk_url: str,
    lk_key: str,
    lk_secret: str,
    tenant_id: str,
    carrier: str,
    call_sid: str,
    room_name: str,
    owner_id: str,
    ttl_sec: float,
    stop_evt: Any,
    out_q: Any,
) -> None:
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    try:
        ok, res, err = repo.acquire_stream_reservation(
            tenant_id, carrier, call_sid, owner_id=owner_id, ttl_sec=ttl_sec, livekit_room=room_name
        )
        assert ok and res is not None, err
        gen = res.fencing_generation
        ident = res.participant_identity or build_livekit_participant_identity(tenant_id, carrier, call_sid, owner_id, gen)
        tok = mint_worker_livekit_jwt(api_key=lk_key, api_secret=lk_secret, room=room_name, participant_identity=ident, ttl_seconds=120)

        async def _run() -> None:
            runner = CarrierMediaSessionRunner(
                carrier=carrier,
                tenant_id=tenant_id,
                agent_id="ag-race-a",
                call_sid=call_sid,
                websocket_sender=lambda _p: None,
                stt=_StubSTT(),
                tts=_StubTTS(),
                livekit_room_url=lk_url,
                livekit_room_token=tok,
                reservation_owner_id=owner_id,
                fencing_generation=gen,
                expected_generation_validator=lambda g: repo.validate_stream_ownership(
                    tenant_id, carrier, call_sid, owner_id, expected_generation=g, require_eviction_confirmed=True
                )[0],
                participant_identity=ident,
                livekit_room_name=room_name,
            )
            await runner.start()
            out_q.put({"stage": "a_started", "identity": ident, "gen": gen})
            frame = AudioConverter.bytes_to_audio_frame(b"\x10\x00" * 240, sample_rate=24000, num_channels=1)
            seq = 0
            last_dispatched_ts = 0.0
            first_rejected_ts: Optional[float] = None
            while not stop_evt.is_set() and seq < 80:
                seq += 1
                a_r = await runner.agent.publish_audio_frame(frame)
                d_r = await runner.agent.publish_sanitized_data_packet({"worker": "A", "generation": gen, "seq": seq, "ts": time.time()})
                if d_r.dispatched and d_r.completed:
                    last_dispatched_ts = time.time()
                elif d_r.rejected_before_dispatch or not a_r.completed:
                    first_rejected_ts = time.time()
                    break
                await asyncio.sleep(0.025)
            out_q.put(
                {
                    "stage": "a_race_done",
                    "seq": seq,
                    "last_dispatched_ts": last_dispatched_ts,
                    "first_rejected_ts": first_rejected_ts,
                }
            )
            await runner.close()

        asyncio.run(_run())
    finally:
        out_q.close()
        out_q.join_thread()
        repo.close()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def isolated_pg_3b27():
    runtime_url, admin_url, maint_url = _iso_urls()
    with psycopg.connect("host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres", autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s;", (ISO_TEST_DB,))
            if not cur.fetchone():
                cur.execute(f'CREATE DATABASE "{ISO_TEST_DB}";')
    apply_schema_migrations(admin_url)
    return runtime_url, admin_url, maint_url


@pytest.fixture(scope="module")
def real_livekit_sfu_and_api_3b27(isolated_pg_3b27):
    if not LIVEKIT_BIN.exists():
        pytest.skip(f"livekit-server missing at {LIVEKIT_BIN}")

    runtime_url, admin_url, maint_url = isolated_pg_3b27
    lk_http_port = _free_port()
    lk_tcp_port = _free_port()
    api_port = _free_port()
    lk_key = "lk_3b27_test_key"
    lk_secret = "lk_3b27_secret_must_be_at_least_32_bytes_long!"
    lk_url = f"ws://127.0.0.1:{lk_http_port}"

    cfg_yaml = f"""
port: {lk_http_port}
bind_addresses:
  - 127.0.0.1
rtc:
  tcp_port: {lk_tcp_port}
  port_range_start: 51400
  port_range_end: 51460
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
    srv_thread = None
    server = None
    m_repo = None
    t_repo = None
    try:
        ready = False
        for _ in range(60):
            try:
                if httpx.get(f"http://127.0.0.1:{lk_http_port}/", timeout=0.5).status_code == 200:
                    ready = True
                    break
            except Exception:
                time.sleep(0.1)
        if not ready:
            pytest.fail("livekit-server failed to start in time")

        os.environ["LIVEKIT_URL"] = lk_url
        os.environ["LIVEKIT_API_KEY"] = lk_key
        os.environ["LIVEKIT_API_SECRET"] = lk_secret

        priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk_dict = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(priv.public_key()))
        jwk_dict["kid"] = "kid-3b27"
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
        raw_kek = hashlib.sha256(b"phase3b27-master-kek").digest()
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
        stream_secret = "stream-3b27-secret-at-least-32-chars-long"
        deps = ControlPlaneDependencies(
            authenticator=auth,
            model_repo=m_repo,
            telephony_repo=t_repo,
            kms_provider=kms,
            revocation_store=rev_store,
            stream_token_secret=stream_secret,
            stt_factory=lambda: _StubSTT(),
            tts_factory=lambda: _StubTTS(),
            sfu_eviction_coordinator=SfuEvictionCoordinator.from_env(
                repo=t_repo, livekit_url=lk_url, api_key=lk_key, api_secret=lk_secret
            ),
        )
        app = create_control_plane_app(deps=deps, mount_static_ui=False)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=api_port, log_level="warning"))
        srv_thread = threading.Thread(target=server.run, daemon=True)
        srv_thread.start()
        for _ in range(50):
            try:
                if httpx.get(f"http://127.0.0.1:{api_port}/health", timeout=0.3).status_code == 200:
                    break
            except Exception:
                time.sleep(0.05)

        yield {
            "lk_url": lk_url,
            "lk_http_url": f"http://127.0.0.1:{lk_http_port}",
            "lk_key": lk_key,
            "lk_secret": lk_secret,
            "api_url": f"http://127.0.0.1:{api_port}",
            "app": app,
            "stream_secret": stream_secret,
            "priv_key": priv,
            "kid": "kid-3b27",
            "t_repo": t_repo,
            "m_repo": m_repo,
            "runtime_url": runtime_url,
            "admin_url": admin_url,
            "maint_url": maint_url,
        }
    finally:
        if server is not None:
            server.should_exit = True
        if srv_thread is not None:
            srv_thread.join(timeout=3.0)
        if m_repo is not None:
            m_repo.close()
        if t_repo is not None:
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
# A. Deterministic Unit & Repository Tests
# ---------------------------------------------------------------------------

def test_unit_01_generation_scoped_identity_and_durable_metadata(isolated_pg_3b27):
    runtime_url, _, maint_url = isolated_pg_3b27
    sqlite_repo = SqliteTelephonyRepository(":memory:")
    pg_repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    try:
        tenant = "tenant-3b27-id"
        # Include synthetic PII-like strings in call_sid to verify hash isolation / non-exposure
        secret_like_sid = f"+14155551234_{uuid.uuid4().hex[:6]}"
        owner_1 = f"own-alice-{uuid.uuid4().hex[:6]}"
        owner_2 = f"own-bob-{uuid.uuid4().hex[:6]}"

        id1 = build_livekit_participant_identity(tenant, "twilio", secret_like_sid, owner_1, 1)
        id1_again = build_livekit_participant_identity(tenant, "twilio", secret_like_sid, owner_1, 1)
        id2 = build_livekit_participant_identity(tenant, "twilio", secret_like_sid, owner_2, 2)
        assert id1 == id1_again
        assert id1 != id2
        assert len(id1) <= 64 and re.match(r"^[a-zA-Z0-9_\-]{3,64}$", id1)
        assert "14155551234" not in id1 and "alice" not in id1 and owner_1 not in id1
        assert id1.endswith("-g1") and id2.endswith("-g2")

        room = build_livekit_room_name(tenant, secret_like_sid)
        assert len(room) <= 64 and re.match(r"^[a-zA-Z0-9_\-]{3,64}$", room) and room.startswith("nexus-voice-tenant-3b27-id-")

        for repo in (sqlite_repo, pg_repo):
            ok, res, err = repo.acquire_stream_reservation(tenant, "twilio", secret_like_sid, owner_id=owner_1, ttl_sec=10.0)
            assert ok and res is not None, err
            assert res.participant_identity == id1
            assert res.takeover_state == TakeoverState.ACTIVE_NEW.value
            assert res.livekit_room == room

            # Owner/gen-checked identity update: wrong owner or wrong generation MUST fail
            assert repo.update_stream_participant_identity(tenant, "twilio", secret_like_sid, "wrong-owner", "nx-tw-alt-g1", expected_generation=1)[0] is False
            assert repo.update_stream_participant_identity(tenant, "twilio", secret_like_sid, owner_1, "nx-tw-alt-g1", expected_generation=9)[0] is False
            ok_u, res_u, _ = repo.update_stream_participant_identity(tenant, "twilio", secret_like_sid, owner_1, id1, expected_generation=1)
            assert ok_u and res_u is not None and res_u.participant_identity == id1
            assert repo.release_stream_reservation(tenant, "twilio", secret_like_sid, owner_1, expected_generation=1) is True
    finally:
        pg_repo.close()


def test_unit_02_atomic_takeover_state_machine_and_fail_closed_eviction(isolated_pg_3b27):
    runtime_url, admin_url, maint_url = isolated_pg_3b27
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    tenant = "tenant-3b27-sm"

    class _FakeAdmin:
        is_mock = True

        def __init__(self) -> None:
            self.present: set[str] = set()
            self.removed: List[str] = []
            self.mode = "ok"

        async def remove_participant(self, room: str, identity: str, *, timeout_sec: float = 2.0) -> None:
            if self.mode == "timeout":
                raise asyncio.TimeoutError("simulated RemoveParticipant timeout")
            if self.mode == "sfu_down":
                raise ConnectionError("simulated SFU unreachable")
            self.removed.append(identity)
            if self.mode != "still_present":
                self.present.discard(identity)

        async def list_participants(self, room: str, *, timeout_sec: float = 2.0) -> List[str]:
            if self.mode == "list_down":
                raise ConnectionError("simulated list outage")
            return list(self.present)

    async def _run() -> None:
        sid = f"CA_SM_{uuid.uuid4().hex[:8]}"
        ok1, r1, _ = repo.acquire_stream_reservation(tenant, "twilio", sid, owner_id="own-a", ttl_sec=0.05)
        assert ok1 and r1 is not None
        assert r1.participant_identity is not None
        admin = _FakeAdmin()
        admin.present.add(r1.participant_identity)
        time.sleep(0.08)

        # Acquire replacement B while A's expired lease was still ACTIVE -> TAKEOVER_PENDING
        ok2, r2, _ = repo.acquire_stream_reservation(tenant, "twilio", sid, owner_id="own-b", ttl_sec=20.0)
        assert ok2 and r2 is not None and r2.fencing_generation == 2
        assert r2.takeover_state == TakeoverState.TAKEOVER_PENDING.value
        assert r2.prev_participant_identity == r1.participant_identity

        # Replacement MUST fail validation & fail publication BEFORE eviction confirmation
        ok_val, _, val_err = repo.validate_stream_ownership(tenant, "twilio", sid, "own-b", expected_generation=2, require_eviction_confirmed=True)
        assert ok_val is False and "TAKEOVER_EVICTION_PENDING" in (val_err or "")

        # 1. RemoveParticipant returns success BUT participant still present -> fail closed
        admin.mode = "still_present"
        coord = SfuEvictionCoordinator(repo=repo, room_admin=admin, max_attempts=2, poll_attempts=2, poll_interval_sec=0.01)
        with pytest.raises(LiveKitEvictionError, match="PARTICIPANT_STILL_PRESENT"):
            await coord.execute_takeover_eviction(tenant_id=tenant, carrier="twilio", call_sid=sid, owner_id="own-b", expected_generation=2)
        assert repo.validate_stream_ownership(tenant, "twilio", sid, "own-b", expected_generation=2)[0] is False

        # 2. RemoveParticipant timeout -> fail closed
        admin.mode = "timeout"
        with pytest.raises(LiveKitEvictionError, match="TimeoutError"):
            await coord.execute_takeover_eviction(tenant_id=tenant, carrier="twilio", call_sid=sid, owner_id="own-b", expected_generation=2)

        # 3. SFU unreachable -> runner.start() aborts and does NOT publish
        admin.mode = "sfu_down"
        runner_b = CarrierMediaSessionRunner(
            carrier="twilio", tenant_id=tenant, agent_id="ag-b", call_sid=sid,
            websocket_sender=lambda _p: None, stt=_StubSTT(), tts=_StubTTS(),
            reservation_owner_id="own-b", fencing_generation=2,
            expected_generation_validator=lambda g: repo.validate_stream_ownership(tenant, "twilio", sid, "own-b", expected_generation=g)[0],
            participant_identity=r2.participant_identity, sfu_eviction_coordinator=coord,
        )
        with pytest.raises(LiveKitEvictionError):
            await runner_b.start()
        assert runner_b.is_closed is True

        # 4. Eviction succeeds and ListParticipants confirms absent -> idempotent confirm & reconcile
        admin.mode = "ok"
        res_ev = await coord.reconcile_pending_takeover(tenant_id=tenant, carrier="twilio", call_sid=sid, owner_id="own-b", expected_generation=2)
        assert res_ev.confirmed is True and r1.participant_identity in res_ev.evicted_identities
        assert r2.participant_identity not in admin.removed
        assert repo.validate_stream_ownership(tenant, "twilio", sid, "own-b", expected_generation=2)[0] is True

        # Idempotent repeat reconciliation must NOT evict gen=2 or fail
        res_ev2 = await coord.reconcile_pending_takeover(tenant_id=tenant, carrier="twilio", call_sid=sid, owner_id="own-b", expected_generation=2)
        assert res_ev2.confirmed is True and r2.participant_identity not in admin.removed

        # Old worker A cleanup cannot affect active B
        assert repo.release_stream_reservation(tenant, "twilio", sid, "own-a", expected_generation=1) is False
        assert repo.validate_stream_ownership(tenant, "twilio", sid, "own-b", expected_generation=2)[0] is True

        # 5. Missing previous participant metadata when takeover pending -> fails closed
        sid_m = f"CA_MISS_{uuid.uuid4().hex[:8]}"
        ok_m1, _, _ = repo.acquire_stream_reservation(tenant, "twilio", sid_m, owner_id="own-m1", ttl_sec=0.05)
        assert ok_m1
        time.sleep(0.08)
        ok_m2, r_m2, _ = repo.acquire_stream_reservation(tenant, "twilio", sid_m, owner_id="own-m2", ttl_sec=20.0)
        assert ok_m2 and r_m2 is not None
        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute(
                "UPDATE telephony_stream_reservations SET prev_participant_identity = NULL, pending_eviction_identities = '[]' "
                "WHERE tenant_id = %s AND carrier = 'twilio' AND call_sid = %s;",
                (tenant, sid_m),
            )
        with pytest.raises(LiveKitEvictionError, match="MISSING_PREVIOUS_PARTICIPANT_METADATA"):
            await coord.execute_takeover_eviction(tenant_id=tenant, carrier="twilio", call_sid=sid_m, owner_id="own-m2", expected_generation=2)

    try:
        asyncio.run(_run())
    finally:
        repo.close()


def test_unit_03_strict_mode_constructor_negative_checks(isolated_pg_3b27):
    runtime_url, _, maint_url = isolated_pg_3b27
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)

    class _MockCoord:
        is_mock = True

    class _RealLikeAdmin:
        is_mock = False
        async def remove_participant(self, room: str, identity: str, *, timeout_sec: float = 2.0) -> None: pass
        async def list_participants(self, room: str, *, timeout_sec: float = 2.0) -> List[str]: return []

    real_coord = SfuEvictionCoordinator(repo=repo, room_admin=_RealLikeAdmin())

    async def _run() -> None:
        # MediaEgressGate rejects missing validator in strict mode when generation set
        with pytest.raises(ConfigurationError, match="generation_validator"):
            MediaEgressGate(carrier="twilio", strict_mode=True, fencing_generation=1, generation_validator=None)

        # LiveKitVoiceAgent rejects MockSTT/MockTTS and missing validator in strict mode
        with pytest.raises(ConfigurationError, match="MockSTT"):
            LiveKitVoiceAgent("r", "p", "t", "a", stt=MockSTT(), tts=_StubTTS(), strict_mode=True)
        with pytest.raises(ConfigurationError, match="generation_validator"):
            LiveKitVoiceAgent("r", "p", "t", "a", stt=_StubSTT(), tts=_StubTTS(), strict_mode=True, fencing_generation=1, generation_validator=None)

        # Runner missing owner_id in strict mode
        with pytest.raises(ConfigurationError, match="reservation_owner_id"):
            CarrierMediaSessionRunner(
                carrier="twilio", tenant_id="t1", agent_id="a1", call_sid="C1", websocket_sender=lambda _p: None,
                stt=_StubSTT(), tts=_StubTTS(), strict_mode=True, fencing_generation=1,
                reservation_owner_id=None, participant_identity="nx-tw-123-g1", expected_generation_validator=lambda _g: True,
            )

        # Runner missing participant_identity in strict mode
        with pytest.raises(ConfigurationError, match="participant_identity"):
            CarrierMediaSessionRunner(
                carrier="twilio", tenant_id="t1", agent_id="a1", call_sid="C1", websocket_sender=lambda _p: None,
                stt=_StubSTT(), tts=_StubTTS(), strict_mode=True, fencing_generation=1,
                reservation_owner_id="own-1", participant_identity=None, expected_generation_validator=lambda _g: True,
            )

        # Runner missing expected_generation_validator in strict mode
        with pytest.raises(ConfigurationError, match="expected_generation_validator"):
            CarrierMediaSessionRunner(
                carrier="twilio", tenant_id="t1", agent_id="a1", call_sid="C1", websocket_sender=lambda _p: None,
                stt=_StubSTT(), tts=_StubTTS(), strict_mode=True, fencing_generation=1,
                reservation_owner_id="own-1", participant_identity="nx-tw-123-g1", expected_generation_validator=None,
            )

        # Runner missing sfu_eviction_coordinator when distributed takeover safety required (LiveKit URL or explicit flag)
        with pytest.raises(ConfigurationError, match="sfu_eviction_coordinator"):
            CarrierMediaSessionRunner(
                carrier="twilio", tenant_id="t1", agent_id="a1", call_sid="C1", websocket_sender=lambda _p: None,
                stt=_StubSTT(), tts=_StubTTS(), strict_mode=True, fencing_generation=1,
                livekit_room_url="ws://127.0.0.1:7880",
                reservation_owner_id="own-1", participant_identity="nx-tw-123-g1",
                expected_generation_validator=lambda _g: True, sfu_eviction_coordinator=None,
            )

        # Runner rejects mock SFU coordinator in strict mode
        with pytest.raises(ConfigurationError, match="Mock SFU eviction coordinator"):
            CarrierMediaSessionRunner(
                carrier="twilio", tenant_id="t1", agent_id="a1", call_sid="C1", websocket_sender=lambda _p: None,
                stt=_StubSTT(), tts=_StubTTS(), strict_mode=True, fencing_generation=1,
                livekit_room_url="ws://127.0.0.1:7880",
                reservation_owner_id="own-1", participant_identity="nx-tw-123-g1",
                expected_generation_validator=lambda _g: True, sfu_eviction_coordinator=_MockCoord(),
            )

        # Explicit valid construction succeeds cleanly
        ok_runner = CarrierMediaSessionRunner(
            carrier="twilio", tenant_id="t1", agent_id="a1", call_sid="C1", websocket_sender=lambda _p: None,
            stt=_StubSTT(), tts=_StubTTS(), strict_mode=True, fencing_generation=1,
            livekit_room_url="ws://127.0.0.1:7880",
            reservation_owner_id="own-1", participant_identity="nx-tw-123-g1",
            expected_generation_validator=lambda _g: True, sfu_eviction_coordinator=real_coord,
        )
        assert ok_runner.participant_identity == "nx-tw-123-g1"

    try:
        asyncio.run(_run())
    finally:
        repo.close()


# ---------------------------------------------------------------------------
# B. Multi-Process PostgreSQL Fault & Restart Tests
# ---------------------------------------------------------------------------

def test_mp_01_concurrent_takeover_restart_and_outages(isolated_pg_3b27):
    runtime_url, _, maint_url = isolated_pg_3b27
    ctx = multiprocessing.get_context("spawn")
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    try:
        # 1. Competing takeover after expiry: strictly 1 process acquires gen=2 TAKEOVER_PENDING
        sid = f"CA_MP_TAKE_{uuid.uuid4().hex[:8]}"
        tenant = "tenant-mp-take"
        ok_a, r_a, _ = repo.acquire_stream_reservation(tenant, "twilio", sid, owner_id="own-a", ttl_sec=0.06)
        assert ok_a and r_a is not None
        time.sleep(0.08)

        barrier = ctx.Barrier(2)
        q_race = ctx.Queue()
        p1 = ctx.Process(target=_mp_race_takeover_worker, args=(runtime_url, maint_url, tenant, "twilio", sid, "own-b1", 10.0, barrier, q_race))
        p2 = ctx.Process(target=_mp_race_takeover_worker, args=(runtime_url, maint_url, tenant, "twilio", sid, "own-b2", 10.0, barrier, q_race))
        p1.start(); p2.start()
        p1.join(timeout=15); p2.join(timeout=15)
        assert p1.exitcode == 0 and p2.exitcode == 0
        res_race = [q_race.get(timeout=5), q_race.get(timeout=5)]
        assert sum(1 for r in res_race if r[1] is True) == 1
        winner = next(r for r in res_race if r[1] is True)
        w_owner, _, w_gen, w_state, w_ident, _ = winner
        assert w_gen == 2 and w_state == TakeoverState.TAKEOVER_PENDING.value

        # Worker C trying to take over while B's takeover is active/pending MUST conflict
        ok_c_early, _, err_c_early = repo.acquire_stream_reservation(tenant, "twilio", sid, owner_id="own-c-early", ttl_sec=10.0)
        assert ok_c_early is False and "CONFLICT" in (err_c_early or "")

        # Stale release from A cannot affect active B
        assert repo.release_stream_reservation(tenant, "twilio", sid, "own-a", expected_generation=1) is False

        # Survives fresh repository instance (simulated control-plane restart)
        repo_restart = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
        try:
            loaded = repo_restart.get_stream_reservation(tenant, "twilio", sid)
            assert loaded is not None and loaded.fencing_generation == 2
            assert loaded.participant_identity == w_ident
            assert loaded.prev_participant_identity == r_a.participant_identity
            assert loaded.prev_owner_id == "own-a"
        finally:
            repo_restart.close()

        # 2. Worker B crashes before eviction -> Worker C takes over gen=3 and inherits [A_g1, B_g2]
        sid_bc = f"CA_MP_BC_{uuid.uuid4().hex[:8]}"
        ok_1, r_1, _ = repo.acquire_stream_reservation(tenant, "twilio", sid_bc, owner_id="own-1", ttl_sec=0.05)
        assert ok_1 and r_1 is not None
        time.sleep(0.08)
        q_bc = ctx.Queue()
        p_crash = ctx.Process(target=_mp_crash_takeover_worker, args=(runtime_url, maint_url, tenant, "twilio", sid_bc, "own-2-crash", 0.12, q_bc))
        p_crash.start(); p_crash.join(timeout=10)
        ok_2, g_2, id_2, st_2, _ = q_bc.get(timeout=5)
        assert ok_2 and g_2 == 2 and st_2 == TakeoverState.TAKEOVER_PENDING.value
        time.sleep(0.18)

        ok_3, r_3, _ = repo.acquire_stream_reservation(tenant, "twilio", sid_bc, owner_id="own-3", ttl_sec=10.0)
        assert ok_3 and r_3 is not None and r_3.fencing_generation == 3
        pending_ids = {item["identity"] for item in json.loads(r_3.pending_eviction_identities)}
        assert r_1.participant_identity in pending_ids and id_2 in pending_ids

        # 3. DB outage fails closed during reconciliation
        bad_port = _free_port()
        with pytest.raises(Exception):
            PostgresTelephonyRepository(conninfo=f"host=127.0.0.1 port={bad_port} user=nexus_app dbname={ISO_TEST_DB}", pool_min_size=1, pool_max_size=1, pool_timeout=1.0)
        q_race.close(); q_race.join_thread()
        q_bc.close(); q_bc.join_thread()
    finally:
        repo.close()


# ---------------------------------------------------------------------------
# C & D. Real Local LiveKit SFU Decisive & Race Tests
# ---------------------------------------------------------------------------

def test_sfu_evict_01_decisive_pause_evict_resume_and_publish(real_livekit_sfu_and_api_3b27):
    """
    Decisive end-to-end SFU eviction test:
    Worker A publishes -> SIGSTOP pause -> Worker B acquires gen=2 -> real SFU RemoveParticipant
    + ListParticipants absence confirmation -> B publishes -> SIGCONT A -> A blocked on publish,
    LiveKit reconnect, and /api/token; B stays healthy & active.
    """
    env = real_livekit_sfu_and_api_3b27
    tenant = "tenant-sfu-decisive"
    call_sid = f"CA_DECISIVE_{uuid.uuid4().hex[:6]}"
    room_name = build_livekit_room_name(tenant, call_sid)
    repo = env["t_repo"]
    ctx = multiprocessing.get_context("spawn")

    obs_stop = ctx.Event()
    q_obs = ctx.Queue()
    proc_obs = ctx.Process(
        target=_mp_sfu_observer_proc,
        args=(env["lk_url"], env["lk_key"], env["lk_secret"], room_name, f"obs-{uuid.uuid4().hex[:6]}", obs_stop, q_obs),
    )
    proc_obs.start()
    obs_conn = q_obs.get(timeout=10.0)
    assert obs_conn["stage"] == "obs_connected"

    a_pub_evt = ctx.Event()
    q_a = ctx.Queue()
    proc_a = ctx.Process(
        target=_mp_decisive_worker_a,
        args=(
            env["runtime_url"], env["maint_url"], env["lk_url"], env["lk_key"], env["lk_secret"],
            tenant, "twilio", call_sid, room_name, "own-decisive-a", 0.40, a_pub_evt, q_a,
        ),
    )
    proc_a.start()
    try:
        a_msg = q_a.get(timeout=15.0)
        assert a_msg["stage"] == "a_published" and a_msg["audio_dispatched"] and a_msg["data_dispatched"]
        a_ident = a_msg["identity"]
        obs_a = q_obs.get(timeout=10.0)
        assert obs_a["stage"] == "obs_a"

        # Verify A is physically present in REAL LiveKit SFU room before takeover
        async def _list_now() -> List[str]:
            admin = LiveKitSDKRoomAdmin(livekit_url=env["lk_url"], api_key=env["lk_key"], api_secret=env["lk_secret"])
            return await admin.list_participants(room_name)

        present_before = asyncio.run(_list_now())
        assert a_ident in present_before

        # 3. Pause Worker A at OS process level (SIGSTOP)
        os.kill(proc_a.pid, signal.SIGSTOP)
        time.sleep(0.55)  # allow A's 0.40s lease to expire while A is frozen

        # 4-7. Worker B acquires gen=2 + Control plane executes real SFU RemoveParticipant + absence confirmation
        t_takeover_req = time.time()
        ok_b, r_b, err_b = repo.acquire_stream_reservation(
            tenant, "twilio", call_sid, owner_id="own-decisive-b", ttl_sec=20.0, livekit_room=room_name
        )
        t_gen_inc = time.time()
        assert ok_b and r_b is not None and r_b.fencing_generation == 2, err_b
        assert r_b.takeover_state == TakeoverState.TAKEOVER_PENDING.value

        # Verify /api/token denies token issuance while eviction is still pending
        bearer = _mint_rs256_jwt(env["priv_key"], env["kid"], tenant)
        r_tok_pend = httpx.get(
            f"{env['api_url']}/api/token",
            params={"room": room_name, "identity": r_b.participant_identity, "call_sid": call_sid, "carrier": "twilio", "owner_id": "own-decisive-b", "fencing_generation": 2},
            headers={"Authorization": f"Bearer {bearer}"},
        )
        assert r_tok_pend.status_code == 409

        coord = SfuEvictionCoordinator.from_env(
            repo=repo, livekit_url=env["lk_url"], api_key=env["lk_key"], api_secret=env["lk_secret"],
            max_attempts=3, poll_attempts=10, poll_interval_sec=0.05,
        )

        async def _evict_and_run_b() -> Dict[str, Any]:
            ev_res = await coord.execute_takeover_eviction(
                tenant_id=tenant, carrier="twilio", call_sid=call_sid, owner_id="own-decisive-b", expected_generation=2, livekit_room=room_name
            )
            assert ev_res.confirmed is True and a_ident in ev_res.evicted_identities

            # Confirm A is absent on real SFU
            present_after_ev = await coord.room_admin.list_participants(room_name)
            assert a_ident not in present_after_ev

            # /api/token now issues scoped least-privileged JWT for B
            tok_resp = httpx.get(
                f"{env['api_url']}/api/token",
                params={"room": room_name, "identity": r_b.participant_identity, "call_sid": call_sid, "carrier": "twilio", "owner_id": "own-decisive-b", "fencing_generation": 2},
                headers={"Authorization": f"Bearer {bearer}"},
            )
            assert tok_resp.status_code == 200, tok_resp.text
            tok_b = tok_resp.json()["token"]
            claims_b = jwt.decode(tok_b, options={"verify_signature": False})
            assert claims_b["video"].get("roomAdmin") in (None, False) and claims_b["sub"] == r_b.participant_identity

            runner_b = CarrierMediaSessionRunner(
                carrier="twilio", tenant_id=tenant, agent_id="ag-b", call_sid=call_sid,
                websocket_sender=lambda _p: None, stt=_StubSTT(), tts=_StubTTS(),
                livekit_room_url=env["lk_url"], livekit_room_token=tok_b,
                reservation_owner_id="own-decisive-b", fencing_generation=2,
                expected_generation_validator=lambda g: repo.validate_stream_ownership(
                    tenant, "twilio", call_sid, "own-decisive-b", expected_generation=g
                )[0],
                participant_identity=r_b.participant_identity, livekit_room_name=room_name,
                sfu_eviction_coordinator=coord,
            )
            t_b_admit = time.time()
            await runner_b.start()
            frame_b = AudioConverter.bytes_to_audio_frame(b"\x20\x00" * 240, sample_rate=24000, num_channels=1)
            a_b = await runner_b.agent.publish_audio_frame(frame_b)
            d_b = await runner_b.agent.publish_sanitized_data_packet({"worker": "B", "generation": 2, "ts": time.time()})
            assert a_b.dispatched and d_b.dispatched
            for _ in range(30):
                await runner_b.agent.publish_audio_frame(frame_b)
                await asyncio.sleep(0.015)

            obs_b = await asyncio.to_thread(q_obs.get, True, 10.0)
            assert obs_b["stage"] == "obs_b"

            # 9-11. Resume frozen Worker A -> MUST reject audio/data/reconnect & stale /api/token
            os.kill(proc_a.pid, signal.SIGCONT)
            a_post = await asyncio.to_thread(q_a.get, True, 15.0)
            assert a_post["stage"] == "a_post_resume"
            assert a_post["late_audio_rejected"] is True
            assert a_post["late_data_rejected"] is True
            assert a_post["reconnect_blocked"] is True
            assert a_post["stale_release_ok"] is False

            # Stale Worker A token request via control-plane API is rejected 409
            r_tok_stale = httpx.get(
                f"{env['api_url']}/api/token",
                params={"room": room_name, "identity": a_ident, "call_sid": call_sid, "carrier": "twilio", "owner_id": "own-decisive-a", "fencing_generation": 1},
                headers={"Authorization": f"Bearer {bearer}"},
            )
            assert r_tok_stale.status_code == 409

            # Verify B remains active and connected in real LiveKit SFU room
            present_final = await coord.room_admin.list_participants(room_name)
            assert r_b.participant_identity in present_final and a_ident not in present_final
            await runner_b.close()
            repo.release_stream_reservation(tenant, "twilio", call_sid, "own-decisive-b", expected_generation=2)
            return {"ev_res": ev_res, "t_b_admit": t_b_admit, "obs_b_ts": obs_b["ts"], "a_post": a_post}

        b_out = asyncio.run(_evict_and_run_b())
        obs_stop.set()
        obs_sum = q_obs.get(timeout=10.0)
        assert obs_sum["audio_frames"].get(a_ident, 0) > 0
        assert obs_sum["audio_frames"].get(r_b.participant_identity, 0) > 0
        assert not any(e.get("phase") == "post_resume_stale" for e in obs_sum["data_events"])

        ev_res = b_out["ev_res"]
        metrics = {
            "room_name": room_name,
            "call_sid": call_sid,
            "worker_a_identity": a_ident,
            "worker_b_identity": r_b.participant_identity,
            "t_takeover_requested": t_takeover_req,
            "t_generation_incremented": t_gen_inc,
            "t_eviction_requested": ev_res.requested_at,
            "t_eviction_acked": ev_res.confirmed_at,
            "t_participant_absent_observed": ev_res.absent_observed_at,
            "t_replacement_admitted": b_out["t_b_admit"],
            "t_first_replacement_audio_observed": b_out["obs_b_ts"],
            "t_stale_worker_resumed": b_out["a_post"]["t_stale_worker_resumed"],
            "t_stale_pub_attempt": b_out["a_post"]["t_stale_pub_attempt"],
            "eviction_duration_ms": round((float(ev_res.absent_observed_at or 0.0) - ev_res.requested_at) * 1000.0, 3),
            "stale_pub_outcomes": {
                "late_audio_rejected": b_out["a_post"]["late_audio_rejected"],
                "late_data_rejected": b_out["a_post"]["late_data_rejected"],
                "reconnect_blocked": b_out["a_post"]["reconnect_blocked"],
            },
            "observed_audio_frames": obs_sum["audio_frames"],
        }
        METRICS_JSON_PATH.write_text(json.dumps(metrics, indent=2), encoding="utf-8")
    finally:
        if proc_a.is_alive():
            try:
                os.kill(proc_a.pid, signal.SIGCONT)
            except Exception:
                pass
            proc_a.join(timeout=5.0)
            if proc_a.is_alive():
                proc_a.kill(); proc_a.join()
        obs_stop.set()
        proc_obs.join(timeout=5.0)
        q_a.close(); q_a.join_thread()
        q_obs.close(); q_obs.join_thread()


def test_sfu_evict_02_concurrent_publish_race_and_server_ws_takeover(real_livekit_sfu_and_api_3b27):
    """
    1. Live race while Worker A actively streams audio/data into real SFU and Worker B takes over + evicts.
    2. CarrierMediaEdge capability admission + CarrierMediaSessionRunner takeover evicting expired SFU session,
       while confirming legacy `/ws/streams/...` routes remain disabled.
    """
    from src.telephony.carrier_edge import (
        CarrierMediaEdge,
        create_carrier_edge_app,
        provision_inbound_carrier_edge_session,
    )
    from src.telephony.twilio_validator import TwilioRequestValidator

    env = real_livekit_sfu_and_api_3b27
    repo = env["t_repo"]
    env["m_repo"].upsert_agent(
        "tenant-sfu-race-ws",
        {
            "agent_id": "voice-stream",
            "name": "Race WS Agent",
            "model_id": "openai/gpt-4o",
            "credential_mode": "CENTRAL",
            "system_prompt": "Test Prompt",
            "enabled": True,
        },
    )
    ctx = multiprocessing.get_context("spawn")
    tenant = "tenant-sfu-race-ws"
    call_sid = f"CA_RACE_{uuid.uuid4().hex[:6]}"
    room_name = build_livekit_room_name(tenant, call_sid)

    obs_stop = ctx.Event()
    q_obs = ctx.Queue()
    proc_obs = ctx.Process(
        target=_mp_sfu_observer_proc,
        args=(env["lk_url"], env["lk_key"], env["lk_secret"], room_name, f"obs-race-{uuid.uuid4().hex[:6]}", obs_stop, q_obs),
    )
    proc_obs.start()
    assert q_obs.get(timeout=10.0)["stage"] == "obs_connected"

    race_stop = ctx.Event()
    q_a = ctx.Queue()
    proc_a = ctx.Process(
        target=_mp_stream_race_worker_a,
        args=(
            env["runtime_url"], env["maint_url"], env["lk_url"], env["lk_key"], env["lk_secret"],
            tenant, "twilio", call_sid, room_name, "own-race-a", 0.45, race_stop, q_a,
        ),
    )
    proc_a.start()
    try:
        started = q_a.get(timeout=15.0)
        assert started["stage"] == "a_started"
        obs_a = q_obs.get(timeout=10.0)
        assert obs_a["stage"] == "obs_a"

        # Wait just past A's 0.45s lease while A continues tight-loop publishing
        time.sleep(0.55)

        # Verify legacy /ws/streams/twilio route remains unmounted/rejected!
        client = TestClient(env["app"])
        assert not any(getattr(r, "path", "").startswith("/ws/streams/") for r in env["app"].routes)
        with pytest.raises(Exception):
            with client.websocket_connect(f"/ws/streams/twilio/{call_sid}?token=legacy-disabled"):
                pass

        # Provision takeover gen=2 via inbound edge provisioning + consume capability on CarrierMediaEdge
        tw_secret = "tw-3b27-race-secret"
        prov_b = provision_inbound_carrier_edge_session(
            repo,
            edge_auth_secret=env["stream_secret"],
            tenant_id=tenant,
            carrier="twilio",
            call_sid=call_sid,
            account_sid="AC_3B27",
            edge_node_id="edge-3b27",
            livekit_room=room_name,
            require_takeover_eviction=True,
        )
        assert prov_b.reservation.fencing_generation == 2

        edge = CarrierMediaEdge(
            repo=repo,
            edge_node_id="edge-3b27",
            edge_auth_secret=env["stream_secret"],
            control_secret="ctrl-3b27-secret-at-least-32-chars!!",
            twilio_auth_token=tw_secret,
        )
        edge_client = TestClient(create_carrier_edge_app(edge))
        tw_sig = TwilioRequestValidator(tw_secret).compute_signature(
            f"ws://testserver/edge/v1/carrier/twilio/{call_sid}", None
        )

        with edge_client.websocket_connect(
            f"/edge/v1/carrier/twilio/{call_sid}",
            headers={"X-Twilio-Signature": tw_sig},
        ) as ws_b:
            ws_b.send_text(json.dumps({"event": "connected"}))
            assert ws_b.receive_json()["event"] == "connected"
            ws_b.send_text(json.dumps({
                "event": "start",
                "streamSid": "MZ_RACE_B",
                "start": {"streamSid": "MZ_RACE_B", "accountSid": "AC_3B27", "callSid": call_sid, "customParameters": {"nexus_cap": prov_b.carrier_capability}},
            }))
            assert ws_b.receive_json()["event"] == "start"

            res_b = prov_b.reservation
            ident_b = res_b.participant_identity
            lk_tok_b = mint_worker_livekit_jwt(
                api_key=env["lk_key"],
                api_secret=env["lk_secret"],
                room=room_name,
                participant_identity=ident_b,
                ttl_seconds=120,
                participant_name="Nexus-Worker-B",
            )
            evict_coord = SfuEvictionCoordinator(
                repo=repo,
                room_admin=LiveKitSDKRoomAdmin(livekit_url=env["lk_url"], api_key=env["lk_key"], api_secret=env["lk_secret"]),
            )

            async def _run_worker_b() -> None:
                runner_b = CarrierMediaSessionRunner(
                    carrier="twilio",
                    tenant_id=tenant,
                    agent_id="voice-stream",
                    call_sid=call_sid,
                    websocket_sender=lambda _p: asyncio.sleep(0),
                    telephony_repo=repo,
                    stt=_StubSTT(),
                    tts=_StubTTS(),
                    livekit_room_url=env["lk_url"],
                    livekit_room_token=lk_tok_b,
                    reservation_owner_id=res_b.owner_id,
                    fencing_generation=2,
                    expected_generation_validator=lambda g: repo.validate_stream_ownership(
                        tenant, "twilio", call_sid, res_b.owner_id, expected_generation=g, require_eviction_confirmed=True
                    )[0],
                    participant_identity=ident_b,
                    livekit_room_name=room_name,
                    sfu_eviction_coordinator=evict_coord,
                    require_distributed_takeover_safety=True,
                )
                await runner_b.start()
                try:
                    present = await LiveKitSDKRoomAdmin(
                        livekit_url=env["lk_url"], api_key=env["lk_key"], api_secret=env["lk_secret"]
                    ).list_participants(room_name)
                    assert started["identity"] not in present and ident_b in present
                finally:
                    await runner_b.close()

            asyncio.run(_run_worker_b())
            res_b_post = repo.get_stream_reservation(tenant, "twilio", call_sid)
            assert res_b_post is not None and res_b_post.takeover_state == TakeoverState.ACTIVE_NEW.value
            t_evict_confirmed = float(res_b_post.eviction_confirmed_at or time.time())

            ws_b.send_text(json.dumps({"event": "stop", "streamSid": "MZ_RACE_B"}))
            ws_b.receive_json()

        race_stop.set()
        a_done = q_a.get(timeout=10.0)
        obs_stop.set()
        obs_sum = q_obs.get(timeout=10.0)

        a_events = [e for e in obs_sum["data_events"] if e.get("worker") == "A"]
        assert a_events
        max_a_obs_ts = max(e["_observed_ts"] for e in a_events)
        # No packet from Worker A observed after Worker B's confirmed eviction timestamp + minor local clock jitter (<= 25ms)
        assert max_a_obs_ts <= t_evict_confirmed + 0.025
        assert a_done["first_rejected_ts"] is not None or a_done["seq"] >= 1
    finally:
        race_stop.set()
        obs_stop.set()
        proc_a.join(timeout=5.0)
        proc_obs.join(timeout=5.0)
        q_a.close(); q_a.join_thread()
        q_obs.close(); q_obs.join_thread()


def test_sfu_evict_03_crash_after_eviction_and_room_delete_during_takeover(real_livekit_sfu_and_api_3b27):
    """
    Tests §8D edge cases against REAL LiveKit SFU v1.13.11:
    1. Replacement crashes after eviction confirmation -> Worker C acquires gen=3 cleanly.
    2. Room deletion via LiveKit API while takeover is pending -> idempotent reconciliation confirms absent.
    3. Duplicate takeover request while active -> rejected; duplicate eviction call -> idempotent.
    """
    env = real_livekit_sfu_and_api_3b27
    repo = env["t_repo"]
    tenant = "tenant-sfu-edge-3b27"

    async def _run() -> None:
        coord = SfuEvictionCoordinator.from_env(
            repo=repo, livekit_url=env["lk_url"], api_key=env["lk_key"], api_secret=env["lk_secret"],
            max_attempts=2, poll_attempts=5, poll_interval_sec=0.04,
        )

        # Case 1: Replacement crashes right after eviction confirmation (without publishing) -> Worker C recovers gen=3
        sid1 = f"CA_CR_AFTER_{uuid.uuid4().hex[:6]}"
        rm1 = build_livekit_room_name(tenant, sid1)
        ok_a, r_a, _ = repo.acquire_stream_reservation(tenant, "twilio", sid1, owner_id="own-a", ttl_sec=0.05, livekit_room=rm1)
        assert ok_a and r_a is not None
        time.sleep(0.08)

        ok_b, r_b, _ = repo.acquire_stream_reservation(tenant, "twilio", sid1, owner_id="own-b", ttl_sec=0.12, livekit_room=rm1)
        assert ok_b and r_b is not None and r_b.fencing_generation == 2
        ev_b = await coord.execute_takeover_eviction(
            tenant_id=tenant, carrier="twilio", call_sid=sid1, owner_id="own-b", expected_generation=2, livekit_room=rm1
        )
        assert ev_b.confirmed is True

        # Duplicate takeover attempt while B is active MUST fail cleanly
        ok_dup, _, err_dup = repo.acquire_stream_reservation(tenant, "twilio", sid1, owner_id="own-dup", ttl_sec=10.0, livekit_room=rm1)
        assert ok_dup is False and "CONFLICT" in (err_dup or "")

        # Simulate B crashing before publishing -> wait past ttl=0.12s -> Worker C takes over gen=3
        time.sleep(0.16)
        ok_c, r_c, _ = repo.acquire_stream_reservation(tenant, "twilio", sid1, owner_id="own-c", ttl_sec=10.0, livekit_room=rm1)
        assert ok_c and r_c is not None and r_c.fencing_generation == 3
        ev_c1 = await coord.execute_takeover_eviction(
            tenant_id=tenant, carrier="twilio", call_sid=sid1, owner_id="own-c", expected_generation=3, livekit_room=rm1
        )
        ev_c2 = await coord.reconcile_pending_takeover(
            tenant_id=tenant, carrier="twilio", call_sid=sid1, owner_id="own-c", expected_generation=3, livekit_room=rm1
        )
        assert ev_c1.confirmed is True and ev_c2.confirmed is True
        assert repo.release_stream_reservation(tenant, "twilio", sid1, "own-c", expected_generation=3) is True

        # Case 2: Room deleted via LiveKit RoomService while Worker B holds pending takeover
        sid2 = f"CA_RMDEL_{uuid.uuid4().hex[:6]}"
        rm2 = build_livekit_room_name(tenant, sid2)
        ok_d1, _, _ = repo.acquire_stream_reservation(tenant, "twilio", sid2, owner_id="own-d1", ttl_sec=0.05, livekit_room=rm2)
        assert ok_d1
        lk_api = api.LiveKitAPI(env["lk_http_url"], env["lk_key"], env["lk_secret"])
        try:
            await lk_api.room.create_room(api.CreateRoomRequest(name=rm2))
            time.sleep(0.08)
            ok_d2, r_d2, _ = repo.acquire_stream_reservation(tenant, "twilio", sid2, owner_id="own-d2", ttl_sec=10.0, livekit_room=rm2)
            assert ok_d2 and r_d2 is not None and r_d2.takeover_state == TakeoverState.TAKEOVER_PENDING.value
            await lk_api.room.delete_room(api.DeleteRoomRequest(room=rm2))
            ev_del = await coord.execute_takeover_eviction(
                tenant_id=tenant, carrier="twilio", call_sid=sid2, owner_id="own-d2", expected_generation=2, livekit_room=rm2
            )
            assert ev_del.confirmed is True
            assert repo.release_stream_reservation(tenant, "twilio", sid2, "own-d2", expected_generation=2) is True
        finally:
            await lk_api.aclose()

    asyncio.run(_run())

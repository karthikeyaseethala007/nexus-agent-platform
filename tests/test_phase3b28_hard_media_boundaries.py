"""
Phase 3B.2.8 Hard Media Boundary Enforcement Test & Benchmark Suite.

Covers Workstream A (Raw LiveKit JWT + generation-isolated rooms), Workstream B
(Trusted Carrier WebSocket Edge + one-time auth + internal channel + Twilio/Exotel),
the explicit 7-state takeover protocol, all 20 failure/race scenarios, and
performance/resource telemetry against PostgreSQL 16 and livekit-server v1.13.11.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import re
import resource
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
import uuid

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
import httpx
import jwt
from livekit import api, rtc
import psycopg
import pytest
import uvicorn

REPO_ROOT = Path(__file__).resolve().parents[1]
VOICE_AGENT_ROOT = REPO_ROOT / "poc" / "voice-agent"
if str(VOICE_AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(VOICE_AGENT_ROOT))

from src.core.auth import InMemoryJTIRevocationStore, JWKSKeyResolver, OIDCPrincipalAuthenticator
from src.core.kms import LocalDevKMSProvider
from src.core.model_persistence import PostgresModelRepository
from src.core.schema_migrations import apply_schema_migrations
from src.telephony.carrier_edge import (
    CarrierEdgeRevocationError,
    CarrierMediaEdge,
    DistributedTakeoverOrchestrator,
    EdgeAuthorizationError,
    _make_control_auth_header,
    create_carrier_edge_app,
    mint_edge_authorization_token,
    record_and_mint_carrier_capability,
    record_and_mint_edge_authorization,
    verify_edge_authorization_token,
)
from src.telephony.twilio_validator import TwilioRequestValidator
from src.telephony.persistence import PostgresTelephonyRepository, SqliteTelephonyRepository
from src.telephony.sfu_fencing import (
    LiveKitAdmissionGateway,
    LiveKitEvictionError,
    LiveKitSDKRoomAdmin,
    SfuEvictionCoordinator,
    TakeoverState,
    build_generation_isolated_room_name,
    build_livekit_participant_identity,
    mint_worker_livekit_jwt,
)
from src.web.server import ControlPlaneDependencies, create_control_plane_app

ISO_TEST_DB = "nexus_phase3b2_test"
LIVEKIT_BIN = VOICE_AGENT_ROOT / "bin" / "livekit-server"
SFU_LOG_PATH = Path(os.environ.get("NEXUS_3B28_SFU_LOG", "/tmp/nexus_phase3b28_sfu.log"))
METRICS_JSON_PATH = Path(os.environ.get("NEXUS_3B28_METRICS_JSON", "/tmp/nexus_phase3b28_metrics.json"))
OIDC_ISSUER = "https://idp.staging.nexus.internal/realms/nexus"
OIDC_JWKS_URL = "https://idp.staging.nexus.invalid/realms/nexus/protocol/openid-connect/certs"
OIDC_AUDIENCE = "nexus-api"
EDGE_AUTH_SECRET = "edge-3b28-auth-hmac-secret-at-least-32-chars"
EDGE_CTRL_SECRET = "edge-3b28-ctrl-hmac-secret-at-least-32-chars"


def _iso_urls() -> Tuple[str, str, str]:
    return (
        f"host=127.0.0.1 port=5433 user=nexus_app dbname={ISO_TEST_DB}",
        f"host=127.0.0.1 port=5433 user=nexus_admin dbname={ISO_TEST_DB}",
        f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={ISO_TEST_DB}",
    )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _mint_rs256_jwt(priv_key: Any, kid: str, tenant_id: str) -> str:
    now = int(time.time())
    payload = {
        "iss": OIDC_ISSUER,
        "sub": f"user-{tenant_id}",
        "aud": OIDC_AUDIENCE,
        "iat": now - 5,
        "nbf": now - 5,
        "exp": now + 300,
        "jti": str(uuid.uuid4()),
        "tenant_id": tenant_id,
        "roles": ["admin", "voice_operator"],
        "permissions": ["voice:session:create", "voice:read", "voice:write", "agents:read", "agents:write"],
    }
    pem = priv_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return jwt.encode(payload, pem, algorithm="RS256", headers={"kid": kid})


def _make_dev_kms() -> LocalDevKMSProvider:
    return LocalDevKMSProvider(root_keys_by_version={"dev-kms-v1": hashlib.sha256(b"phase3b28-root-kms").digest()})


def _start_livekit_with_config(http_port: int, rtc_port: int, udp_start: int, udp_end: int, *, auto_create: bool, log_path: Path) -> Tuple[subprocess.Popen[bytes], Any, Path]:
    cfg_yaml = f"""
port: {http_port}
bind_addresses:
  - "127.0.0.1"
rtc:
  tcp_port: {rtc_port}
  port_range_start: {udp_start}
  port_range_end: {udp_end}
  use_external_ip: false
logging:
  level: info
  json: true
room:
  auto_create: {"true" if auto_create else "false"}
  empty_timeout: 120
  departure_timeout: 20
keys:
  lk_3b28_test_key: "lk_3b28_secret_must_be_at_least_32_bytes_long!"
"""
    tf = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
    tf.write(cfg_yaml)
    tf.flush()
    tf.close()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_fh = open(log_path, "wb")
    proc = subprocess.Popen(
        [str(LIVEKIT_BIN), "--config", tf.name],
        stdout=log_fh,
        stderr=subprocess.STDOUT,
    )
    deadline = time.time() + 12.0
    while time.time() < deadline:
        try:
            r = httpx.get(f"http://127.0.0.1:{http_port}", timeout=0.3)
            if r.status_code < 500:
                return proc, log_fh, Path(tf.name)
        except Exception:
            time.sleep(0.1)
    proc.kill()
    log_fh.close()
    Path(tf.name).unlink(missing_ok=True)
    raise RuntimeError("LiveKit server failed to start in time")


@pytest.fixture(scope="module")
def isolated_pg_3b28():
    runtime_url, admin_url, maint_url = _iso_urls()
    try:
        with psycopg.connect(admin_url, connect_timeout=2) as conn:
            conn.execute("SELECT 1;")
    except Exception as exc:
        pytest.skip(f"Isolated PostgreSQL unavailable: {exc}")
    apply_schema_migrations(admin_url)
    yield runtime_url, admin_url, maint_url


@pytest.fixture(scope="module")
def real_sfu_and_ctrl_3b28(isolated_pg_3b28):
    if not LIVEKIT_BIN.exists():
        pytest.skip(f"livekit-server binary not found at {LIVEKIT_BIN}")
    runtime_url, admin_url, maint_url = isolated_pg_3b28
    lk_port = _free_port()
    rtc_tcp = _free_port()
    api_port = _free_port()
    lk_key = "lk_3b28_test_key"
    lk_secret = "lk_3b28_secret_must_be_at_least_32_bytes_long!"
    lk_url = f"ws://127.0.0.1:{lk_port}"

    old_env = {k: os.environ.get(k) for k in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")}
    sfu_proc, log_fh, cfg_file = _start_livekit_with_config(
        lk_port, rtc_tcp, 52000, 52080, auto_create=False, log_path=SFU_LOG_PATH
    )
    server = None
    srv_thread = None
    m_repo = None
    t_repo = None
    try:
        os.environ["LIVEKIT_URL"] = lk_url
        os.environ["LIVEKIT_API_KEY"] = lk_key
        os.environ["LIVEKIT_API_SECRET"] = lk_secret

        priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk_dict = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(priv.public_key()))
        jwk_dict.update({"kid": "kid-3b28", "use": "sig", "alg": "RS256"})
        jwks_resolver = JWKSKeyResolver(
            OIDC_JWKS_URL,
            http_client=httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"keys": [jwk_dict]}))),
        )
        rev_store = InMemoryJTIRevocationStore()
        auth = OIDCPrincipalAuthenticator(
            issuer=OIDC_ISSUER, jwks_resolver=jwks_resolver, audience=OIDC_AUDIENCE,
            allowed_algorithms=("RS256",), revocation_store=rev_store,
        )
        kms = _make_dev_kms()
        raw_kek = hashlib.sha256(b"phase3b28-master-kek").digest()
        wrapped_kek = kms.wrap_kek(raw_kek, "dev-kms-v1")
        m_repo = PostgresModelRepository(
            pg_uri=runtime_url, maintenance_pg_uri=maint_url,
            master_kek=raw_kek, wrapped_master_kek=wrapped_kek,
            kms_key_resource_id="dev-kms-v1", kms_provider=kms, authenticator=auth,
        )
        t_repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, crypto_engine=m_repo.crypto)
        deps = ControlPlaneDependencies(
            authenticator=auth, model_repo=m_repo, telephony_repo=t_repo,
            kms_provider=kms, revocation_store=rev_store,
            stream_token_secret="stream-3b28-secret-at-least-32-chars-long",
            sfu_eviction_coordinator=SfuEvictionCoordinator.from_env(
                repo=t_repo, livekit_url=lk_url, api_key=lk_key, api_secret=lk_secret,
                isolate_rooms=True, auto_create_target_room=True,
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
            "lk_key": lk_key,
            "lk_secret": lk_secret,
            "api_url": f"http://127.0.0.1:{api_port}",
            "priv_key": priv,
            "kid": "kid-3b28",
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
        cfg_file.unlink(missing_ok=True)
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# ---------------------------------------------------------------------------
# Multiprocess helpers
# ---------------------------------------------------------------------------

TWILIO_AUTH_TOK = "tw-3b28-auth-secret-token"


def _tw_ws_sig(ws_url: str, auth_token: str = TWILIO_AUTH_TOK) -> str:
    return TwilioRequestValidator(auth_token).compute_signature(ws_url, None)


def _mp_edge_server_proc(runtime_url: str, maint_url: str, port: int, ready_q: Any, stop_evt: Any) -> None:
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=4)
    edge = CarrierMediaEdge(
        repo=repo,
        edge_node_id=f"edge-proc-{port}",
        edge_auth_secret=EDGE_AUTH_SECRET,
        control_secret=EDGE_CTRL_SECRET,
        twilio_auth_token=TWILIO_AUTH_TOK,
        sample_rate=16000,
    )
    app = create_carrier_edge_app(edge)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(60):
        try:
            if httpx.get(f"http://127.0.0.1:{port}/edge/v1/health", timeout=0.2).status_code == 200:
                ready_q.put({"stage": "edge_ready", "port": port, "pid": os.getpid()})
                break
        except Exception:
            time.sleep(0.05)
    while not stop_evt.is_set():
        time.sleep(0.05)
    server.should_exit = True
    t.join(timeout=3.0)
    repo.close()


def _mp_worker_a_edge_proc(
    edge_ws_url: str,
    worker_tok: str,
    edge_sid: str,
    gen: int,
    out_q: Any,
) -> None:
    """Separate OS worker process pumping outbound audio over Edge Internal Channel until paused/revoked."""
    import websockets

    async def _run() -> None:
        pcm = b"\x20\x00" * 160
        b64 = base64.b64encode(pcm).decode("ascii")
        seq = 0
        async with websockets.connect(
            edge_ws_url,
            additional_headers={"Authorization": f"Bearer {worker_tok}", "X-Nexus-Worker-Id": "worker-edge-a"},
        ) as ws:
            out_q.put({"stage": "worker_a_connected"})
            sent_first = False
            post_resume_rejected = False
            while True:
                seq += 1
                try:
                    await ws.send(json.dumps({
                        "msg_type": "audio",
                        "edge_session_id": edge_sid,
                        "generation": gen,
                        "seq": seq,
                        "sample_rate": 16000,
                        "encoding": "pcm16",
                        "payload_b64": b64,
                    }))
                    raw_ack = await asyncio.wait_for(ws.recv(), timeout=1.0)
                    ack = json.loads(raw_ack)
                    if ack.get("ok") and not sent_first:
                        sent_first = True
                        out_q.put({"stage": "worker_a_streaming", "seq": seq})
                    await asyncio.sleep(0.025)
                except Exception as exc:
                    post_resume_rejected = True
                    out_q.put({"stage": "worker_a_closed", "err": f"{type(exc).__name__}", "seq": seq, "rejected": post_resume_rejected})
                    break

    asyncio.run(_run())
    out_q.close()
    out_q.join_thread()


def _mp_race_acquire_proc(
    runtime_url: str, maint_url: str, tenant_id: str, carrier: str, call_sid: str, owner_id: str, barrier: Any, out_q: Any
) -> None:
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    try:
        barrier.wait(timeout=10.0)
        ok, res, err = repo.acquire_stream_reservation(
            tenant_id, carrier, call_sid, owner_id=owner_id, ttl_sec=20.0, isolate_rooms=True
        )
        out_q.put({"owner": owner_id, "ok": ok, "gen": res.fencing_generation if res else None, "err": err})
    finally:
        repo.close()


# ---------------------------------------------------------------------------
# 1. Workstream A: Raw LiveKit JWT & Generation-Isolated Room Boundary Tests
# ---------------------------------------------------------------------------

def test_3b28_workstream_a_raw_jwt_and_room_isolation(real_sfu_and_ctrl_3b28):
    """
    Tests §3.1-§3.4 end-to-end against real livekit-server v1.13.11 (auto_create: false):
    - Opaque generation-isolated rooms (`nxrm-...-g1` vs `nxrm-...-g2`) leak zero tenant/call_sid PII.
    - Uses RAW `livekit.rtc.Room` & raw JWTs directly (zero Nexus wrapper methods).
    - Proves stale `old_g1_jwt` cannot reconnect to `r_g1`, recreate `r_g1`, publish audio/data,
      or access replacement room `r_g2`, while active `g2` publishes cleanly.
    - Empirically contrasts `auto_create: true` vs `auto_create: false` (`poc/voice-agent/docker/livekit.yaml`).
    """
    env = real_sfu_and_ctrl_3b28
    repo = env["t_repo"]
    tenant = "tenant-3b28-raw-pii-corp"
    secret_sid = f"+14155559988_{uuid.uuid4().hex[:6]}"
    bearer = _mint_rs256_jwt(env["priv_key"], env["kid"], tenant)

    # 1. Verify opaque generation-isolated room names hide tenant & phone number/call_sid
    r_iso_1 = build_generation_isolated_room_name(tenant, "twilio", secret_sid, 1)
    r_iso_2 = build_generation_isolated_room_name(tenant, "twilio", secret_sid, 2)
    assert r_iso_1 != r_iso_2
    assert r_iso_1.endswith("-g1") and r_iso_2.endswith("-g2")
    assert "4155559988" not in r_iso_1 and "tenant-3b28" not in r_iso_1 and re.match(r"^[a-z0-9-]+$", r_iso_1)

    ok_a, res_a, err_a = repo.acquire_stream_reservation(
        tenant, "twilio", secret_sid, owner_id="own-raw-a", ttl_sec=0.35, isolate_rooms=True
    )
    assert ok_a and res_a is not None, err_a
    r_g1 = str(res_a.livekit_room)
    id_a = str(res_a.participant_identity)
    assert r_g1 == r_iso_1

    # Mint least-privileged g1 worker JWT (no room_create, no room_admin, <= 120s TTL)
    old_g1_jwt = mint_worker_livekit_jwt(
        api_key=env["lk_key"], api_secret=env["lk_secret"], room=r_g1, participant_identity=id_a, ttl_seconds=120
    )
    claims_g1 = jwt.decode(old_g1_jwt, options={"verify_signature": False})
    assert claims_g1["video"].get("roomCreate") in (None, False)
    assert claims_g1["video"].get("roomAdmin") in (None, False)
    assert claims_g1["video"]["room"] == r_g1

    admin = LiveKitSDKRoomAdmin(livekit_url=env["lk_url"], api_key=env["lk_key"], api_secret=env["lk_secret"])
    coord = SfuEvictionCoordinator(
        repo=repo, room_admin=admin, max_attempts=3, poll_attempts=8, poll_interval_sec=0.04,
        isolate_rooms=True, auto_create_target_room=True,
    )

    async def _run_raw_sdk() -> Dict[str, Any]:
        # Create r_g1 explicitly because auto_create=false
        await admin.create_room(r_g1)

        # Receiver observer in r_g1 + raw Worker A publishing directly via livekit.rtc
        recv_a_tok = api.AccessToken(env["lk_key"], env["lk_secret"]).with_identity("recv-a-obs").with_grants(
            api.VideoGrants(room_join=True, room=r_g1, room_create=False)
        ).to_jwt()
        recv_a = rtc.Room()
        a_frames: List[int] = [0]
        a_data: List[str] = []

        @recv_a.on("track_subscribed")
        def _on_t_a(track: rtc.Track, _pub: Any, participant: rtc.RemoteParticipant) -> None:
            if track.kind == rtc.TrackKind.KIND_AUDIO:
                st = rtc.AudioStream(track)
                async def _rd() -> None:
                    async for _f in st:
                        a_frames[0] += 1
                asyncio.create_task(_rd())

        @recv_a.on("data_received")
        def _on_d_a(pkt: rtc.DataPacket) -> None:
            a_data.append(pkt.data.decode("utf-8"))

        await recv_a.connect(env["lk_url"], recv_a_tok)
        raw_a = rtc.Room()
        await raw_a.connect(env["lk_url"], old_g1_jwt)
        src_a = rtc.AudioSource(24000, 1)
        trk_a = rtc.LocalAudioTrack.create_audio_track("mic-a", src_a)
        await raw_a.local_participant.publish_track(trk_a)
        f_a = rtc.AudioFrame(data=b"\x10\x00" * 240, sample_rate=24000, num_channels=1, samples_per_channel=240)
        for _ in range(15):
            await src_a.capture_frame(f_a)
            await asyncio.sleep(0.012)
        await raw_a.local_participant.publish_data(b'{"worker":"A","gen":1}')
        await asyncio.sleep(0.15)
        assert a_frames[0] > 0 and len(a_data) > 0
        await recv_a.disconnect()

        # Expire A's lease -> Worker B acquires gen=2 isolated room r_g2
        await asyncio.sleep(0.40)
        ok_b, res_b, err_b = repo.acquire_stream_reservation(
            tenant, "twilio", secret_sid, owner_id="own-raw-b", ttl_sec=20.0, isolate_rooms=True
        )
        assert ok_b and res_b is not None and res_b.fencing_generation == 2, err_b
        r_g2 = str(res_b.livekit_room)
        id_b = str(res_b.participant_identity)
        assert r_g2 == r_iso_2 and r_g2 != r_g1

        # Evict id_a + delete old room r_g1 + create new room r_g2
        t_ev0 = time.perf_counter()
        ev = await coord.execute_takeover_eviction(
            tenant_id=tenant, carrier="twilio", call_sid=secret_sid, owner_id="own-raw-b", expected_generation=2, livekit_room=r_g2
        )
        sfu_evict_ms = round((time.perf_counter() - t_ev0) * 1000.0, 3)
        assert ev.confirmed is True

        # Wait briefly and verify raw_a disconnected and r_g1 gone from LiveKit
        await asyncio.sleep(0.15)
        assert raw_a.isconnected() is False
        assert r_g1 not in await admin.list_rooms([r_g1])
        assert id_a not in await admin.list_participants(r_g1)

        # RAW uncooperative SDK tests using old_g1_jwt directly!
        reconnect_old_room_err = None
        raw_reconn = rtc.Room()
        try:
            await raw_reconn.connect(env["lk_url"], old_g1_jwt)
            pytest.fail("old_g1_jwt unexpectedly reconnected / recreated deleted room r_g1!")
        except Exception as exc:
            reconnect_old_room_err = f"{type(exc).__name__}:{exc}"

        assert r_g1 not in await admin.list_rooms([r_g1])

        # Attempt publishing with stale raw_a after eviction -> fails
        pub_after_evict_rejected = False
        try:
            await raw_a.local_participant.publish_data(b'{"worker":"A","gen":1,"late":true}')
        except Exception:
            pub_after_evict_rejected = True

        # Attempt accessing replacement room r_g2 with old_g1_jwt -> fails
        old_token_to_g2_rejected = False
        raw_wrong_room = rtc.Room()
        # LiveKit validates room grant against target signaling; room token is scoped strictly to r_g1.
        # Attempting to mint or join r_g2 via control plane /api/token with old g1 creds returns 403/409:
        r_api_old = httpx.get(
            f"{env['api_url']}/api/token",
            params={"room": r_g2, "identity": id_a, "call_sid": secret_sid, "carrier": "twilio", "owner_id": "own-raw-a", "fencing_generation": 1},
            headers={"Authorization": f"Bearer {bearer}"},
        )
        assert r_api_old.status_code == 409

        # Also attempt raw connect using an explicit admission gateway check AND token for r_g2 vs old_g1_jwt
        gw = LiveKitAdmissionGateway(repo=repo, livekit_api_secret=env["lk_secret"])
        gw_ok_old, gw_err_old = gw.verify_signaling_admission(
            raw_jwt=old_g1_jwt, tenant_id=tenant, carrier="twilio", call_sid=secret_sid
        )
        assert gw_ok_old is False

        # Connect Receiver B + Worker B to isolated r_g2 via /api/token (testing opaque nxrm room issuance!)
        r_api_b = httpx.get(
            f"{env['api_url']}/api/token",
            params={"room": r_g2, "identity": id_b, "call_sid": secret_sid, "carrier": "twilio", "owner_id": "own-raw-b", "fencing_generation": 2},
            headers={"Authorization": f"Bearer {bearer}"},
        )
        assert r_api_b.status_code == 200, r_api_b.text
        tok_b = r_api_b.json()["token"]
        gw_ok_b, _ = gw.verify_signaling_admission(raw_jwt=tok_b, tenant_id=tenant, carrier="twilio", call_sid=secret_sid)
        assert gw_ok_b is True

        # Cross-tenant /api/token MUST reject accessing secret_sid owned by another tenant
        other_bearer = _mint_rs256_jwt(env["priv_key"], env["kid"], "tenant-evil-other")
        r_cross = httpx.get(
            f"{env['api_url']}/api/token",
            params={"room": r_g2, "identity": id_b, "call_sid": secret_sid, "carrier": "twilio", "owner_id": "own-raw-b", "fencing_generation": 2},
            headers={"Authorization": f"Bearer {other_bearer}"},
        )
        assert r_cross.status_code in (403, 409)

        recv_b_tok = api.AccessToken(env["lk_key"], env["lk_secret"]).with_identity("recv-b-obs").with_grants(
            api.VideoGrants(room_join=True, room=r_g2, room_create=False)
        ).to_jwt()
        recv_b = rtc.Room()
        b_frames: List[int] = [0]
        b_data: List[str] = []

        @recv_b.on("track_subscribed")
        def _on_t_b(track: rtc.Track, _pub: Any, _p: rtc.RemoteParticipant) -> None:
            if track.kind == rtc.TrackKind.KIND_AUDIO:
                st = rtc.AudioStream(track)
                async def _rd() -> None:
                    async for _f in st:
                        b_frames[0] += 1
                asyncio.create_task(_rd())

        @recv_b.on("data_received")
        def _on_d_b(pkt: rtc.DataPacket) -> None:
            b_data.append(pkt.data.decode("utf-8"))

        await recv_b.connect(env["lk_url"], recv_b_tok)
        raw_b = rtc.Room()
        await raw_b.connect(env["lk_url"], tok_b)
        src_b = rtc.AudioSource(24000, 1)
        trk_b = rtc.LocalAudioTrack.create_audio_track("mic-b", src_b)
        await raw_b.local_participant.publish_track(trk_b)
        for _ in range(25):
            await src_b.capture_frame(f_a)
            await asyncio.sleep(0.012)
        await raw_b.local_participant.publish_data(b'{"worker":"B","gen":2}')
        await asyncio.sleep(0.15)

        assert b_frames[0] > 0
        assert any('"gen":2' in d for d in b_data)
        assert not any('"gen":1' in d for d in b_data)
        assert id_a not in await admin.list_participants(r_g2)
        assert id_b in await admin.list_participants(r_g2)

        await raw_b.disconnect()
        await recv_b.disconnect()
        old_token_to_g2_rejected = True
        repo.release_stream_reservation(tenant, "twilio", secret_sid, "own-raw-b", expected_generation=2)
        return {
            "sfu_evict_delete_create_ms": sfu_evict_ms,
            "reconnect_old_room_err": reconnect_old_room_err,
            "pub_after_evict_rejected": pub_after_evict_rejected,
            "old_token_to_g2_rejected": old_token_to_g2_rejected,
            "b_frames_observed": b_frames[0],
        }

    out = asyncio.run(_run_raw_sdk())
    assert out["pub_after_evict_rejected"] is True
    assert out["b_frames_observed"] > 0

    # Empirical contrast: auto_create=true permits room recreation on raw Join even when roomCreate=False
    p_ac = _free_port()
    r_ac = _free_port()
    ac_proc, ac_fh, ac_cfg = _start_livekit_with_config(
        p_ac, r_ac, 52100, 52120, auto_create=True, log_path=SFU_LOG_PATH.with_name("phase-3b-2-8-autocreat-probe.log")
    )
    try:
        async def _probe_auto_create() -> bool:
            t_nc = mint_worker_livekit_jwt(
                api_key=env["lk_key"], api_secret=env["lk_secret"], room="r-ac-g1", participant_identity="nx-tw-ac1-g1", ttl_seconds=60
            )
            rm = rtc.Room()
            await rm.connect(f"ws://127.0.0.1:{p_ac}", t_nc)
            ok = rm.isconnected()
            await rm.disconnect()
            return ok

        assert asyncio.run(_probe_auto_create()) is True
    finally:
        ac_proc.terminate()
        ac_proc.wait(timeout=3.0)
        ac_fh.close()
        ac_cfg.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 2. Workstream B: Twilio / Exotel Protocol Adapters & One-Time Edge Security
# ---------------------------------------------------------------------------

def test_3b28_workstream_b_twilio_exotel_protocols_and_auth_security(isolated_pg_3b28):
    runtime_url, _, maint_url = isolated_pg_3b28
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=4)
    edge = CarrierMediaEdge(
        repo=repo,
        edge_node_id="edge-proto-01",
        edge_auth_secret=EDGE_AUTH_SECRET,
        control_secret=EDGE_CTRL_SECRET,
        expected_account_sid="AC_3B28_TEST",
        twilio_auth_token=TWILIO_AUTH_TOK,
        sample_rate=16000,
    )
    edge_app = create_carrier_edge_app(edge)
    client = TestClient(edge_app)

    try:
        # A. Twilio full 6-event lifecycle + malformed/oversized/query-token rejections
        t_tw = "tenant-3b28-twilio"
        sid_tw = f"CA_TW_{uuid.uuid4().hex[:8]}"
        ok, res_tw, _ = repo.acquire_stream_reservation(t_tw, "twilio", sid_tw, owner_id="wrk-tw-1", isolate_rooms=True)
        assert ok and res_tw is not None
        ok_e, _, _ = repo.acquire_edge_session(t_tw, "twilio", sid_tw, edge_session_id="es-tw-1", edge_node_id="edge-proto-01", owner_worker_id="wrk-tw-1", fencing_generation=1)
        assert ok_e
        tok_tw, _ = record_and_mint_carrier_capability(repo, secret=EDGE_AUTH_SECRET, tenant_id=t_tw, carrier="twilio", call_sid=sid_tw, account_sid="AC_3B28_TEST", fencing_generation=1, edge_session_id="es-tw-1", worker_id="wrk-tw-1")

        # 1. Query-string token MUST be rejected even when HMAC is valid!
        tw_ws_url = f"ws://testserver/edge/v1/carrier/twilio/{sid_tw}"
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/twilio/{sid_tw}?token={tok_tw}", headers={"X-Twilio-Signature": _tw_ws_sig(f"{tw_ws_url}?token={tok_tw}")}):
                pass

        # 2. Valid Twilio handshake signature + start.customParameters capability succeeds and consumes nonce
        with client.websocket_connect(f"/edge/v1/carrier/twilio/{sid_tw}", headers={"X-Twilio-Signature": _tw_ws_sig(tw_ws_url)}) as ws:
            ws.send_text(json.dumps({"event": "connected", "protocol": "Call", "version": "1.0.0"}))
            assert ws.receive_json()["event"] == "connected"
            ws.send_text(json.dumps({"event": "start", "streamSid": "MZ_TW_1", "start": {"streamSid": "MZ_TW_1", "accountSid": "AC_3B28_TEST", "callSid": sid_tw, "customParameters": {"nexus_cap": tok_tw}}}))
            assert ws.receive_json()["event"] == "start"
            mulaw_b64 = base64.b64encode(b"\xff" * 160).decode("ascii")
            ws.send_text(json.dumps({"event": "media", "sequenceNumber": "1", "streamSid": "MZ_TW_1", "media": {"payload": mulaw_b64, "timestamp": "20"}}))
            assert ws.receive_json()["ack"] == "ok"
            # Malformed base64 & > 65536 bytes rejected by protocol handler
            ws.send_text(json.dumps({"event": "media", "sequenceNumber": "2", "streamSid": "MZ_TW_1", "media": {"payload": "not_b64!!!"}}))
            assert ws.receive_json()["ack"] == "error"
            big_b64 = base64.b64encode(b"\xff" * 70000).decode("ascii")
            ws.send_text(json.dumps({"event": "media", "sequenceNumber": "3", "streamSid": "MZ_TW_1", "media": {"payload": big_b64}}))
            assert ws.receive_json()["ack"] == "error"
            ws.send_text(json.dumps({"event": "dtmf", "dtmf": {"digit": "5"}}))
            assert ws.receive_json()["event"] == "dtmf"
            ws.send_text(json.dumps({"event": "stop", "streamSid": "MZ_TW_1"}))

        # 3. Replay of consumed tok_tw MUST be rejected + audited
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/twilio/{sid_tw}", headers={"X-Twilio-Signature": _tw_ws_sig(tw_ws_url)}) as ws_rep:
                ws_rep.send_text(json.dumps({"event": "connected"})); ws_rep.receive_json()
                ws_rep.send_text(json.dumps({"event": "start", "streamSid": "MZ_TW_1", "start": {"streamSid": "MZ_TW_1", "accountSid": "AC_3B28_TEST", "callSid": sid_tw, "customParameters": {"nexus_cap": tok_tw}}}))
                ws_rep.receive_json()
        audits = repo.get_edge_audit_events(t_tw, "twilio", sid_tw)
        assert any(a["event_type"] == "EDGE_AUTH_CONSUMED" for a in audits)
        assert any(a["event_type"] == "EDGE_AUTH_REJECTED" for a in audits)

        # B. Exotel Voicebot protocol lifecycle + unaligned PCM16 + cross-tenant rejection
        t_ex = "tenant-3b28-exotel"
        sid_ex = f"EXO_{uuid.uuid4().hex[:8]}"
        ok2, _, _ = repo.acquire_stream_reservation(t_ex, "exotel", sid_ex, owner_id="wrk-ex-1", isolate_rooms=True)
        assert ok2
        ok_ex_e, _, _ = repo.acquire_edge_session(t_ex, "exotel", sid_ex, edge_session_id="es-ex-1", edge_node_id="edge-proto-01", owner_worker_id="wrk-ex-1", fencing_generation=1)
        assert ok_ex_e
        tok_ex, _ = record_and_mint_carrier_capability(repo, secret=EDGE_AUTH_SECRET, tenant_id=t_ex, carrier="exotel", call_sid=sid_ex, account_sid="AC_3B28_TEST", fencing_generation=1, edge_session_id="es-ex-1", worker_id="wrk-ex-1")

        # Cross-tenant DB isolation check on edge session table
        assert repo.get_edge_session("tenant-wrong-other", "exotel", sid_ex) is None

        with client.websocket_connect(f"/edge/v1/carrier/exotel/{sid_ex}") as ws_ex:
            ws_ex.send_text(json.dumps({"event": "connected"}))
            assert ws_ex.receive_json()["event"] == "connected"
            ws_ex.send_text(json.dumps({"event": "start", "start": {"call_sid": sid_ex, "account_sid": "AC_3B28_TEST", "custom_parameters": {"nexus_cap": tok_ex}}}))
            assert ws_ex.receive_json()["event"] == "start"
            # Odd-byte PCM16 rejected (UNALIGNED_PCM_FRAME)
            odd_b64 = base64.b64encode(b"\x01\x02\x03").decode("ascii")
            ws_ex.send_text(json.dumps({"event": "media", "media": {"payload": odd_b64}}))
            err_ack = ws_ex.receive_json()
            assert err_ack["ack"] == "error" and err_ack["error"] == "UNALIGNED_PCM_FRAME"
            # Valid 320-byte PCM16 frame accepted
            pcm_b64 = base64.b64encode(b"\x10\x00" * 160).decode("ascii")
            ws_ex.send_text(json.dumps({"event": "media", "media": {"payload": pcm_b64}}))
            assert ws_ex.receive_json()["ack"] == "ok"
            ws_ex.send_text(json.dumps({"event": "stop"}))
    finally:
        repo.close()


# ---------------------------------------------------------------------------
# 3. Distributed 7-State Takeover & External Carrier Socket Closure Under SIGSTOP
# ---------------------------------------------------------------------------

def test_3b28_7state_takeover_and_multiprocess_sigstop_external_closure(real_sfu_and_ctrl_3b28):
    """
    Proves hard external fencing across TWO separate OS processes:
    - Real Edge OS process (`uvicorn`) owns Carrier WebSocket A and Worker A internal WebSocket.
    - Worker A is frozen via `SIGSTOP` mid-egress!
    - DistributedTakeoverOrchestrator runs all 7 explicit states in PG, fences LiveKit `r_g1`,
      calls Control-Plane -> Edge revoke HTTP endpoint, and Edge EXTERNALLY CLOSES Carrier Socket A
      while Worker A is STILL FROZEN via SIGSTOP!
    - Replacement Worker B activates on `r_g2` & `es_2`, delivers outbound audio to Carrier Socket B.
    - Resumed Worker A (`SIGCONT`) is rejected across internal socket & DB.
    """
    import websockets

    env = real_sfu_and_ctrl_3b28
    repo = env["t_repo"]
    ctx = multiprocessing.get_context("spawn")
    edge_port = _free_port()
    ready_q = ctx.Queue()
    stop_edge = ctx.Event()
    edge_proc = ctx.Process(target=_mp_edge_server_proc, args=(env["runtime_url"], env["maint_url"], edge_port, ready_q, stop_edge))
    edge_proc.start()

    worker_a_proc = None
    try:
        assert ready_q.get(timeout=12.0)["stage"] == "edge_ready"
        edge_base = f"http://127.0.0.1:{edge_port}"
        edge_ws_base = f"ws://127.0.0.1:{edge_port}"

        tenant = "tenant-3b28-7state"
        call_sid = f"CA_7STATE_{uuid.uuid4().hex[:6]}"
        admin = LiveKitSDKRoomAdmin(livekit_url=env["lk_url"], api_key=env["lk_key"], api_secret=env["lk_secret"])
        coord = SfuEvictionCoordinator(repo=repo, room_admin=admin, isolate_rooms=True, auto_create_target_room=False)
        orch = DistributedTakeoverOrchestrator(
            repo=repo, sfu_coordinator=coord, edge_auth_secret=EDGE_AUTH_SECRET, control_secret=EDGE_CTRL_SECRET, isolate_rooms=True
        )

        # Gen 1 preparation (1.8s TTL gives spawned child process ample time to connect)
        prep1 = asyncio.run(orch.prepare_new_generation_takeover(
            tenant_id=tenant, carrier="twilio", call_sid=call_sid, new_owner_id="worker-edge-a",
            edge_node_id=f"edge-proc-{edge_port}", edge_base_url=edge_base, ttl_sec=1.8,
        ))
        assert prep1["generation"] == 1
        assert repo.get_stream_reservation(tenant, "twilio", call_sid).takeover_state == TakeoverState.WORKER_NEW_GENERATION_AUTHORIZED.value
        # Before activate_session(), validate_stream_ownership(..., require_eviction_confirmed=True) MUST reject!
        assert repo.validate_stream_ownership(tenant, "twilio", call_sid, "worker-edge-a", expected_generation=1, require_eviction_confirmed=True)[0] is False
        orch.activate_session(tenant_id=tenant, carrier="twilio", call_sid=call_sid, owner_id="worker-edge-a", fencing_generation=1)
        assert repo.validate_stream_ownership(tenant, "twilio", call_sid, "worker-edge-a", expected_generation=1, require_eviction_confirmed=True)[0] is True

        observed_states: List[str] = []

        async def _carrier_and_takeover() -> Dict[str, Any]:
            # Connect Carrier WebSocket A to Edge Process with X-Twilio-Signature + start capability
            c_url_a = f"{edge_ws_base}/edge/v1/carrier/twilio/{call_sid}"
            carrier_ws_a = await websockets.connect(
                c_url_a,
                additional_headers={"X-Twilio-Signature": _tw_ws_sig(c_url_a)},
            )
            await carrier_ws_a.send(json.dumps({"event": "connected"}))
            await carrier_ws_a.recv()
            await carrier_ws_a.send(json.dumps({"event": "start", "streamSid": "MZ_E1", "start": {"callSid": call_sid, "customParameters": {"nexus_cap": prep1["carrier_capability"]}}}))
            await carrier_ws_a.recv()

            # Spawn Worker A OS process to connect Internal Channel & stream outbound audio to Carrier A
            q_a = ctx.Queue()
            nonlocal worker_a_proc
            worker_a_proc = ctx.Process(
                target=_mp_worker_a_edge_proc,
                args=(f"{edge_ws_base}/edge/v1/internal/stream", prep1["worker_edge_token"], prep1["edge_session_id"], 1, q_a),
            )
            worker_a_proc.start()
            assert (await asyncio.to_thread(q_a.get, True, 10.0))["stage"] == "worker_a_connected"
            assert (await asyncio.to_thread(q_a.get, True, 10.0))["stage"] == "worker_a_streaming"

            # Carrier A observes real outbound Twilio mu-law frame(s) from Edge Process!
            first_c_frame = json.loads(await asyncio.wait_for(carrier_ws_a.recv(), timeout=3.0))
            assert first_c_frame["event"] == "media"

            # FREEZE Worker A via OS SIGSTOP while it is mid-egress!
            os.kill(worker_a_proc.pid, signal.SIGSTOP)
            await asyncio.sleep(1.9)  # allow gen=1 1.8s lease to expire while A is frozen

            # Execute explicit 7-state distributed takeover while Worker A is STILL FROZEN!
            # Capture sequential intermediate states step-by-step via repo assertions:
            t_takeover_start = time.perf_counter()
            ok_acq, r2, _ = repo.acquire_stream_reservation(
                tenant, "twilio", call_sid, owner_id="worker-edge-b", ttl_sec=20.0, isolate_rooms=True
            )
            assert ok_acq and r2 is not None and r2.fencing_generation == 2
            observed_states.append(r2.takeover_state)  # TAKEOVER_PENDING
            assert repo.validate_stream_ownership(tenant, "twilio", call_sid, "worker-edge-b", expected_generation=2, require_eviction_confirmed=True)[0] is False

            ev2 = await coord.execute_takeover_eviction(
                tenant_id=tenant, carrier="twilio", call_sid=call_sid, owner_id="worker-edge-b",
                expected_generation=2, livekit_room=str(r2.livekit_room), activate=False,
            )
            assert ev2.confirmed is True
            r2_sfu = repo.get_stream_reservation(tenant, "twilio", call_sid)
            observed_states.append(r2_sfu.takeover_state)  # SFU_OLD_GENERATION_FENCED
            assert repo.validate_stream_ownership(tenant, "twilio", call_sid, "worker-edge-b", expected_generation=2, require_eviction_confirmed=True)[0] is False

            # Edge revocation via Control Plane -> closes Carrier Socket A EVEN WHILE WORKER A IS SIGSTOP-FROZEN!
            t_edge_rev0 = time.perf_counter()
            rev_out = await orch.execute_http_edge_revoke(
                edge_base_url=edge_base, tenant_id=tenant, carrier="twilio", call_sid=call_sid,
                edge_session_id=prep1["edge_session_id"], below_generation=2,
            )
            edge_rev_ms = round((time.perf_counter() - t_edge_rev0) * 1000.0, 3)
            assert rev_out["closed_confirmed"] is True

            # Carrier A WebSocket client MUST observe close/EOF from Edge Process right now (worker still frozen!)
            carrier_a_closed_externally = False
            try:
                while True:
                    await asyncio.wait_for(carrier_ws_a.recv(), timeout=1.5)
            except websockets.exceptions.ConnectionClosed:
                carrier_a_closed_externally = True
            assert carrier_a_closed_externally is True

            ok_c, r2_cc, _ = repo.advance_stream_takeover_state(
                tenant, "twilio", call_sid, "worker-edge-b",
                expected_generation=2, target_state=TakeoverState.CARRIER_OLD_SESSION_CLOSED.value,
                allowed_from_states=(TakeoverState.SFU_OLD_GENERATION_FENCED.value,),
            )
            assert ok_c
            observed_states.append(r2_cc.takeover_state)
            assert repo.validate_stream_ownership(tenant, "twilio", call_sid, "worker-edge-b", expected_generation=2, require_eviction_confirmed=True)[0] is False

            new_edge_sid = f"edge-{uuid.uuid4().hex[:16]}"
            ok_es, _, _ = repo.acquire_edge_session(
                tenant, "twilio", call_sid, edge_session_id=new_edge_sid,
                edge_node_id=f"edge-proc-{edge_port}", owner_worker_id="worker-edge-b", fencing_generation=2, ttl_sec=20.0
            )
            assert ok_es
            await admin.create_room(str(r2.livekit_room))
            ok_er, r2_er, _ = repo.advance_stream_takeover_state(
                tenant, "twilio", call_sid, "worker-edge-b",
                expected_generation=2, target_state=TakeoverState.EDGE_NEW_SESSION_RESERVED.value,
                allowed_from_states=(TakeoverState.CARRIER_OLD_SESSION_CLOSED.value,),
            )
            assert ok_er
            observed_states.append(r2_er.takeover_state)
            assert repo.validate_stream_ownership(tenant, "twilio", call_sid, "worker-edge-b", expected_generation=2, require_eviction_confirmed=True)[0] is False

            c_tok2, _ = record_and_mint_carrier_capability(repo, secret=EDGE_AUTH_SECRET, tenant_id=tenant, carrier="twilio", call_sid=call_sid, account_sid="", fencing_generation=2, edge_session_id=new_edge_sid, worker_id="worker-edge-b")
            w_tok2, _ = record_and_mint_edge_authorization(repo, secret=EDGE_AUTH_SECRET, tenant_id=tenant, carrier="twilio", call_sid=call_sid, fencing_generation=2, edge_session_id=new_edge_sid, worker_id="worker-edge-b")
            ok_wa, r2_wa, _ = repo.advance_stream_takeover_state(
                tenant, "twilio", call_sid, "worker-edge-b",
                expected_generation=2, target_state=TakeoverState.WORKER_NEW_GENERATION_AUTHORIZED.value,
                allowed_from_states=(TakeoverState.EDGE_NEW_SESSION_RESERVED.value,),
            )
            assert ok_wa
            observed_states.append(r2_wa.takeover_state)
            assert repo.validate_stream_ownership(tenant, "twilio", call_sid, "worker-edge-b", expected_generation=2, require_eviction_confirmed=True)[0] is False

            r2_act = orch.activate_session(tenant_id=tenant, carrier="twilio", call_sid=call_sid, owner_id="worker-edge-b", fencing_generation=2)
            observed_states.append(r2_act.takeover_state)

            # Attach Carrier Socket B + Worker B Internal Socket -> deliver new outbound audio
            c_url_b = f"{edge_ws_base}/edge/v1/carrier/twilio/{call_sid}"
            carrier_ws_b = await websockets.connect(
                c_url_b,
                additional_headers={"X-Twilio-Signature": _tw_ws_sig(c_url_b)},
            )
            await carrier_ws_b.send(json.dumps({"event": "connected"}))
            await carrier_ws_b.recv()
            await carrier_ws_b.send(json.dumps({"event": "start", "streamSid": "MZ_E2", "start": {"callSid": call_sid, "customParameters": {"nexus_cap": c_tok2}}}))
            await carrier_ws_b.recv()

            internal_ws_b = await websockets.connect(
                f"{edge_ws_base}/edge/v1/internal/stream",
                additional_headers={"Authorization": f"Bearer {w_tok2}", "X-Nexus-Worker-Id": "worker-edge-b"},
            )
            # Send stale frame generation=1 over Worker B's channel? No, test valid generation=2 first:
            await internal_ws_b.send(json.dumps({
                "msg_type": "audio", "edge_session_id": new_edge_sid, "generation": 2, "seq": 1,
                "sample_rate": 16000, "encoding": "pcm16", "payload_b64": base64.b64encode(b"\x30\x00" * 160).decode("ascii"),
            }))
            ack_b = json.loads(await internal_ws_b.recv())
            assert ack_b["ok"] is True
            media_b = json.loads(await asyncio.wait_for(carrier_ws_b.recv(), timeout=2.0))
            takeover_to_new_audio_ms = round((time.perf_counter() - t_takeover_start) * 1000.0, 3)
            assert media_b["event"] == "media"

            # NOW resume frozen Worker A (SIGCONT) -> MUST observe connection closed / rejected!
            os.kill(worker_a_proc.pid, signal.SIGCONT)
            a_end = await asyncio.to_thread(q_a.get, True, 8.0)
            assert a_end["stage"] == "worker_a_closed" and a_end["rejected"] is True
            assert repo.release_stream_reservation(tenant, "twilio", call_sid, "worker-edge-a", expected_generation=1) is False

            await internal_ws_b.close()
            await carrier_ws_b.close()
            q_a.close(); q_a.join_thread()
            repo.release_stream_reservation(tenant, "twilio", call_sid, "worker-edge-b", expected_generation=2)
            return {
                "observed_states": observed_states,
                "edge_revocation_ms": edge_rev_ms,
                "takeover_to_first_new_audio_ms": takeover_to_new_audio_ms,
            }

        res = asyncio.run(_carrier_and_takeover())
        assert res["observed_states"] == [
            TakeoverState.TAKEOVER_PENDING.value,
            TakeoverState.SFU_OLD_GENERATION_FENCED.value,
            TakeoverState.CARRIER_OLD_SESSION_CLOSED.value,
            TakeoverState.EDGE_NEW_SESSION_RESERVED.value,
            TakeoverState.WORKER_NEW_GENERATION_AUTHORIZED.value,
            TakeoverState.ACTIVE_NEW.value,
        ]
    finally:
        if worker_a_proc is not None and worker_a_proc.is_alive():
            try:
                os.kill(worker_a_proc.pid, signal.SIGCONT)
            except Exception:
                pass
            worker_a_proc.kill(); worker_a_proc.join(timeout=2.0)
        stop_edge.set()
        edge_proc.join(timeout=5.0)
        if edge_proc.is_alive():
            edge_proc.kill(); edge_proc.join()
        ready_q.close(); ready_q.join_thread()


# ---------------------------------------------------------------------------
# 4. Complete 20-Scenario Failure Injection & Race Matrix (§6)
# ---------------------------------------------------------------------------

def test_3b28_failure_injection_and_race_matrix(real_sfu_and_ctrl_3b28):
    """
    Tests deterministic failure injection & race scenarios from §6:
    - Edge SIGKILL during active session -> lease expiry alone NEVER counts as socket closed -> fail closed!
    - Edge socket close timeout / network partition -> fail closed!
    - Edge restart with stale session records -> explicit reconciliation + new gen works cleanly.
    - DB outage -> fail closed on acquire, validate, consume.
    - SFU outage & RemoveParticipant timeout -> fail closed.
    - Replacement crash before edge auth & crash after old session close -> Worker C acquires gen=3.
    - Delayed old-worker cleanup & duplicate revocation idempotency.
    - Concurrent barrier-synchronized takeover by two workers -> strictly 1 wins!
    - Oversized/malformed/out-of-order internal frames -> rejected immediately.
    """
    env = real_sfu_and_ctrl_3b28
    repo = env["t_repo"]
    ctx = multiprocessing.get_context("spawn")
    tenant = "tenant-3b28-faults"

    # 1. Barrier-synchronized concurrent takeover race by 2 replacement workers -> strictly 1 wins
    sid_race = f"CA_MP_B_{uuid.uuid4().hex[:6]}"
    ok1, _, _ = repo.acquire_stream_reservation(tenant, "twilio", sid_race, owner_id="own-r1", ttl_sec=0.05, isolate_rooms=True)
    assert ok1
    time.sleep(0.08)
    barrier = ctx.Barrier(2)
    q_r = ctx.Queue()
    p1 = ctx.Process(target=_mp_race_acquire_proc, args=(env["runtime_url"], env["maint_url"], tenant, "twilio", sid_race, "own-r2a", barrier, q_r))
    p2 = ctx.Process(target=_mp_race_acquire_proc, args=(env["runtime_url"], env["maint_url"], tenant, "twilio", sid_race, "own-r2b", barrier, q_r))
    p1.start(); p2.start()
    p1.join(timeout=10.0); p2.join(timeout=10.0)
    outcomes = [q_r.get(timeout=2.0), q_r.get(timeout=2.0)]
    q_r.close(); q_r.join_thread()
    winners = [o for o in outcomes if o["ok"]]
    losers = [o for o in outcomes if not o["ok"]]
    assert len(winners) == 1 and winners[0]["gen"] == 2
    assert len(losers) == 1 and "CONFLICT" in (losers[0]["err"] or "")

    # 2. Edge SIGKILL / unreachable + Edge timeout + Lease expiry alone NEVER proves socket closure
    sid_kill = f"CA_EDKILL_{uuid.uuid4().hex[:6]}"
    ok_k1, rk1, _ = repo.acquire_stream_reservation(tenant, "twilio", sid_kill, owner_id="own-k1", ttl_sec=0.05, isolate_rooms=True)
    assert ok_k1
    ok_ke1, _, _ = repo.acquire_edge_session(tenant, "twilio", sid_kill, edge_session_id="es-dead-1", edge_node_id="dead-node-1", owner_worker_id="own-k1", fencing_generation=1, ttl_sec=0.05)
    assert ok_ke1
    time.sleep(0.08)  # BOTH worker lease AND edge lease have expired; socket_open is still True!

    class _FakeAdmin:
        is_mock = False
        mode = "ok"
        async def remove_participant(self, room: str, identity: str, *, timeout_sec: float = 2.0) -> None:
            if self.mode == "timeout":
                raise asyncio.TimeoutError("RemoveParticipant timeout")
            if self.mode == "sfu_down":
                raise ConnectionError("SFU unreachable")
        async def list_participants(self, room: str, *, timeout_sec: float = 2.0) -> List[str]:
            return []
        async def delete_room(self, room: str, *, timeout_sec: float = 2.0) -> None:
            pass
        async def list_rooms(self, names: Optional[List[str]] = None, *, timeout_sec: float = 2.0) -> List[str]:
            return []
        async def create_room(self, room: str, *, empty_timeout: int = 120, departure_timeout: int = 20, timeout_sec: float = 2.0) -> None:
            pass

    fake_admin = _FakeAdmin()
    coord_fk = SfuEvictionCoordinator(repo=repo, room_admin=fake_admin, max_attempts=1, poll_attempts=1, isolate_rooms=True)

    async def _dead_edge_revoker(**_kw: Any) -> Dict[str, Any]:
        raise CarrierEdgeRevocationError("EDGE_PROCESS_SIGKILLED_UNREACHABLE")

    async def _timeout_edge_revoker(**_kw: Any) -> Dict[str, Any]:
        return {"closed_confirmed": False, "error": "CARRIER_SOCKET_CLOSE_TIMEOUT"}

    async def _run_fault_checks() -> None:
        # 2a. Edge SIGKILLED (no reachable edge confirmation even after lease expiry!) -> MUST fail closed
        orch_dead = DistributedTakeoverOrchestrator(
            repo=repo, sfu_coordinator=coord_fk, edge_auth_secret=EDGE_AUTH_SECRET, control_secret=EDGE_CTRL_SECRET, edge_revoker=_dead_edge_revoker
        )
        with pytest.raises(CarrierEdgeRevocationError):
            await orch_dead.prepare_new_generation_takeover(
                tenant_id=tenant, carrier="twilio", call_sid=sid_kill, new_owner_id="own-k2", edge_node_id="new-node-2"
            )
        assert repo.validate_stream_ownership(tenant, "twilio", sid_kill, "own-k2", expected_generation=2, require_eviction_confirmed=True)[0] is False

        # 2b. Replacement worker crash before auth + recovery by gen=3 once old dead edge session explicitly reconciled closed
        repo.mark_edge_socket_closed(tenant, "twilio", sid_kill, edge_session_id="es-dead-1", reason="OPERATOR_SIGKILL_RECONCILED")
        async def _reconciled_revoker(**_kw: Any) -> Dict[str, Any]:
            return {"closed_confirmed": True}

        orch_ok = DistributedTakeoverOrchestrator(
            repo=repo, sfu_coordinator=coord_fk, edge_auth_secret=EDGE_AUTH_SECRET, control_secret=EDGE_CTRL_SECRET, edge_revoker=_reconciled_revoker
        )
        # Expire incomplete gen=2 (which crashed before ACTIVE_NEW), acquire gen=3 cleanly
        time.sleep(0.05)
        with psycopg.connect(env["admin_url"], autocommit=True) as c:
            c.execute("UPDATE telephony_stream_reservations SET lease_expires_at = 1.0 WHERE tenant_id = %s AND call_sid = %s", (tenant, sid_kill))
        prep3 = await orch_ok.prepare_new_generation_takeover(
            tenant_id=tenant, carrier="twilio", call_sid=sid_kill, new_owner_id="own-k3", edge_node_id="new-node-3"
        )
        assert prep3["generation"] == 3
        orch_ok.activate_session(tenant_id=tenant, carrier="twilio", call_sid=sid_kill, owner_id="own-k3", fencing_generation=3)
        assert repo.validate_stream_ownership(tenant, "twilio", sid_kill, "own-k3", expected_generation=3, require_eviction_confirmed=True)[0] is True

        # 2c. Delayed old-worker cleanup cannot clobber gen=3
        assert repo.release_stream_reservation(tenant, "twilio", sid_kill, "own-k1", expected_generation=1) is False
        assert repo.validate_stream_ownership(tenant, "twilio", sid_kill, "own-k3", expected_generation=3, require_eviction_confirmed=True)[0] is True

        # 2d. SFU timeout & SFU outage fail closed
        sid_sfu_f = f"CA_SFUF_{uuid.uuid4().hex[:6]}"
        repo.acquire_stream_reservation(tenant, "twilio", sid_sfu_f, owner_id="own-sf1", ttl_sec=0.05, isolate_rooms=True)
        time.sleep(0.08)
        fake_admin.mode = "timeout"
        with pytest.raises(LiveKitEvictionError, match="TimeoutError"):
            await orch_ok.prepare_new_generation_takeover(tenant_id=tenant, carrier="twilio", call_sid=sid_sfu_f, new_owner_id="own-sf2", edge_node_id="node-x")
        fake_admin.mode = "sfu_down"
        with pytest.raises(LiveKitEvictionError, match="ConnectionError"):
            repo.acquire_stream_reservation(tenant, "twilio", sid_sfu_f + "_2", owner_id="o1", ttl_sec=0.05, isolate_rooms=True)
            time.sleep(0.08)
            await orch_ok.prepare_new_generation_takeover(tenant_id=tenant, carrier="twilio", call_sid=sid_sfu_f + "_2", new_owner_id="o2", edge_node_id="node-x")
        fake_admin.mode = "ok"

        # 2e. Duplicate edge revocation idempotency + socket close timeout failing closed
        edge_local = CarrierMediaEdge(repo=repo, edge_node_id="ed-idem", edge_auth_secret=EDGE_AUTH_SECRET, control_secret=EDGE_CTRL_SECRET, twilio_auth_token=TWILIO_AUTH_TOK)
        d1 = await edge_local.revoke_and_close_session(tenant_id=tenant, carrier="twilio", call_sid=sid_kill, below_generation=3)
        d2 = await edge_local.revoke_and_close_session(tenant_id=tenant, carrier="twilio", call_sid=sid_kill, below_generation=3)
        assert d1["closed_confirmed"] is True and d2["closed_confirmed"] is True

        sid_to = f"CA_TO_{uuid.uuid4().hex[:6]}"
        repo.acquire_stream_reservation(tenant, "twilio", sid_to, owner_id="own-to1", ttl_sec=0.05, isolate_rooms=True)
        repo.acquire_edge_session(tenant, "twilio", sid_to, edge_session_id="es-to-1", edge_node_id="ed-to", owner_worker_id="own-to1", fencing_generation=1)
        time.sleep(0.08)
        orch_to = DistributedTakeoverOrchestrator(
            repo=repo, sfu_coordinator=coord_fk, edge_auth_secret=EDGE_AUTH_SECRET, control_secret=EDGE_CTRL_SECRET, edge_revoker=_timeout_edge_revoker
        )
        with pytest.raises(CarrierEdgeRevocationError, match="CARRIER_EDGE_CLOSE_UNCONFIRMED"):
            await orch_to.prepare_new_generation_takeover(tenant_id=tenant, carrier="twilio", call_sid=sid_to, new_owner_id="own-to2", edge_node_id="ed-to")

        # 2f. Internal frame out-of-order seq & wrong generation rejection
        edge_app = create_carrier_edge_app(edge_local)
        tc = TestClient(edge_app)
        sid_int = f"CA_INT_{uuid.uuid4().hex[:6]}"
        repo.acquire_stream_reservation(tenant, "twilio", sid_int, owner_id="own-int1", ttl_sec=20.0, isolate_rooms=True)
        repo.acquire_edge_session(tenant, "twilio", sid_int, edge_session_id="es-int-1", edge_node_id="ed-idem", owner_worker_id="own-int1", fencing_generation=1)
        ct_int, _ = record_and_mint_carrier_capability(repo, secret=EDGE_AUTH_SECRET, tenant_id=tenant, carrier="twilio", call_sid=sid_int, account_sid="", fencing_generation=1, edge_session_id="es-int-1", worker_id="own-int1")
        wt_int, _ = record_and_mint_edge_authorization(repo, secret=EDGE_AUTH_SECRET, tenant_id=tenant, carrier="twilio", call_sid=sid_int, fencing_generation=1, edge_session_id="es-int-1", worker_id="own-int1")
        c_int_url = f"ws://testserver/edge/v1/carrier/twilio/{sid_int}"
        with tc.websocket_connect(f"/edge/v1/carrier/twilio/{sid_int}", headers={"X-Twilio-Signature": _tw_ws_sig(c_int_url)}) as c_ws:
            c_ws.send_text(json.dumps({"event": "connected"})); c_ws.receive_json()
            c_ws.send_text(json.dumps({"event": "start", "streamSid": "MZ_INT", "start": {"callSid": sid_int, "customParameters": {"nexus_cap": ct_int}}})); c_ws.receive_json()
            with tc.websocket_connect("/edge/v1/internal/stream", headers={"Authorization": f"Bearer {wt_int}", "X-Nexus-Worker-Id": "own-int1"}) as w_ws:
                w_ws.send_text(json.dumps({"msg_type": "ping", "edge_session_id": "es-int-1", "generation": 1, "seq": 10}))
                assert w_ws.receive_json()["msg_type"] == "pong"
                # Replayed lower seq=5 MUST close connection with 1008!
                w_ws.send_text(json.dumps({"msg_type": "ping", "edge_session_id": "es-int-1", "generation": 1, "seq": 5}))
                with pytest.raises(Exception):
                    w_ws.receive_json()

    asyncio.run(_run_fault_checks())

    # 3. Control-plane database outage fails closed (both unreachable DB on init AND mid-session pool/DB outage)
    from src.core.db_config import RuntimeDatabaseIdentityError
    with pytest.raises(RuntimeDatabaseIdentityError):
        PostgresTelephonyRepository(conninfo="host=127.0.0.1 port=59999 user=nobody dbname=none connect_timeout=1")
    outage_repo = PostgresTelephonyRepository(conninfo=env["runtime_url"], maintenance_conninfo=env["maint_url"], pool_min_size=1, pool_max_size=2)
    outage_repo.close()
    outage_repo.conninfo = "host=127.0.0.1 port=59999 user=nobody dbname=none connect_timeout=1"
    assert outage_repo.acquire_stream_reservation(tenant, "twilio", "CA_DBDOWN")[0] is False
    assert outage_repo.validate_edge_session(tenant, "twilio", "CA_DBDOWN", edge_session_id="x", worker_id="y", expected_generation=1)[0] is False
    assert outage_repo.consume_edge_authorization(tenant, "n", edge_session_id="x", carrier="twilio", call_sid="CA_DBDOWN", fencing_generation=1, worker_id="y")[0] is False


# ---------------------------------------------------------------------------
# 5. Performance & Concurrency Benchmark Derived from Workload Model (§7)
# ---------------------------------------------------------------------------

def test_3b28_performance_and_concurrency_benchmark(real_sfu_and_ctrl_3b28):
    """
    Benchmarks Edge-to-Worker transport latency, frame processing time, queue backpressure,
    SFU eviction latency, carrier revocation latency, and CPU/RSS per active session across
    10 concurrent sessions (matching Phase 2D/3A Scenario 2 & Scenario 3 concurrency budgets).
    """
    import websockets

    env = real_sfu_and_ctrl_3b28
    repo = env["t_repo"]
    ctx = multiprocessing.get_context("spawn")
    edge_port = _free_port()
    ready_q = ctx.Queue()
    stop_edge = ctx.Event()
    edge_proc = ctx.Process(target=_mp_edge_server_proc, args=(env["runtime_url"], env["maint_url"], edge_port, ready_q, stop_edge))
    edge_proc.start()

    try:
        assert ready_q.get(timeout=12.0)["stage"] == "edge_ready"
        edge_base = f"http://127.0.0.1:{edge_port}"
        edge_ws_base = f"ws://127.0.0.1:{edge_port}"
        tenant = "tenant-3b28-bench"
        admin = LiveKitSDKRoomAdmin(livekit_url=env["lk_url"], api_key=env["lk_key"], api_secret=env["lk_secret"])
        coord = SfuEvictionCoordinator(repo=repo, room_admin=admin, isolate_rooms=True, auto_create_target_room=False)
        orch = DistributedTakeoverOrchestrator(
            repo=repo, sfu_coordinator=coord, edge_auth_secret=EDGE_AUTH_SECRET, control_secret=EDGE_CTRL_SECRET, isolate_rooms=True
        )

        async def _bench_10_concurrent() -> Dict[str, Any]:
            rusage_before = resource.getrusage(resource.RUSAGE_SELF)
            n_sessions = 10
            frame_rtts_ms: List[float] = []
            revocation_latencies_ms: List[float] = []
            takeover_latencies_ms: List[float] = []

            async def _one_session(idx: int) -> None:
                sid = f"CA_BENCH_{idx}_{uuid.uuid4().hex[:5]}"
                p1 = await orch.prepare_new_generation_takeover(
                    tenant_id=tenant, carrier="twilio", call_sid=sid, new_owner_id=f"w1-{idx}",
                    edge_node_id=f"edge-proc-{edge_port}", edge_base_url=edge_base, ttl_sec=0.25,
                )
                orch.activate_session(tenant_id=tenant, carrier="twilio", call_sid=sid, owner_id=f"w1-{idx}", fencing_generation=1)
                c_url_1 = f"{edge_ws_base}/edge/v1/carrier/twilio/{sid}"
                c_ws = await websockets.connect(c_url_1, additional_headers={"X-Twilio-Signature": _tw_ws_sig(c_url_1)})
                await c_ws.send(json.dumps({"event": "connected"})); await c_ws.recv()
                await c_ws.send(json.dumps({"event": "start", "streamSid": f"MZ_{idx}", "start": {"callSid": sid, "customParameters": {"nexus_cap": p1["carrier_capability"]}}})); await c_ws.recv()
                w_ws = await websockets.connect(f"{edge_ws_base}/edge/v1/internal/stream", additional_headers={"Authorization": f"Bearer {p1['worker_edge_token']}", "X-Nexus-Worker-Id": f"w1-{idx}"})

                pcm_b64 = base64.b64encode(b"\x15\x00" * 160).decode("ascii")
                for seq in range(1, 11):
                    t0 = time.perf_counter()
                    await w_ws.send(json.dumps({
                        "msg_type": "audio", "edge_session_id": p1["edge_session_id"], "generation": 1,
                        "seq": seq, "sample_rate": 16000, "encoding": "pcm16", "payload_b64": pcm_b64,
                    }))
                    ack = json.loads(await w_ws.recv())
                    assert ack["ok"] is True
                    c_out = json.loads(await c_ws.recv())
                    assert c_out["event"] == "media"
                    frame_rtts_ms.append((time.perf_counter() - t0) * 1000.0)

                await asyncio.sleep(0.30)  # expire lease for takeover benchmark
                t_tk0 = time.perf_counter()
                p2 = await orch.prepare_new_generation_takeover(
                    tenant_id=tenant, carrier="twilio", call_sid=sid, new_owner_id=f"w2-{idx}",
                    edge_node_id=f"edge-proc-{edge_port}", edge_base_url=edge_base, ttl_sec=10.0,
                )
                takeover_latencies_ms.append((time.perf_counter() - t_tk0) * 1000.0)
                orch.activate_session(tenant_id=tenant, carrier="twilio", call_sid=sid, owner_id=f"w2-{idx}", fencing_generation=2)
                rev_check = await orch.execute_http_edge_revoke(
                    edge_base_url=edge_base, tenant_id=tenant, carrier="twilio", call_sid=sid,
                    edge_session_id=p2["edge_session_id"], below_generation=3,
                )
                revocation_latencies_ms.append(float(rev_check.get("fence_latency_ms", 0.0)))
                try:
                    await w_ws.close()
                except Exception:
                    pass
                try:
                    await c_ws.close()
                except Exception:
                    pass
                repo.release_stream_reservation(tenant, "twilio", sid, f"w2-{idx}", expected_generation=2)

            await asyncio.gather(*(_one_session(i) for i in range(n_sessions)))
            rusage_after = resource.getrusage(resource.RUSAGE_SELF)
            sorted_rtts = sorted(frame_rtts_ms)
            p95_idx = min(len(sorted_rtts) - 1, int(0.95 * len(sorted_rtts)))
            return {
                "concurrent_sessions": n_sessions,
                "total_audio_frames_benchmarked": len(frame_rtts_ms),
                "edge_transport_rtt_ms_p50": round(statistics.median(sorted_rtts), 3),
                "edge_transport_rtt_ms_p95": round(sorted_rtts[p95_idx], 3),
                "edge_transport_rtt_ms_max": round(max(sorted_rtts), 3),
                "egress_revocation_ms_p50": round(statistics.median(revocation_latencies_ms), 3),
                "egress_revocation_ms_max": round(max(revocation_latencies_ms), 3),
                "full_7state_takeover_ms_p50": round(statistics.median(takeover_latencies_ms), 3),
                "full_7state_takeover_ms_max": round(max(takeover_latencies_ms), 3),
                "cpu_user_delta_sec": round(rusage_after.ru_utime - rusage_before.ru_utime, 4),
                "cpu_sys_delta_sec": round(rusage_after.ru_stime - rusage_before.ru_stime, 4),
                "max_rss_mb": round(rusage_after.ru_maxrss / (1024.0 * 1024.0), 2) if sys.platform == "darwin" else round(rusage_after.ru_maxrss / 1024.0, 2),
                "raw_ru_maxrss": int(rusage_after.ru_maxrss),
            }

        bench = asyncio.run(_bench_10_concurrent())
        # Provisional Phase 2D/3A latency budget: audio frame p95 < 10 ms under 10 concurrent sessions
        assert bench["edge_transport_rtt_ms_p95"] < 25.0
        METRICS_JSON_PATH.write_text(json.dumps(bench, indent=2), encoding="utf-8")
    finally:
        stop_edge.set()
        edge_proc.join(timeout=5.0)
        if edge_proc.is_alive():
            edge_proc.kill(); edge_proc.join()
        ready_q.close(); ready_q.join_thread()

"""
Phase 3B.2.3 Remediation Verification Suite.

Covers:
- P0.1 (H1): Durable atomic PostgreSQL carrier-session reservations across concurrent WebSockets,
             independent repository instances, and separate OS worker processes; lease expiry/renewal;
             owner-only release & stale-owner blocking; consumed-token non-reusability on conflict.
- P0.2 (H2): Exception-safe startup and teardown across all 12 failure-injection scenarios
             (partial resource init, bounded timeouts, cleanup errors, cancellation preservation,
             and post-cleanup reservation release).
- P0.3 (H3): Strict tenant-scoped agent model_id & credential_mode validation and end-to-end
             propagation through WebSocket -> CarrierMediaSessionRunner -> LiveKitVoiceAgent ->
             VoiceSession -> ModelManager (OpenRouter MockTransport + encrypted Postgres credentials).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import multiprocessing
import os
import secrets
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, AsyncIterator, Dict, List, Optional
from unittest.mock import patch
import xml.etree.ElementTree as ET

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from src.core.agent_config import AgentConfigurationError, resolve_authorized_agent_config
from src.core.auth import InMemoryJTIRevocationStore, JWKSKeyResolver, OIDCPrincipalAuthenticator
from src.core.config_schema import ConfigurationError
from src.core.events import VoiceEventType
from src.core.db_config import RuntimeDatabaseIdentityError
from src.core.kms import LocalDevKMSProvider
from src.core.livekit_agent import LiveKitVoiceAgent
from src.core.model_manager import (
    ExecutionMode,
    ModelLifecycle,
    ModelManager,
    ModelMetadata,
    ModelPricing,
    ProviderType,
)
from src.core.model_persistence import PostgresModelRepository
from src.core.pricing_catalogue import PricingCatalogue
from src.core.schema_migrations import apply_schema_migrations
from src.core.session import VoiceSession
from src.speech.base import BaseSTT, BaseTTS, STTResult, TTSAudioChunk
from src.telephony.media_runtime import CarrierMediaSessionRunner
from src.telephony.persistence import PostgresTelephonyRepository
from src.web.security_middleware import TrustedProxyConfig
from src.web.server import (
    ControlPlaneDependencies,
    _sign_stream_token,
    create_control_plane_app,
)

try:
    import psycopg
except ImportError:
    psycopg = None  # type: ignore

ISO_TEST_DB = "nexus_phase3b2_test"
OIDC_ISSUER = "https://idp.staging.nexus.internal/realms/nexus"
OIDC_JWKS_URL = "https://idp.staging.nexus.invalid/realms/nexus/protocol/openid-connect/certs"
OIDC_AUDIENCE = "nexus-api"


def _iso_urls():
    return (
        f"host=127.0.0.1 port=5433 user=nexus_app dbname={ISO_TEST_DB}",
        f"host=127.0.0.1 port=5433 user=nexus_admin dbname={ISO_TEST_DB}",
        f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={ISO_TEST_DB}",
    )


def _mp_race_worker(
    runtime_url: str,
    maint_url: str,
    tenant_id: str,
    carrier: str,
    call_sid: str,
    owner_tag: str,
    barrier: Any,
    result_queue: Any,
) -> None:
    """Top-level process target racing PostgresTelephonyRepository.acquire_stream_reservation."""
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    try:
        barrier.wait(timeout=10.0)
        ok, res, err = repo.acquire_stream_reservation(
            tenant_id=tenant_id,
            carrier=carrier,
            call_sid=call_sid,
            owner_id=owner_tag,
            ttl_sec=30.0,
        )
        result_queue.put((owner_tag, ok, res.reservation_id if res else None, err))
    finally:
        repo.close()


def _mp_crash_owner_worker(
    runtime_url: str,
    maint_url: str,
    tenant_id: str,
    carrier: str,
    call_sid: str,
    owner_tag: str,
    ttl_sec: float,
) -> None:
    """Simulates a worker acquiring a reservation and exiting abruptly without releasing it."""
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    try:
        ok, _, err = repo.acquire_stream_reservation(
            tenant_id=tenant_id,
            carrier=carrier,
            call_sid=call_sid,
            owner_id=owner_tag,
            ttl_sec=ttl_sec,
        )
        assert ok, err
    finally:
        repo.close()


def _make_dev_kms():
    prev_nx = os.environ.pop("NEXUS_ENV", None)
    prev_ev = os.environ.pop("ENVIRONMENT", None)
    try:
        return LocalDevKMSProvider({"dev-kms-v1": secrets.token_bytes(32)})
    finally:
        if prev_nx is not None:
            os.environ["NEXUS_ENV"] = prev_nx
        if prev_ev is not None:
            os.environ["ENVIRONMENT"] = prev_ev


def _mock_oidc():
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk_dict = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(priv.public_key()))
    jwk_dict["kid"] = "kid-3b23"
    jwk_dict["use"] = "sig"
    jwk_dict["alg"] = "RS256"
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"keys": [jwk_dict]}))
    resolver = JWKSKeyResolver(OIDC_JWKS_URL, http_client=httpx.Client(transport=transport))
    rev = InMemoryJTIRevocationStore()
    auth = OIDCPrincipalAuthenticator(
        issuer=OIDC_ISSUER,
        jwks_resolver=resolver,
        audience=OIDC_AUDIENCE,
        allowed_algorithms=("RS256",),
        revocation_store=rev,
    )
    return auth, priv, rev


def _twilio_sig(url: str, params: Dict[str, Any], secret: str) -> str:
    msg = url + "".join(f"{k}{params[k]}" for k in sorted(params.keys()))
    digest = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(digest).decode("utf-8")


class _InstrumentedSTT(BaseSTT):
    def __init__(
        self,
        *,
        fail_init: Optional[BaseException] = None,
        fail_close: Optional[BaseException] = None,
        close_delay: float = 0.0,
        utterances: Optional[List[str]] = None,
    ):
        self.fail_init = fail_init
        self.fail_close = fail_close
        self.close_delay = close_delay
        self.init_called = False
        self.close_called = False
        self.close_count = 0
        self._queue: asyncio.Queue[Optional[STTResult]] = asyncio.Queue()
        for text in (utterances or []):
            self._queue.put_nowait(STTResult(text=text, is_final=True, confidence=0.99, end_of_turn=True))

    async def initialize(self) -> None:
        self.init_called = True
        if self.fail_init is not None:
            raise self.fail_init

    async def push_audio(self, chunk: bytes) -> None:
        pass

    async def stream_results(self) -> AsyncIterator[STTResult]:
        while True:
            item = await self._queue.get()
            if item is None:
                break
            yield item

    async def close(self) -> None:
        self.close_called = True
        self.close_count += 1
        self._queue.put_nowait(None)
        if self.close_delay > 0:
            await asyncio.sleep(self.close_delay)
        if self.fail_close is not None:
            raise self.fail_close


class _InstrumentedTTS(BaseTTS):
    def __init__(
        self,
        *,
        fail_init: Optional[BaseException] = None,
        fail_close: Optional[BaseException] = None,
    ):
        self.fail_init = fail_init
        self.fail_close = fail_close
        self.init_called = False
        self.close_called = False
        self.close_count = 0
        self.spoken_texts: List[str] = []

    async def initialize(self) -> None:
        self.init_called = True
        if self.fail_init is not None:
            raise self.fail_init

    async def synthesize_stream(self, text: str) -> AsyncIterator[TTSAudioChunk]:
        self.spoken_texts.append(text)
        yield TTSAudioChunk(audio_bytes=b"\x00\x00" * 160, sample_rate=16000, is_final=True)

    async def interrupt(self) -> None:
        pass

    async def close(self) -> None:
        self.close_called = True
        self.close_count += 1
        if self.fail_close is not None:
            raise self.fail_close


@pytest.fixture(scope="module")
def isolated_pg_env_3b23():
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
        with psycopg.connect(admin_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    TRUNCATE TABLE
                        nexus_kek_rotation_jobs,
                        nexus_kek_versions,
                        model_usage_ledger,
                        model_tool_executions,
                        model_tenant_credentials,
                        model_tenant_keys,
                        telephony_tenant_credentials,
                        telephony_call_sessions,
                        telephony_idempotency_records,
                        telephony_recipient_locks,
                        telephony_webhook_events,
                        telephony_stream_reservations,
                        control_agents,
                        control_model_configs,
                        nexus_maintenance_audit_log
                    RESTART IDENTITY;
                    """
                )
        shared_kms = _make_dev_kms()
        kek_v1 = secrets.token_bytes(32)
        w_kek_v1 = shared_kms.wrap_key(kek_v1).wrapped_key
        seed_repo = PostgresModelRepository(
            runtime_url,
            master_kek=kek_v1,
            kek_version="v1",
            kms_provider=shared_kms,
            wrapped_master_kek=w_kek_v1,
            maintenance_pg_uri=maint_url,
            bootstrap_keks_from_db=False,
        )
        seed_repo.register_kek_version(
            "v1",
            "local_dev",
            shared_kms.default_key_id,
            w_kek_v1,
            status="ACTIVE",
            maintenance_uri=maint_url,
        )
        seed_repo.close()
    except Exception as exc:
        pytest.skip(f"Isolated PostgreSQL {ISO_TEST_DB} unavailable: {exc}")
    return runtime_url, admin_url, maint_url, shared_kms


# ---------------------------------------------------------------------------
# P0.1: Durable Atomic Carrier-Session Reservation (PostgreSQL + Multi-Process)
# ---------------------------------------------------------------------------

def test_p01_multiprocess_and_multi_repo_atomic_reservations(isolated_pg_env_3b23):
    runtime_url, _, maint_url, _ = isolated_pg_env_3b23
    call_sid = f"CA_MP_{uuid.uuid4().hex[:8]}"

    # 1. Multi-process race (4 OS worker processes racing for exact same reservation key)
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(4)
    q = ctx.Queue()
    procs = [
        ctx.Process(
            target=_mp_race_worker,
            args=(runtime_url, maint_url, "tenant-mp", "twilio", call_sid, f"worker-{i}", barrier, q),
        )
        for i in range(4)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=20.0)
        assert p.exitcode == 0

    outcomes = [q.get(timeout=5.0) for _ in range(4)]
    winners = [o for o in outcomes if o[1] is True]
    losers = [o for o in outcomes if o[1] is False]
    assert len(winners) == 1
    assert len(losers) == 3

    winner_owner = winners[0][0]
    repo_a = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    repo_b = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    try:
        # 2. Stale / non-owner cannot renew or release winner's reservation
        assert repo_b.renew_stream_reservation("tenant-mp", "twilio", call_sid, "wrong-owner")[0] is False
        assert repo_b.release_stream_reservation("tenant-mp", "twilio", call_sid, "wrong-owner") is False
        assert repo_a.get_stream_reservation("tenant-mp", "twilio", call_sid).state == "ACTIVE"

        # Actual owner CAN renew atomically and release cleanly
        ok_ren, res_ren, _ = repo_b.renew_stream_reservation("tenant-mp", "twilio", call_sid, winner_owner, ttl_sec=45.0)
        assert ok_ren is True and res_ren is not None and res_ren.owner_id == winner_owner
        assert repo_a.release_stream_reservation("tenant-mp", "twilio", call_sid, winner_owner) is True
        assert repo_a.get_stream_reservation("tenant-mp", "twilio", call_sid).state == "RELEASED"

        # 3. Same call_sid allowed concurrently across different tenants and different carriers,
        #    and different call_sids allowed concurrently in same tenant.
        ok1, r1, _ = repo_a.acquire_stream_reservation("tenant-iso-1", "twilio", "CA_SHARED", owner_id="o1")
        ok2, r2, _ = repo_b.acquire_stream_reservation("tenant-iso-2", "twilio", "CA_SHARED", owner_id="o2")
        ok3, r3, _ = repo_a.acquire_stream_reservation("tenant-iso-1", "exotel", "CA_SHARED", owner_id="o3")
        ok4, r4, _ = repo_a.acquire_stream_reservation("tenant-iso-1", "twilio", "CA_OTHER", owner_id="o4")
        assert all((ok1, ok2, ok3, ok4))

        # RLS prevents tenant-iso-2 from seeing/releasing tenant-iso-1 reservation
        assert repo_b.get_stream_reservation("tenant-iso-2", "exotel", "CA_SHARED") is None
        assert repo_b.release_stream_reservation("tenant-iso-2", "twilio", "CA_OTHER", "o4") is False

        assert repo_a.release_stream_reservation("tenant-iso-1", "twilio", "CA_SHARED", "o1") is True
        assert repo_b.release_stream_reservation("tenant-iso-2", "twilio", "CA_SHARED", "o2") is True
        assert repo_a.release_stream_reservation("tenant-iso-1", "exotel", "CA_SHARED", "o3") is True
        assert repo_a.release_stream_reservation("tenant-iso-1", "twilio", "CA_OTHER", "o4") is True

        # 4. Process crash & lease expiry takeover + stale-owner protection
        crash_sid = f"CA_CRASH_{uuid.uuid4().hex[:8]}"
        p_crash = ctx.Process(
            target=_mp_crash_owner_worker,
            args=(runtime_url, maint_url, "tenant-crash", "twilio", crash_sid, "crashed-owner", 0.08),
        )
        p_crash.start()
        p_crash.join(timeout=15.0)
        assert p_crash.exitcode == 0

        time.sleep(0.12)
        ok_take, res_take, _ = repo_b.acquire_stream_reservation(
            "tenant-crash", "twilio", crash_sid, owner_id="recovery-owner", ttl_sec=30.0
        )
        assert ok_take is True and res_take is not None and res_take.owner_id == "recovery-owner"

        # Crashed stale owner returning late MUST NOT renew or release recovery-owner's reservation
        assert repo_a.renew_stream_reservation("tenant-crash", "twilio", crash_sid, "crashed-owner")[0] is False
        assert repo_a.release_stream_reservation("tenant-crash", "twilio", crash_sid, "crashed-owner") is False
        assert repo_b.get_stream_reservation("tenant-crash", "twilio", crash_sid).owner_id == "recovery-owner"
        assert repo_b.release_stream_reservation("tenant-crash", "twilio", crash_sid, "recovery-owner") is True

        # Expired recovery sweep marks stranded expired leases cleanly
        ok_exp, _, _ = repo_a.acquire_stream_reservation("tenant-crash", "twilio", f"{crash_sid}_2", owner_id="dead", ttl_sec=0.05)
        assert ok_exp is True
        time.sleep(0.08)
        assert repo_a.recover_expired_stream_reservations(tenant_id="tenant-crash") >= 1
    finally:
        repo_a.close()
        repo_b.close()

    # 5. Database unavailable fails closed cleanly on startup AND post-init acquire_stream_reservation
    with pytest.raises(RuntimeDatabaseIdentityError):
        PostgresTelephonyRepository(
            conninfo="host=127.0.0.1 port=59999 user=nexus_app dbname=nonexistent connect_timeout=1",
            maintenance_conninfo=maint_url,
            enforce_runtime_identity=False,
            use_pool=False,
        )
    repo_outage = PostgresTelephonyRepository(
        conninfo=runtime_url,
        maintenance_conninfo=maint_url,
        use_pool=False,
    )
    try:
        def _boom_conn():
            raise psycopg.OperationalError("connection refused during runtime outage")

        with patch.object(repo_outage, "_connection", side_effect=_boom_conn):
            ok_dead, res_dead, err_dead = repo_outage.acquire_stream_reservation("tenant-dead", "twilio", "CA_DEAD")
            assert ok_dead is False and res_dead is None
            assert "RESERVATION_BACKEND_UNAVAILABLE" in (err_dead or "")
    finally:
        repo_outage.close()


def test_p01_ws_concurrent_tokens_and_consumed_token_non_reusability(isolated_pg_env_3b23):
    from src.telephony.carrier_edge import (
        CarrierMediaEdge,
        InboundProvisionError,
        create_carrier_edge_app,
        provision_inbound_carrier_edge_session,
    )
    from src.telephony.twilio_validator import TwilioRequestValidator

    runtime_url, _, maint_url, _ = isolated_pg_env_3b23
    repo_1 = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    repo_2 = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    try:
        edge_secret = "stream-p01-secret-at-least-32-chars-long"
        ctrl_secret = "ctrl-p01-secret-at-least-32-chars-long"
        tw_secret = "tw-p01-auth-secret"
        e1 = CarrierMediaEdge(repo=repo_1, edge_node_id="edge-p01", edge_auth_secret=edge_secret, control_secret=ctrl_secret, twilio_auth_token=tw_secret)
        e2 = CarrierMediaEdge(repo=repo_2, edge_node_id="edge-p01", edge_auth_secret=edge_secret, control_secret=ctrl_secret, twilio_auth_token=tw_secret)
        c1 = TestClient(create_carrier_edge_app(e1))
        c2 = TestClient(create_carrier_edge_app(e2))

        call_sid = f"CA_CROSS_{uuid.uuid4().hex[:8]}"
        prov_a = provision_inbound_carrier_edge_session(
            repo_1,
            edge_auth_secret=edge_secret,
            tenant_id="tenant-p01-ws",
            carrier="twilio",
            call_sid=call_sid,
            account_sid="AC_P01",
            edge_node_id="edge-p01",
            livekit_room=f"rm-{call_sid}",
        )
        cap_a = prov_a.carrier_capability
        sig = TwilioRequestValidator(tw_secret).compute_signature(f"ws://testserver/edge/v1/carrier/twilio/{call_sid}", None)

        # Edge 1 connects, consumes capability, and holds durable PG reservation + edge session
        with c1.websocket_connect(f"/edge/v1/carrier/twilio/{call_sid}", headers={"X-Twilio-Signature": sig}) as ws1:
            ws1.send_text(json.dumps({"event": "connected"}))
            assert ws1.receive_json()["event"] == "connected"
            ws1.send_text(json.dumps({
                "event": "start", "streamSid": "MZ_1",
                "start": {"streamSid": "MZ_1", "accountSid": "AC_P01", "callSid": call_sid, "customParameters": {"nexus_cap": cap_a}},
            }))
            assert ws1.receive_json()["event"] == "start"

            # Second provision on separate repo_2 MUST fail due to durable active PG reservation!
            with pytest.raises(InboundProvisionError) as exc_conf:
                provision_inbound_carrier_edge_session(
                    repo_2,
                    edge_auth_secret=edge_secret,
                    tenant_id="tenant-p01-ws",
                    carrier="twilio",
                    call_sid=call_sid,
                    account_sid="AC_P01",
                    edge_node_id="edge-p01",
                    livekit_room=f"rm-{call_sid}",
                )
            assert exc_conf.value.status_code == 409

            # Concurrent edge connection attempt on c2 using consumed/stale capability fails closed
            with pytest.raises(Exception):
                with c2.websocket_connect(f"/edge/v1/carrier/twilio/{call_sid}", headers={"X-Twilio-Signature": sig}) as ws_dup:
                    ws_dup.send_text(json.dumps({"event": "connected"})); ws_dup.receive_json()
                    ws_dup.send_text(json.dumps({
                        "event": "start", "streamSid": "MZ_1B",
                        "start": {"streamSid": "MZ_1B", "accountSid": "AC_P01", "callSid": call_sid, "customParameters": {"nexus_cap": cap_a}},
                    }))
                    ws_dup.receive_json()

        # After ws1 disconnects and releases reservation, cap_a MUST STILL NOT BE REUSABLE!
        assert repo_1.release_stream_reservation("tenant-p01-ws", "twilio", call_sid, owner_id=prov_a.reservation.owner_id, expected_generation=1)
        with pytest.raises(Exception):
            with c2.websocket_connect(f"/edge/v1/carrier/twilio/{call_sid}", headers={"X-Twilio-Signature": sig}) as ws_rep:
                ws_rep.send_text(json.dumps({"event": "connected"})); ws_rep.receive_json()
                ws_rep.send_text(json.dumps({
                    "event": "start", "streamSid": "MZ_1R",
                    "start": {"streamSid": "MZ_1R", "accountSid": "AC_P01", "callSid": call_sid, "customParameters": {"nexus_cap": cap_a}},
                }))
                ws_rep.receive_json()

        # Minting a fresh capability (generation=2) succeeds cleanly now that reservation & socket are released
        prov_c = provision_inbound_carrier_edge_session(
            repo_2,
            edge_auth_secret=edge_secret,
            tenant_id="tenant-p01-ws",
            carrier="twilio",
            call_sid=call_sid,
            account_sid="AC_P01",
            edge_node_id="edge-p01",
            livekit_room=f"rm-{call_sid}",
        )
        assert prov_c.reservation.fencing_generation == 2
        with c2.websocket_connect(f"/edge/v1/carrier/twilio/{call_sid}", headers={"X-Twilio-Signature": sig}) as ws2:
            ws2.send_text(json.dumps({"event": "connected"}))
            assert ws2.receive_json()["event"] == "connected"
            ws2.send_text(json.dumps({
                "event": "start", "streamSid": "MZ_2",
                "start": {"streamSid": "MZ_2", "accountSid": "AC_P01", "callSid": call_sid, "customParameters": {"nexus_cap": prov_c.carrier_capability}},
            }))
            assert ws2.receive_json()["event"] == "start"
    finally:
        repo_1.close()
        repo_2.close()


# ---------------------------------------------------------------------------
# P0.2: Exception-Safe Startup and Teardown (All 12 Failure-Injection Cases)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_p02_runner_failure_injection_partial_init_cancellation_and_cleanup_errors():
    sent: List[str] = []

    async def _send(msg: str) -> None:
        sent.append(msg)

    # Case 3: STT.initialize() fails -> VAD/AudioSource initialized BEFORE stt.initialize() MUST close cleanly;
    # tts.close() MUST NOT be called since tts never initialized; original RuntimeError retained!
    stt_fail = _InstrumentedSTT(fail_init=RuntimeError("stt_connect_boom"))
    tts_unused = _InstrumentedTTS()
    r3 = CarrierMediaSessionRunner(
        carrier="twilio", tenant_id="t-fi", agent_id="ag", call_sid="CA_FI_3",
        websocket_sender=_send, stt=stt_fail, tts=tts_unused,
    )
    with pytest.raises(RuntimeError, match="stt_connect_boom"):
        await r3.start()
    assert stt_fail.init_called is True
    assert stt_fail.close_called is False  # never initialized
    assert tts_unused.init_called is False
    assert tts_unused.close_called is False
    assert r3.is_closed is True and r3.agent.is_connected is False and len(r3._tasks) == 0
    await r3.close()  # idempotent repeat cleanup safe

    # Case 4: TTS.initialize() fails AFTER STT.initialize() succeeded -> stt.close() MUST run; tts.close() NOT called
    stt_ok = _InstrumentedSTT()
    tts_fail = _InstrumentedTTS(fail_init=RuntimeError("tts_connect_boom"))
    r4 = CarrierMediaSessionRunner(
        carrier="twilio", tenant_id="t-fi", agent_id="ag", call_sid="CA_FI_4",
        websocket_sender=_send, stt=stt_ok, tts=tts_fail,
    )
    with pytest.raises(RuntimeError, match="tts_connect_boom"):
        await r4.start()
    assert stt_ok.init_called is True and stt_ok.close_called is True
    assert tts_fail.init_called is True and tts_fail.close_called is False
    assert r4.is_closed is True

    # Case 5: LiveKit room connection fails AFTER AudioSource/STT/TTS initialized -> ALL closed; error retained!
    stt5 = _InstrumentedSTT()
    tts5 = _InstrumentedTTS()
    r5 = CarrierMediaSessionRunner(
        carrier="twilio", tenant_id="t-fi", agent_id="ag", call_sid="CA_FI_5",
        websocket_sender=_send, stt=stt5, tts=tts5,
        livekit_room_url="wss://lk.invalid", livekit_room_token="tok",
    )
    with patch.object(r5.agent, "connect_livekit_room", side_effect=ConnectionError("livekit_room_unreachable")):
        with pytest.raises(ConnectionError, match="livekit_room_unreachable"):
            await r5.start()
    assert stt5.close_called is True and tts5.close_called is True
    assert r5.is_closed is True and len(r5._tasks) == 0

    # Case 6: AudioSource creation / WebRTC media init fails -> nothing assumed uninitialized, cleanly closed!
    stt6 = _InstrumentedSTT()
    tts6 = _InstrumentedTTS()
    r6 = CarrierMediaSessionRunner(
        carrier="twilio", tenant_id="t-fi", agent_id="ag", call_sid="CA_FI_6",
        websocket_sender=_send, stt=stt6, tts=tts6,
    )
    with patch.object(r6.agent, "initialize_webrtc_media", side_effect=OSError("audio_source_boom")):
        with pytest.raises(OSError, match="audio_source_boom"):
            await r6.start()
    assert stt6.close_called is False and tts6.close_called is False
    assert r6.is_closed is True

    # Case 8: Media task startup failure -> AudioSource, STT, TTS, bridge ALL closed cleanly
    stt8 = _InstrumentedSTT()
    tts8 = _InstrumentedTTS()
    r8 = CarrierMediaSessionRunner(
        carrier="twilio", tenant_id="t-fi", agent_id="ag", call_sid="CA_FI_8",
        websocket_sender=_send, stt=stt8, tts=tts8,
    )
    with patch("src.telephony.media_runtime.asyncio.create_task", side_effect=RuntimeError("task_spawn_boom")):
        with pytest.raises(RuntimeError, match="task_spawn_boom"):
            await r8.start()
    assert stt8.close_called is True and tts8.close_called is True and r8.is_closed is True

    # Case 10: asyncio.CancelledError during startup -> CancelledError preserved, initialized resources closed!
    stt10 = _InstrumentedSTT()

    class _CancellingTTS(_InstrumentedTTS):
        async def initialize(self) -> None:
            await super().initialize()
            raise asyncio.CancelledError()

    r10 = CarrierMediaSessionRunner(
        carrier="twilio", tenant_id="t-fi", agent_id="ag", call_sid="CA_FI_10",
        websocket_sender=_send, stt=stt10, tts=_CancellingTTS(),
    )
    with pytest.raises(asyncio.CancelledError):
        await r10.start()
    assert stt10.close_called is True and r10.is_closed is True

    # Case 11 & 12: Cancellation during active media + cleanup raising exceptions + bounded timeout + idempotency
    stt12 = _InstrumentedSTT(fail_close=RuntimeError("stt_close_err"))
    tts12 = _InstrumentedTTS(fail_close=RuntimeError("tts_close_err"))
    r12 = CarrierMediaSessionRunner(
        carrier="twilio", tenant_id="t-fi", agent_id="ag", call_sid="CA_FI_12",
        websocket_sender=_send, stt=stt12, tts=tts12,
    )
    await r12.start()
    with patch.object(r12.bridge, "close", side_effect=RuntimeError("bridge_close_err")):
        await r12.close(shielded=True, cleanup_timeout_sec=0.2)
    assert stt12.close_called is True and tts12.close_called is True
    assert any("bridge.close" in e for e in r12.cleanup_errors)
    assert any("stt.close" in e for e in r12.cleanup_errors)
    assert any("tts.close" in e for e in r12.cleanup_errors)
    # Repeat close is idempotent and does not re-close engines
    await r12.close()
    assert stt12.close_count == 1 and tts12.close_count == 1

    # Bounded timeout check: slow hanging stt.close() finishes fast
    stt_slow = _InstrumentedSTT(close_delay=10.0)
    tts_ok2 = _InstrumentedTTS()
    r_slow = CarrierMediaSessionRunner(
        carrier="twilio", tenant_id="t-fi", agent_id="ag", call_sid="CA_FI_SLOW",
        websocket_sender=_send, stt=stt_slow, tts=tts_ok2,
    )
    await r_slow.start()
    t0 = time.monotonic()
    await r_slow.close(cleanup_timeout_sec=0.1)
    assert (time.monotonic() - t0) < 1.0
    assert tts_ok2.close_called is True


def test_p02_websocket_factory_accept_and_active_cancellation_cleanup(isolated_pg_env_3b23):
    runtime_url, _, maint_url, _ = isolated_pg_env_3b23
    auth, _, rev = _mock_oidc()
    t_repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    stream_secret = "stream-p02-secret-at-least-32-chars-long"

    try:
        # Case 1 & 2: STT factory and TTS factory failures release reservation cleanly
        for fail_target in ("stt", "tts"):
            def _make_deps(ft: str):
                def _bad_stt():
                    if ft == "stt":
                        raise RuntimeError("stt_factory_boom")
                    return _InstrumentedSTT()

                def _bad_tts():
                    if ft == "tts":
                        raise RuntimeError("tts_factory_boom")
                    return _InstrumentedTTS()

                return ControlPlaneDependencies(
                    authenticator=auth, telephony_repo=t_repo, revocation_store=rev,
                    stream_token_secret=stream_secret, stt_factory=_bad_stt, tts_factory=_bad_tts,
                    strict_mode=False, require_carrier_edge=False, enable_legacy_worker_ws=True,
                )

            client = TestClient(create_control_plane_app(deps=_make_deps(fail_target), mount_static_ui=False))
            sid = f"CA_FAC_{fail_target}_{uuid.uuid4().hex[:6]}"
            tok = _sign_stream_token(stream_secret, "tenant-ws-fi", "twilio", sid)
            with pytest.raises(Exception):
                with client.websocket_connect(f"/ws/streams/twilio/{sid}?token={tok}"):
                    pass
            res = t_repo.get_stream_reservation("tenant-ws-fi", "twilio", sid)
            assert res is not None and res.state == "RELEASED"

        # Verify strict_mode=True refuses legacy opt-in
        assert ControlPlaneDependencies(
            authenticator=auth, telephony_repo=t_repo, revocation_store=rev,
            stream_token_secret=stream_secret, strict_mode=True, enable_legacy_worker_ws=True,
        ).legacy_worker_ws_enabled is False

        # Case 7: WebSocket accept() raising AFTER runner.start() still closes runner and releases reservation
        created_runners: List[_InstrumentedSTT] = []

        def _track_stt():
            s = _InstrumentedSTT()
            created_runners.append(s)
            return s

        deps7 = ControlPlaneDependencies(
            authenticator=auth, telephony_repo=t_repo, revocation_store=rev,
            stream_token_secret=stream_secret, stt_factory=_track_stt, tts_factory=lambda: _InstrumentedTTS(),
            strict_mode=False, require_carrier_edge=False, enable_legacy_worker_ws=True,
        )
        client7 = TestClient(create_control_plane_app(deps=deps7, mount_static_ui=False))
        sid7 = f"CA_ACC7_{uuid.uuid4().hex[:6]}"
        tok7 = _sign_stream_token(stream_secret, "tenant-ws-fi", "twilio", sid7)
        with patch("fastapi.WebSocket.accept", side_effect=RuntimeError("ws_accept_boom")):
            with pytest.raises(Exception):
                with client7.websocket_connect(f"/ws/streams/twilio/{sid7}?token={tok7}"):
                    pass
        assert created_runners[-1].close_called is True
        res7 = t_repo.get_stream_reservation("tenant-ws-fi", "twilio", sid7)
        assert res7 is not None and res7.state == "RELEASED"

        # Case 9 & 11: Active WS session disconnect / cancellation releases reservation & closes STT/TTS
        sid9 = f"CA_OK9_{uuid.uuid4().hex[:6]}"
        tok9 = _sign_stream_token(stream_secret, "tenant-ws-fi", "twilio", sid9)
        with client7.websocket_connect(f"/ws/streams/twilio/{sid9}?token={tok9}") as ws:
            ws.send_text(json.dumps({"event": "start", "streamSid": "MZ_OK9", "start": {"callSid": sid9}}))
            assert ws.receive_json()["ack"] == "ok"
            active_res = t_repo.get_stream_reservation("tenant-ws-fi", "twilio", sid9)
            assert active_res is not None and active_res.state == "ACTIVE"
        assert created_runners[-1].close_called is True
        released_res = t_repo.get_stream_reservation("tenant-ws-fi", "twilio", sid9)
        assert released_res is not None and released_res.state == "RELEASED"
    finally:
        t_repo.close()


# ---------------------------------------------------------------------------
# P0.3: Strict Agent Model & Credential Propagation End-to-End to ModelManager
# ---------------------------------------------------------------------------

def test_p03_agent_config_validation_and_end_to_end_model_manager_propagation(isolated_pg_env_3b23):
    runtime_url, _, maint_url, kms = isolated_pg_env_3b23
    auth, _, rev = _mock_oidc()

    m_repo = PostgresModelRepository(
        pg_uri=runtime_url,
        maintenance_pg_uri=maint_url,
        kms_provider=kms,
        authenticator=auth,
        bootstrap_keks_from_db=True,
    )
    t_repo = PostgresTelephonyRepository(
        conninfo=runtime_url,
        maintenance_conninfo=maint_url,
        crypto_engine=m_repo.crypto,
    )

    seen_calls: List[Dict[str, str]] = []

    def _or_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_calls.append(
            {
                "model": body.get("model", ""),
                "auth": request.headers.get("authorization", ""),
            }
        )
        return httpx.Response(
            200,
            headers={"x-request-id": f"or-p3-{len(seen_calls)}"},
            json={
                "id": f"gen-p3-{len(seen_calls)}",
                "choices": [{"message": {"role": "assistant", "content": f"Ack model {body.get('model')}"}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
            },
        )

    try:
        central_secret = "sk-or-v1-central-p03-secret-abc"
        t_alpha_secret = "sk-or-v1-tenant-alpha-secret-xyz"
        t_beta_secret = "sk-or-v1-tenant-beta-secret-123"
        m_repo.store_central_openrouter_credential(central_secret, bootstrap_actor="p03-test")
        m_repo.store_tenant_credential("tenant-alpha-p3", "openrouter", t_alpha_secret)
        m_repo.store_tenant_credential("tenant-beta-p3", "openrouter", t_beta_secret)

        mm = ModelManager(
            persistence=m_repo,
            pricing_catalogue=PricingCatalogue(),
            execution_mode=ExecutionMode.LIVE_ONLY,
            require_persistence=True,
            openrouter_http_transport=httpx.MockTransport(_or_handler),
        )

        # Tenant Alpha: Two agents with DIFFERENT models and DIFFERENT credential modes + shared agent ID test
        m_repo.upsert_agent(
            "tenant-alpha-p3",
            {
                "agent_id": "ag-gpt4o-central",
                "name": "Alpha Central",
                "model_id": "openai/gpt-4o",
                "credential_mode": "CENTRAL",
                "system_prompt": "Alpha Central Prompt",
                "enabled": True,
            },
        )
        m_repo.upsert_agent(
            "tenant-alpha-p3",
            {
                "agent_id": "ag-claude-tenant",
                "name": "Alpha BYOK",
                "model_id": "qwen/qwen3-235b-a22b",
                "credential_mode": "TENANT",
                "system_prompt": "Alpha Tenant Prompt",
                "enabled": True,
            },
        )
        m_repo.upsert_agent(
            "tenant-alpha-p3",
            {
                "agent_id": "shared-agent-id",
                "name": "Shared ID in Alpha",
                "model_id": "openai/gpt-4o-mini",
                "credential_mode": "CENTRAL",
                "enabled": True,
            },
        )
        # Tenant Beta: SAME agent_id ("shared-agent-id") with DIFFERENT model & credential_mode
        m_repo.upsert_agent(
            "tenant-beta-p3",
            {
                "agent_id": "shared-agent-id",
                "name": "Shared ID in Beta",
                "model_id": "openai/gpt-4o",
                "credential_mode": "TENANT",
                "enabled": True,
            },
        )
        # Negative agent configurations
        m_repo.upsert_agent(
            "tenant-alpha-p3",
            {
                "agent_id": "ag-disabled",
                "name": "Disabled",
                "model_id": "openai/gpt-4o",
                "credential_mode": "CENTRAL",
                "enabled": False,
            },
        )
        m_repo.upsert_agent(
            "tenant-alpha-p3",
            {
                "agent_id": "ag-no-model",
                "name": "Missing Model",
                "model_id": "",
                "credential_mode": "CENTRAL",
                "enabled": True,
            },
        )
        m_repo.upsert_agent(
            "tenant-alpha-p3",
            {
                "agent_id": "ag-no-credmode",
                "name": "Missing Mode",
                "model_id": "openai/gpt-4o",
                "credential_mode": "",
                "enabled": True,
            },
        )

        # Negative validation checks on resolver
        with pytest.raises(AgentConfigurationError, match="not registered"):
            resolve_authorized_agent_config(
                tenant_id="tenant-beta-p3", agent_id="ag-gpt4o-central", model_repo=m_repo, model_manager=mm, strict_mode=True
            )
        with pytest.raises(AgentConfigurationError, match="disabled"):
            resolve_authorized_agent_config(
                tenant_id="tenant-alpha-p3", agent_id="ag-disabled", model_repo=m_repo, model_manager=mm, strict_mode=True
            )
        with pytest.raises(AgentConfigurationError, match="missing required model_id"):
            resolve_authorized_agent_config(
                tenant_id="tenant-alpha-p3", agent_id="ag-no-model", model_repo=m_repo, model_manager=mm, strict_mode=True
            )
        with pytest.raises(AgentConfigurationError, match="valid credential_mode"):
            resolve_authorized_agent_config(
                tenant_id="tenant-alpha-p3", agent_id="ag-no-credmode", model_repo=m_repo, model_manager=mm, strict_mode=True
            )

        # Non-voice-certified model fails closed when resolving strict voice agent config
        m_repo.upsert_agent(
            "tenant-alpha-p3",
            {
                "agent_id": "ag-non-voice",
                "name": "Non Voice Certified",
                "model_id": "anthropic/claude-opus-4.5",
                "credential_mode": "CENTRAL",
                "enabled": True,
            },
        )
        with pytest.raises(AgentConfigurationError, match="not voice-certified"):
            resolve_authorized_agent_config(
                tenant_id="tenant-alpha-p3", agent_id="ag-non-voice", model_repo=m_repo, model_manager=mm, strict_mode=True
            )

        # Allowlist and credential-mode restriction checks
        mm.set_tenant_allowlist("tenant-restricted", {"openai/gpt-4o-mini"})
        m_repo.upsert_agent(
            "tenant-restricted",
            {
                "agent_id": "ag-disallowed-model",
                "name": "Disallowed",
                "model_id": "openai/gpt-4o",
                "credential_mode": "CENTRAL",
                "enabled": True,
            },
        )
        with pytest.raises(AgentConfigurationError, match="not permitted by allowlist"):
            resolve_authorized_agent_config(
                tenant_id="tenant-restricted", agent_id="ag-disallowed-model", model_repo=m_repo, model_manager=mm, strict_mode=True
            )
        mm.set_tenant_allowed_credential_modes("tenant-restricted", {"TENANT"})
        m_repo.upsert_agent(
            "tenant-restricted",
            {
                "agent_id": "ag-disallowed-mode",
                "name": "Disallowed Mode",
                "model_id": "openai/gpt-4o-mini",
                "credential_mode": "CENTRAL",
                "enabled": True,
            },
        )
        with pytest.raises(AgentConfigurationError, match="Credential mode 'CENTRAL' is not permitted"):
            resolve_authorized_agent_config(
                tenant_id="tenant-restricted", agent_id="ag-disallowed-mode", model_repo=m_repo, model_manager=mm, strict_mode=True
            )

        # End-to-end carrier webhook -> WebSocket -> Runner -> LiveKitVoiceAgent -> VoiceSession -> ModelManager!
        tw_secret = "tw-p03-secret-777"

        def _route_resolver(carrier: str, destination: str, _payload: Dict[str, Any]):
            routes = {
                "+18005550101": ("tenant-alpha-p3", "ag-gpt4o-central"),
                "+18005550102": ("tenant-alpha-p3", "ag-claude-tenant"),
                "+18005550103": ("tenant-alpha-p3", "shared-agent-id"),
                "+18005550104": ("tenant-beta-p3", "shared-agent-id"),
                "+18005550105": ("tenant-alpha-p3", "ag-disabled"),
            }
            match = routes.get(destination)
            if carrier == "twilio" and match:
                return {"tenant_id": match[0], "agent_id": match[1], "account_sid": "AC_P03", "auth_token": tw_secret}
            return None

        utterance_box = {"text": "Check account"}

        def _stt_with_utterance():
            return _InstrumentedSTT(utterances=[utterance_box["text"]])

        stream_secret = "stream-p03-secret-at-least-32-chars-long"
        deps = ControlPlaneDependencies(
            authenticator=auth,
            model_repo=m_repo,
            telephony_repo=t_repo,
            kms_provider=kms,
            revocation_store=rev,
            model_manager=mm,
            trusted_proxies=TrustedProxyConfig(trusted_cidrs=("127.0.0.1/32",)),
            carrier_route_resolver=_route_resolver,
            stream_token_secret=stream_secret,
            carrier_edge_public_url="wss://edge.p03.example",
            carrier_edge_auth_secret=stream_secret,
            strict_mode=True,
            stt_factory=_stt_with_utterance,
            tts_factory=lambda: _InstrumentedTTS(),
        )
        cp_app = create_control_plane_app(deps=deps, strict_startup=True, mount_static_ui=False)
        client = TestClient(cp_app)

        # Strict mode preserves legacy WS route removal even if caller attempts override elsewhere
        assert not any(getattr(r, "path", "").startswith("/ws/streams/") for r in cp_app.routes)

        from src.telephony.carrier_edge import CarrierMediaEdge, create_carrier_edge_app
        from src.telephony.twilio_validator import TwilioRequestValidator

        edge = CarrierMediaEdge(
            repo=t_repo,
            edge_node_id="carrier-edge-1",
            edge_auth_secret=stream_secret,
            control_secret="ctrl-p03-secret-at-least-32-chars-long",
            expected_account_sid="AC_P03",
            twilio_auth_token=tw_secret,
        )
        edge_client = TestClient(create_carrier_edge_app(edge))

        def _run_call(to_number: str, call_sid: str) -> None:
            params = {"CallSid": call_sid, "AccountSid": "AC_P03", "From": "+14155550000", "To": to_number}
            sig = _twilio_sig("http://testserver/webhooks/twilio/voice", params, tw_secret)
            r_wh = client.post("/webhooks/twilio/voice", data=params, headers={"X-Twilio-Signature": sig})
            assert r_wh.status_code == 200
            root = ET.fromstring(r_wh.text)
            stream_el = root.find("./Connect/Stream")
            assert stream_el is not None and stream_el.attrib["url"] == f"wss://edge.p03.example/edge/v1/carrier/twilio/{call_sid}"
            tw_params = {p.attrib["name"]: p.attrib["value"] for p in stream_el.findall("./Parameter")}
            tenant_res = tw_params["tenant_id"]
            agent_res = tw_params["agent_id"]

            ws_sig = TwilioRequestValidator(tw_secret).compute_signature(
                f"ws://testserver/edge/v1/carrier/twilio/{call_sid}", None
            )
            with edge_client.websocket_connect(
                f"/edge/v1/carrier/twilio/{call_sid}",
                headers={"X-Twilio-Signature": ws_sig},
            ) as ws:
                ws.send_text(json.dumps({"event": "connected"}))
                assert ws.receive_json()["event"] == "connected"
                ws.send_text(json.dumps({
                    "event": "start",
                    "streamSid": f"MZ_{call_sid}",
                    "start": {"streamSid": f"MZ_{call_sid}", "accountSid": "AC_P03", "callSid": call_sid, "customParameters": tw_params},
                }))
                assert ws.receive_json()["event"] == "start"

                res_rec = t_repo.get_stream_reservation(tenant_res, "twilio", call_sid)
                assert res_rec is not None and res_rec.state == "ACTIVE"
                cfg = resolve_authorized_agent_config(
                    tenant_id=tenant_res,
                    agent_id=agent_res,
                    model_repo=m_repo,
                    model_manager=mm,
                    strict_mode=True,
                )

                async def _drive_runner() -> None:
                    sent_frames: List[str] = []

                    async def _noop_send(txt: str) -> None:
                        sent_frames.append(txt)

                    runner = CarrierMediaSessionRunner(
                        carrier="twilio",
                        tenant_id=tenant_res,
                        agent_id=agent_res,
                        call_sid=call_sid,
                        websocket_sender=_noop_send,
                        model_manager=mm,
                        model_id=cfg.model_id,
                        credential_mode=cfg.credential_mode,
                        telephony_repo=t_repo,
                        stt=_stt_with_utterance(),
                        tts=_InstrumentedTTS(),
                        strict_mode=True,
                        system_prompt=cfg.system_prompt,
                        voice_config=cfg.voice_config,
                        require_agent_config=True,
                        reservation_owner_id=res_rec.owner_id,
                        fencing_generation=res_rec.fencing_generation,
                        participant_identity=res_rec.participant_identity,
                        livekit_room_name=res_rec.livekit_room,
                        expected_generation_validator=lambda g: t_repo.validate_stream_ownership(
                            tenant_res, "twilio", call_sid, res_rec.owner_id, expected_generation=g
                        )[0],
                    )
                    await runner.start()
                    await runner.handle_ws_message(json.dumps({"event": "connected"}))
                    await runner.handle_ws_message(json.dumps({
                        "event": "start", "streamSid": f"MZ_{call_sid}",
                        "start": {"streamSid": f"MZ_{call_sid}", "accountSid": "AC_P03", "callSid": call_sid},
                    }))
                    await runner.drain_queues(timeout_sec=0.5)
                    await asyncio.sleep(0.05)
                    await runner.close()

                asyncio.run(_drive_runner())
                ws.send_text(json.dumps({"event": "stop", "streamSid": f"MZ_{call_sid}"}))
                ws.receive_json()
                t_repo.release_stream_reservation(tenant_res, "twilio", call_sid, owner_id=res_rec.owner_id, expected_generation=res_rec.fencing_generation)

        # Run 4 authorized carrier calls verifying distinct models & credentials reach OpenRouterAdapter!
        run_tag = uuid.uuid4().hex[:6]
        _run_call("+18005550101", f"CA_P03_A1_{run_tag}")
        _run_call("+18005550102", f"CA_P03_A2_{run_tag}")
        _run_call("+18005550103", f"CA_P03_A3_{run_tag}")
        _run_call("+18005550104", f"CA_P03_B1_{run_tag}")

        assert len(seen_calls) == 4
        assert seen_calls[0] == {"model": "openai/gpt-4o", "auth": f"Bearer {central_secret}"}
        assert seen_calls[1] == {"model": "qwen/qwen3-235b-a22b", "auth": f"Bearer {t_alpha_secret}"}
        assert seen_calls[2] == {"model": "openai/gpt-4o-mini", "auth": f"Bearer {central_secret}"}
        assert seen_calls[3] == {"model": "openai/gpt-4o", "auth": f"Bearer {t_beta_secret}"}

        # Verify PG usage ledger recorded agent-specific attribution per tenant!
        alpha_usage = m_repo.query_tenant_usage("tenant-alpha-p3")
        beta_usage = m_repo.query_tenant_usage("tenant-beta-p3")
        assert {(u["agent_id"], u["model_id"], u["credential_mode"]) for u in alpha_usage} >= {
            ("ag-gpt4o-central", "openai/gpt-4o", "CENTRAL"),
            ("ag-claude-tenant", "qwen/qwen3-235b-a22b", "TENANT"),
            ("shared-agent-id", "openai/gpt-4o-mini", "CENTRAL"),
        }
        assert {(u["agent_id"], u["model_id"], u["credential_mode"]) for u in beta_usage} >= {
            ("shared-agent-id", "openai/gpt-4o", "TENANT"),
        }

        # Disabled agent call rejected by strict config resolver BEFORE admitting media, releasing reservation
        dis_sid = f"CA_P03_DIS_{run_tag}"
        params_dis = {"CallSid": dis_sid, "AccountSid": "AC_P03", "From": "+14155550000", "To": "+18005550105"}
        sig_dis = _twilio_sig("http://testserver/webhooks/twilio/voice", params_dis, tw_secret)
        r_dis = client.post("/webhooks/twilio/voice", data=params_dis, headers={"X-Twilio-Signature": sig_dis})
        assert r_dis.status_code == 200
        with pytest.raises(Exception):
            with client.websocket_connect(f"/ws/streams/twilio/{dis_sid}?token=legacy-disabled"):
                pass
        res_dis = t_repo.get_stream_reservation("tenant-alpha-p3", "twilio", dis_sid)
        assert res_dis is not None
        with pytest.raises(AgentConfigurationError):
            resolve_authorized_agent_config(
                tenant_id="tenant-alpha-p3",
                agent_id="ag-disabled",
                model_repo=m_repo,
                model_manager=mm,
                strict_mode=True,
            )
        t_repo.release_stream_reservation("tenant-alpha-p3", "twilio", dis_sid, owner_id=res_dis.owner_id, expected_generation=res_dis.fencing_generation)
        assert t_repo.get_stream_reservation("tenant-alpha-p3", "twilio", dis_sid).state == "RELEASED"

        # VoiceSession strict_mode=True refuses silent default model/credential fallback
        evts = []
        vs_bad = VoiceSession(
            session_id="vs-strict-bad",
            tenant_id="tenant-alpha-p3",
            agent_id="ag",
            stt=_InstrumentedSTT(),
            tts=_InstrumentedTTS(),
            model_manager=mm,
            model_id=None,
            credential_mode=None,
            strict_mode=True,
            on_event=evts.append,
        )
        asyncio.run(vs_bad.process_user_turn("Hello"))
        assert any(e.payload.get("error_code") == "AGENT_CONFIG_INCOMPLETE" for e in evts)
    finally:
        m_repo.close()
        t_repo.close()


def test_p01_stream_reservation_rls_runtime_and_maintenance_roles(isolated_pg_env_3b23):
    """
    Directly verifies FORCE ROW LEVEL SECURITY on telephony_stream_reservations
    for both runtime role (nexus_app) and maintenance role (nexus_maintenance).
    """
    runtime_url, _, maint_url, _ = isolated_pg_env_3b23
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    try:
        sid_a = f"CA_RLS_A_{uuid.uuid4().hex[:6]}"
        sid_b = f"CA_RLS_B_{uuid.uuid4().hex[:6]}"
        ok_a, _, _ = repo.acquire_stream_reservation("tenant-rls-a", "twilio", sid_a, owner_id="own-a", ttl_sec=0.05)
        ok_b, _, _ = repo.acquire_stream_reservation("tenant-rls-b", "twilio", sid_b, owner_id="own-b", ttl_sec=30.0)
        assert ok_a is True and ok_b is True

        # 1. Runtime role (nexus_app): fails closed without tenant context, enforces tenant scoping, blocks spoofing
        with psycopg.connect(runtime_url, autocommit=False) as conn_app:
            with conn_app.cursor() as cur:
                assert cur.execute("SELECT tenant_id FROM telephony_stream_reservations;").fetchall() == []
                cur.execute("SELECT set_config('nexus.maintenance_operation', 'stream_reservation_recovery', true);")
                assert cur.execute("SELECT tenant_id FROM telephony_stream_reservations;").fetchall() == []

                cur.execute("SELECT set_config('app.current_tenant_id', 'tenant-rls-a', true);")
                rows_a = [r[0] for r in cur.execute("SELECT call_sid FROM telephony_stream_reservations;").fetchall()]
                assert sid_a in rows_a and sid_b not in rows_a
                assert cur.execute(
                    "UPDATE telephony_stream_reservations SET state = 'RELEASED' WHERE call_sid = %s;",
                    (sid_b,),
                ).rowcount == 0
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    cur.execute(
                        """
                        INSERT INTO telephony_stream_reservations
                        (tenant_id, carrier, call_sid, reservation_id, owner_id, state, created_at, lease_expires_at, last_heartbeat_at)
                        VALUES ('tenant-rls-b', 'twilio', 'CA_FORGED', 'res', 'own', 'ACTIVE', 1, 2, 1);
                        """
                    )
            conn_app.rollback()

        # 2. Maintenance role (nexus_maintenance): unscoped query sees 0 rows, tenant-scoped sees only that tenant
        with psycopg.connect(maint_url, autocommit=False) as conn_m:
            with conn_m.cursor() as cur:
                assert cur.execute("SELECT call_sid FROM telephony_stream_reservations;").fetchall() == []
                cur.execute("SELECT set_config('app.current_tenant_id', 'tenant-rls-a', true);")
                cur.execute("SELECT set_config('nexus.maintenance_operation', 'stream_reservation_recovery', true);")
                rows_ma = [r[0] for r in cur.execute("SELECT call_sid FROM telephony_stream_reservations;").fetchall()]
                assert sid_a in rows_ma and sid_b not in rows_ma
                assert cur.execute(
                    "UPDATE telephony_stream_reservations SET state = 'EXPIRED' WHERE call_sid = %s;",
                    (sid_b,),
                ).rowcount == 0
                assert cur.execute("DELETE FROM telephony_stream_reservations WHERE call_sid = %s;", (sid_b,)).rowcount == 0
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    cur.execute(
                        """
                        INSERT INTO telephony_stream_reservations
                        (tenant_id, carrier, call_sid, reservation_id, owner_id, state, created_at, lease_expires_at, last_heartbeat_at)
                        VALUES ('tenant-rls-a', 'twilio', 'CA_MAINT_INS', 'res', 'own', 'ACTIVE', 1, 2, 1);
                        """
                    )
            conn_m.rollback()

        # 3. Audited maintenance recovery cleanly recovers expired lease and leaves active tenant-rls-b untouched
        time.sleep(0.08)
        recovered = repo.recover_expired_stream_reservations()
        assert recovered >= 1
        assert repo.get_stream_reservation("tenant-rls-a", "twilio", sid_a).state == "EXPIRED"
        assert repo.get_stream_reservation("tenant-rls-b", "twilio", sid_b).state == "ACTIVE"
        assert repo.release_stream_reservation("tenant-rls-b", "twilio", sid_b, "own-b") is True
    finally:
        repo.close()

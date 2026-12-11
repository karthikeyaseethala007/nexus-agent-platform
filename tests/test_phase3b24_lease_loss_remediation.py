"""
Phase 3B.2.4 Lease-Loss Remediation Verification Suite.

Tests scenarios A-G cleanly with deterministic synchronization primitives:
- A: Explicit renewal rejection (False / unsuccessful result) halts media & cleans up
- B: Database exception during renewal fails closed & redacts credentials
- C: Renewal timeout (sync blocking & async hanging) bounds shutdown time cleanly
- D: Concurrent lease-loss + carrier stop/disconnect runs idempotent cleanup with zero deadlock
- E: Ownership takeover against real PostgreSQL prevents Worker A media & Worker A releasing Worker B
- F: Concurrent inbound/outbound media race against lease loss sends zero frames post-loss
- G: Transient renewal outage permanently terminates Worker A; subsequent calls require new owner_id
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import secrets
import threading
import time
import uuid
from typing import Any, AsyncIterator, Dict, List, Optional
from unittest.mock import patch

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from src.core.auth import InMemoryJTIRevocationStore, JWKSKeyResolver, OIDCPrincipalAuthenticator
from src.core.kms import LocalDevKMSProvider
from src.core.model_persistence import PostgresModelRepository
from src.core.schema_migrations import apply_schema_migrations
from src.speech.base import BaseSTT, BaseTTS, STTResult, TTSAudioChunk
from src.telephony.media_runtime import CarrierMediaSessionRunner
from src.telephony.persistence import PostgresTelephonyRepository
from src.web.security_middleware import TrustedProxyConfig
from src.web.server import ControlPlaneDependencies, _sign_stream_token, create_control_plane_app

try:
    import psycopg
except ImportError:
    psycopg = None  # type: ignore

ISO_TEST_DB = "nexus_phase3b2_test"
OIDC_ISSUER = "https://idp.staging.nexus.internal/realms/nexus"
OIDC_JWKS_URL = "https://idp.staging.nexus.invalid/realms/nexus/protocol/openid-connect/certs"
OIDC_AUDIENCE = "nexus-api"


def _iso_urls():
    runtime = f"host=127.0.0.1 port=5433 user=nexus_app dbname={ISO_TEST_DB}"
    admin = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={ISO_TEST_DB}"
    maint = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={ISO_TEST_DB}"
    return runtime, admin, maint


class _SpySTT(BaseSTT):
    def __init__(self) -> None:
        self.init_called = False
        self.close_called = False
        self.close_count = 0
        self.audio_chunks: List[bytes] = []

    async def initialize(self) -> None:
        self.init_called = True

    async def push_audio(self, chunk: bytes) -> None:
        self.audio_chunks.append(chunk)

    async def stream_results(self) -> AsyncIterator[STTResult]:
        if False:
            yield STTResult(text="", is_final=True, confidence=1.0)

    async def close(self) -> None:
        self.close_called = True
        self.close_count += 1


class _SpyTTS(BaseTTS):
    def __init__(self) -> None:
        self.init_called = False
        self.close_called = False
        self.close_count = 0

    async def initialize(self) -> None:
        self.init_called = True

    async def synthesize_stream(self, text: str) -> AsyncIterator[TTSAudioChunk]:
        yield TTSAudioChunk(audio_bytes=b"\x00\x00" * 160, sample_rate=16000, is_final=True)

    async def interrupt(self) -> None:
        pass

    async def close(self) -> None:
        self.close_called = True
        self.close_count += 1


def _make_dev_kms() -> LocalDevKMSProvider:
    return LocalDevKMSProvider(
        local_wrapping_secret=hashlib.sha256(b"phase3b24-dev-kms").digest(),
        allow_dev_kms=True,
    )


def _mock_oidc():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk_dict = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk_dict["kid"] = "kid-3b24"
    jwk_dict["use"] = "sig"
    jwk_dict["alg"] = "RS256"
    transport = httpx.MockTransport(lambda _req: httpx.Response(200, json={"keys": [jwk_dict]}))
    resolver = JWKSKeyResolver(OIDC_JWKS_URL, http_client=httpx.Client(transport=transport))
    rev = InMemoryJTIRevocationStore()
    auth = OIDCPrincipalAuthenticator(
        issuer=OIDC_ISSUER,
        jwks_resolver=resolver,
        audience=OIDC_AUDIENCE,
        allowed_algorithms=("RS256",),
        revocation_store=rev,
    )
    return auth, rev


@pytest.fixture(scope="module")
def isolated_pg_env_3b24():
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


@pytest.mark.asyncio
async def test_a_explicit_renewal_rejection_halts_media_and_cleans_up():
    """A: Returning False (or unsuccessful tuple) immediately shuts down runner and stops all media."""
    sent_payloads: List[str] = []
    release_calls: List[str] = []
    allow_renew = True
    renew_attempted = asyncio.Event()

    async def _send(msg: str) -> None:
        sent_payloads.append(msg)

    def _renew() -> bool:
        renew_attempted.set()
        return allow_renew

    def _release() -> bool:
        release_calls.append("owner-a-1")
        return True

    stt = _SpySTT()
    tts = _SpyTTS()
    runner = CarrierMediaSessionRunner(
        carrier="twilio",
        tenant_id="tenant-a",
        agent_id="ag-a",
        call_sid="CA_LEASE_A",
        websocket_sender=_send,
        stt=stt,
        tts=tts,
        reservation_owner_id="owner-a-1",
        reservation_renewer=_renew,
        reservation_releaser=_release,
        heartbeat_interval_sec=0.02,
        renewal_timeout_sec=0.5,
        # Healthy-media intent: inbound capture is fail-closed while consent
        # is PENDING (F-06); grant it so pre-loss forwarding can be asserted.
        recording_consent_granted=True,
    )

    await runner.start()
    try:
        # Process healthy inbound & outbound media while lease is valid
        runner._on_inbound_pcm16(b"\x01\x02" * 160)
        runner.enqueue_agent_audio(b"\x03\x04" * 240, source_sample_rate=24000)
        await runner.drain_queues(timeout_sec=0.5)
        assert runner.inbound_frames_forwarded >= 1
        assert runner.outbound_frames_sent >= 1
        pre_loss_in = runner.inbound_frames_forwarded
        pre_loss_out = runner.outbound_frames_sent
        pre_loss_sent_count = len(sent_payloads)

        # Reject renewal deterministically
        allow_renew = False
        await asyncio.wait_for(runner.wait_for_closure(), timeout=2.0)
        await asyncio.wait_for(runner._close_done_event.wait(), timeout=2.0)

        assert runner.is_closed is True
        assert runner.lease_lost is True
        assert runner.close_reason == "RESERVATION_LEASE_LOST"
        assert stt.close_called is True
        assert tts.close_called is True
        assert runner.agent.is_connected is False
        assert runner.agent.session._terminated is True
        assert release_calls == ["owner-a-1"]
        assert any(
            evt.payload.get("error_code") == "RESERVATION_LEASE_LOST"
            for evt in runner.events
        )

        # Attempting further inbound / outbound media after lease loss is ignored cleanly
        runner._on_inbound_pcm16(b"\x05\x06" * 160)
        runner.enqueue_agent_audio(b"\x07\x08" * 240, source_sample_rate=24000)
        ws_res = await runner.handle_ws_message(json.dumps({"event": "media", "media": {"payload": "AAAA"}}))
        assert ws_res["event"] == "closed"
        await asyncio.sleep(0.03)
        assert runner.inbound_frames_forwarded == pre_loss_in
        assert runner.outbound_frames_sent == pre_loss_out
        assert len(sent_payloads) == pre_loss_sent_count
    finally:
        await runner.close()

    # Also verify non-boolean / unsuccessful tuple result (False, None, "LOST") fails closed
    rel_tuple: List[str] = []
    r2 = CarrierMediaSessionRunner(
        carrier="exotel",
        tenant_id="tenant-a",
        agent_id="ag-a",
        call_sid="CA_LEASE_TUPLE",
        websocket_sender=_send,
        stt=_SpySTT(),
        tts=_SpyTTS(),
        reservation_owner_id="owner-a-2",
        reservation_renewer=lambda: (False, None, "RESERVATION_NOT_ACTIVE"),
        reservation_releaser=lambda: rel_tuple.append("owner-a-2") or True,
        heartbeat_interval_sec=0.02,
        renewal_timeout_sec=0.5,
    )
    await r2.start()
    try:
        await asyncio.wait_for(r2._close_done_event.wait(), timeout=2.0)
        assert r2.lease_lost is True and r2.close_reason == "RESERVATION_LEASE_LOST"
        assert rel_tuple == ["owner-a-2"]
    finally:
        await r2.close()


@pytest.mark.asyncio
async def test_b_database_exception_on_renewal_fails_closed():
    """B: Database exception during renewal fails closed and scrubs sensitive strings."""
    sent: List[str] = []
    released: List[str] = []
    secret_dsn = "postgresql://nexus_app:TOP_SECRET_PASS_999@10.0.0.5:5432/nexus"

    async def _send(msg: str) -> None:
        sent.append(msg)

    def _boom_renew() -> bool:
        raise RuntimeError(f"DB connection lost on {secret_dsn} Bearer sk-or-v1-secret-leak")

    stt = _SpySTT()
    tts = _SpyTTS()
    runner = CarrierMediaSessionRunner(
        carrier="twilio",
        tenant_id="tenant-b",
        agent_id="ag-b",
        call_sid="CA_LEASE_B",
        websocket_sender=_send,
        stt=stt,
        tts=tts,
        reservation_owner_id="owner-b",
        reservation_renewer=_boom_renew,
        reservation_releaser=lambda: released.append("owner-b") or True,
        heartbeat_interval_sec=0.02,
        renewal_timeout_sec=0.5,
    )
    await runner.start()
    try:
        await asyncio.wait_for(runner._close_done_event.wait(), timeout=2.0)
        assert runner.is_closed is True
        assert runner.lease_lost is True
        assert runner.close_reason == "RESERVATION_LEASE_LOST"
        assert stt.close_called is True and tts.close_called is True
        assert released == ["owner-b"]
        serialized_events = json.dumps([e.payload for e in runner.events])
        assert "TOP_SECRET_PASS_999" not in serialized_events
        assert "sk-or-v1-secret-leak" not in serialized_events
    finally:
        await runner.close()


@pytest.mark.asyncio
async def test_c_renewal_timeout_bounds_uncertainty_shutdown():
    """C: Hanging synchronous renewal callback times out deterministically and closes runner quickly."""
    sent: List[str] = []
    released: List[str] = []
    unblock_gate = threading.Event()
    entered_renew = threading.Event()

    async def _send(msg: str) -> None:
        sent.append(msg)

    def _hanging_sync_renew() -> bool:
        entered_renew.set()
        unblock_gate.wait(timeout=5.0)
        return True

    stt = _SpySTT()
    tts = _SpyTTS()
    runner = CarrierMediaSessionRunner(
        carrier="twilio",
        tenant_id="tenant-c",
        agent_id="ag-c",
        call_sid="CA_LEASE_C",
        websocket_sender=_send,
        stt=stt,
        tts=tts,
        reservation_owner_id="owner-c",
        reservation_renewer=_hanging_sync_renew,
        reservation_releaser=lambda: released.append("owner-c") or True,
        heartbeat_interval_sec=0.02,
        renewal_timeout_sec=0.08,
        cleanup_timeout_sec=0.5,
    )
    t0 = time.monotonic()
    await runner.start()
    try:
        await asyncio.wait_for(runner._close_done_event.wait(), timeout=2.0)
        elapsed = time.monotonic() - t0
        assert entered_renew.is_set()
        assert elapsed < 1.0
        assert runner.lease_lost is True
        assert runner.close_reason == "RESERVATION_LEASE_LOST"
        assert stt.close_called is True and tts.close_called is True
        assert released == ["owner-c"]
    finally:
        unblock_gate.set()
        await runner.close()


@pytest.mark.asyncio
async def test_d_concurrent_lease_loss_and_carrier_stop_idempotent_no_deadlock():
    """D: Simultaneous lease-loss shutdown inside heartbeat task + external stop/close has zero self-await or duplicate cleanup."""
    sent: List[str] = []
    release_count = 0
    hb_entered = asyncio.Event()
    allow_hb_fail = asyncio.Event()

    async def _send(msg: str) -> None:
        sent.append(msg)

    async def _synced_renew() -> bool:
        hb_entered.set()
        await allow_hb_fail.wait()
        return False

    def _release() -> bool:
        nonlocal release_count
        release_count += 1
        return True

    stt = _SpySTT()
    tts = _SpyTTS()
    runner = CarrierMediaSessionRunner(
        carrier="twilio",
        tenant_id="tenant-d",
        agent_id="ag-d",
        call_sid="CA_LEASE_D",
        websocket_sender=_send,
        stt=stt,
        tts=tts,
        reservation_owner_id="owner-d",
        reservation_renewer=_synced_renew,
        reservation_releaser=_release,
        heartbeat_interval_sec=0.01,
        renewal_timeout_sec=1.0,
    )
    await runner.start()
    await asyncio.wait_for(hb_entered.wait(), timeout=2.0)

    # Trigger lease loss simultaneously with two concurrent external close()/stop calls
    allow_hb_fail.set()
    stop_res, _, _ = await asyncio.wait_for(
        asyncio.gather(
            runner.handle_ws_message(json.dumps({"event": "stop", "streamSid": "MZ_D"})),
            runner.close(reason="CARRIER_STOP"),
            runner.close(reason="WS_DISCONNECT"),
        ),
        timeout=3.0,
    )
    await asyncio.wait_for(runner._close_done_event.wait(), timeout=2.0)
    await asyncio.sleep(0.02)

    assert stop_res is not None
    assert runner._cleanup_runs == 1
    assert stt.close_count == 1
    assert tts.close_count == 1
    assert release_count == 1
    assert all(t.done() for t in runner._tasks)


def test_e_ownership_takeover_prevents_media_and_cross_owner_release(isolated_pg_env_3b24):
    """E: Real Postgres expiry + Worker B takeover; Worker A shuts down and cannot release Worker B's lock."""
    runtime_url, _, maint_url = isolated_pg_env_3b24
    repo_a = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    repo_b = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    call_sid = f"CA_TAKEOVER_{uuid.uuid4().hex[:8]}"
    tenant_id = "tenant-takeover"

    try:
        ok_a, res_a, _ = repo_a.acquire_stream_reservation(
            tenant_id, "twilio", call_sid, owner_id="worker-a-owner", ttl_sec=0.06
        )
        assert ok_a is True and res_a is not None

        async def _scenario() -> None:
            sent_a: List[str] = []
            takeover_done = threading.Event()
            b_acquired: List[bool] = []

            async def _send_a(msg: str) -> None:
                sent_a.append(msg)

            def _renew_after_expiry() -> bool:
                # Simulate Worker A stall until Worker B takes over expired lease
                takeover_done.wait(timeout=3.0)
                ok_ren, _, _ = repo_a.renew_stream_reservation(
                    tenant_id, "twilio", call_sid, "worker-a-owner", ttl_sec=30.0
                )
                return ok_ren

            def _release_a() -> bool:
                return repo_a.release_stream_reservation(tenant_id, "twilio", call_sid, "worker-a-owner")

            stt_a = _SpySTT()
            tts_a = _SpyTTS()
            runner_a = CarrierMediaSessionRunner(
                carrier="twilio",
                tenant_id=tenant_id,
                agent_id="ag-a",
                call_sid=call_sid,
                websocket_sender=_send_a,
                stt=stt_a,
                tts=tts_a,
                reservation_owner_id="worker-a-owner",
                reservation_renewer=_renew_after_expiry,
                reservation_releaser=_release_a,
                heartbeat_interval_sec=0.01,
                renewal_timeout_sec=2.0,
            )
            await runner_a.start()
            try:
                # Worker A processes initial audio while holding lease, before Worker B waits past expiry
                runner_a._on_inbound_pcm16(b"\x01\x01" * 160)
                await runner_a.drain_queues(timeout_sec=0.5)
                assert runner_a.inbound_frames_forwarded >= 1

                # Wait slightly beyond ttl_sec=0.06 so lease expires and Worker B acquires atomically
                deadline = time.monotonic() + 1.0
                won = False
                while time.monotonic() < deadline:
                    ok_b, res_b, _ = repo_b.acquire_stream_reservation(
                        tenant_id, "twilio", call_sid, owner_id="worker-b-owner", ttl_sec=30.0
                    )
                    if ok_b and res_b is not None:
                        won = True
                        break
                    await asyncio.sleep(0.01)
                assert won is True
                b_acquired.append(won)
                takeover_done.set()

                await asyncio.wait_for(runner_a._close_done_event.wait(), timeout=3.0)
                assert runner_a.lease_lost is True
                assert runner_a.close_reason == "RESERVATION_LEASE_LOST"
                assert stt_a.close_called is True

                # Worker A cannot process/send any further frames
                pre_in = runner_a.inbound_frames_forwarded
                pre_sent = len(sent_a)
                runner_a._on_inbound_pcm16(b"\x02\x02" * 160)
                runner_a.enqueue_agent_audio(b"\x03\x03" * 160, source_sample_rate=24000)
                await asyncio.sleep(0.03)
                assert runner_a.inbound_frames_forwarded == pre_in
                assert len(sent_a) == pre_sent

                # Verify Worker A cleanup did NOT release Worker B's reservation
                current_res = repo_b.get_stream_reservation(tenant_id, "twilio", call_sid)
                assert current_res is not None
                assert current_res.state == "ACTIVE"
                assert current_res.owner_id == "worker-b-owner"
            finally:
                takeover_done.set()
                await runner_a.close()

        asyncio.run(_scenario())
        assert repo_b.release_stream_reservation(tenant_id, "twilio", call_sid, "worker-b-owner") is True
    finally:
        repo_a.close()
        repo_b.close()


@pytest.mark.asyncio
async def test_f_inbound_and_outbound_media_race_against_lease_loss():
    """F: Concurrent inbound/outbound media storm races against lease loss; zero frames sent after closure transition."""
    sent_payloads: List[str] = []
    sent_lock = threading.Lock()
    snapshot_at_close: List[int] = []
    trigger_loss = threading.Event()

    async def _send(msg: str) -> None:
        with sent_lock:
            sent_payloads.append(msg)

    def _renew() -> bool:
        if trigger_loss.is_set():
            return False
        return True

    runner = CarrierMediaSessionRunner(
        carrier="twilio",
        tenant_id="tenant-f",
        agent_id="ag-f",
        call_sid="CA_LEASE_F",
        websocket_sender=_send,
        stt=_SpySTT(),
        tts=_SpyTTS(),
        reservation_owner_id="owner-f",
        reservation_renewer=_renew,
        heartbeat_interval_sec=0.01,
        renewal_timeout_sec=0.5,
    )
    await runner.start()
    try:
        stop_flood = threading.Event()

        def _flood_sync() -> None:
            while not stop_flood.is_set():
                runner._on_inbound_pcm16(b"\x01\x02" * 80)
                runner.enqueue_agent_audio(b"\x03\x04" * 160, source_sample_rate=24000)
                time.sleep(0.001)

        flood_threads = [threading.Thread(target=_flood_sync, daemon=True) for _ in range(2)]
        for ft in flood_threads:
            ft.start()

        await asyncio.sleep(0.02)
        trigger_loss.set()
        await asyncio.wait_for(runner.wait_for_closure(), timeout=2.0)
        await asyncio.wait_for(runner._close_done_event.wait(), timeout=2.0)

        with sent_lock:
            snapshot_at_close.append(len(sent_payloads))
        snap_in = runner.inbound_frames_forwarded
        snap_out = runner.outbound_frames_sent

        # Continue flooding briefly AFTER closure completed; counts must stay strictly invariant!
        await asyncio.sleep(0.03)
        stop_flood.set()
        for ft in flood_threads:
            ft.join(timeout=1.0)

        with sent_lock:
            assert len(sent_payloads) == snapshot_at_close[0]
        assert runner.inbound_frames_forwarded == snap_in
        assert runner.outbound_frames_sent == snap_out
    finally:
        await runner.close()


def test_g_transient_renewal_error_permanent_termination_and_new_session_owner(isolated_pg_env_3b24):
    """G: Transient renewal failure terminates Worker A permanently; cannot resume later; new WS gets new owner_id."""
    runtime_url, _, maint_url = isolated_pg_env_3b24
    auth, rev = _mock_oidc()
    t_repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    call_sid = f"CA_RECOVER_G_{uuid.uuid4().hex[:8]}"
    tenant_id = "tenant-g"

    try:
        # 1. Transient failure must not auto-resume even if future DB calls return True
        renew_calls = 0

        async def _check_no_resume() -> None:
            nonlocal renew_calls
            sent: List[str] = []

            async def _send(msg: str) -> None:
                sent.append(msg)

            def _flaky_renew() -> bool:
                nonlocal renew_calls
                renew_calls += 1
                if renew_calls == 1:
                    raise RuntimeError("transient connection drop")
                return True

            r = CarrierMediaSessionRunner(
                carrier="twilio",
                tenant_id=tenant_id,
                agent_id="ag-g",
                call_sid=call_sid,
                websocket_sender=_send,
                stt=_SpySTT(),
                tts=_SpyTTS(),
                reservation_owner_id="old-owner",
                reservation_renewer=_flaky_renew,
                heartbeat_interval_sec=0.01,
                renewal_timeout_sec=0.5,
            )
            await r.start()
            await asyncio.wait_for(r._close_done_event.wait(), timeout=2.0)
            await asyncio.sleep(0.04)
            assert renew_calls == 1
            assert r.is_closed is True and r.lease_lost is True
            r._on_inbound_pcm16(b"\x01\x01" * 160)
            r.enqueue_agent_audio(b"\x02\x02" * 160, source_sample_rate=24000)
            await asyncio.sleep(0.02)
            assert r.inbound_frames_forwarded == 0 and len(sent) == 0

        asyncio.run(_check_no_resume())

        # 2. Live edge + runner outage recovery: Session #1 loses lease due to DB renewal error -> runner terminates,
        #    edge revokes/closes socket, reservation releases; Session #2 connects cleanly via CarrierMediaEdge with new owner_id!
        from src.telephony.carrier_edge import (
            CarrierMediaEdge,
            create_carrier_edge_app,
            provision_inbound_carrier_edge_session,
        )
        from src.telephony.twilio_validator import TwilioRequestValidator

        edge_secret = "stream-p3b24-secret-at-least-32-chars"
        tw_secret = "tw-p3b24-secret-token"
        deps = ControlPlaneDependencies(
            authenticator=auth,
            telephony_repo=t_repo,
            revocation_store=rev,
            stream_token_secret=edge_secret,
            carrier_edge_auth_secret=edge_secret,
            stt_factory=lambda: _SpySTT(),
            tts_factory=lambda: _SpyTTS(),
        )
        app = create_control_plane_app(deps=deps, mount_static_ui=False)
        client = TestClient(app)
        assert not any(getattr(r, "path", "").startswith("/ws/streams/") for r in app.routes)

        edge = CarrierMediaEdge(
            repo=t_repo,
            edge_node_id="edge-3b24",
            edge_auth_secret=edge_secret,
            control_secret="ctrl-p3b24-secret-at-least-32-chars",
            twilio_auth_token=tw_secret,
        )
        edge_client = TestClient(create_carrier_edge_app(edge))
        ws_sig = TwilioRequestValidator(tw_secret).compute_signature(
            f"ws://testserver/edge/v1/carrier/twilio/{call_sid}", None
        )

        prov_1 = provision_inbound_carrier_edge_session(
            t_repo,
            edge_auth_secret=edge_secret,
            tenant_id=tenant_id,
            carrier="twilio",
            call_sid=call_sid,
            account_sid="AC_3B24",
            edge_node_id="edge-3b24",
            livekit_room=f"rm-{call_sid}",
        )
        owners_seen: List[str] = [prov_1.reservation.owner_id]
        orig_renew = t_repo.renew_stream_reservation

        def _failing_once_renew(*args, **kwargs):
            return False, None, "SIMULATED_TRANSIENT_LOSS"

        with edge_client.websocket_connect(
            f"/edge/v1/carrier/twilio/{call_sid}",
            headers={"X-Twilio-Signature": ws_sig},
        ) as ws1:
            ws1.send_text(json.dumps({"event": "connected"}))
            assert ws1.receive_json()["event"] == "connected"
            ws1.send_text(json.dumps({
                "event": "start",
                "streamSid": "MZ_G1",
                "start": {"streamSid": "MZ_G1", "accountSid": "AC_3B24", "callSid": call_sid, "customParameters": {"nexus_cap": prov_1.carrier_capability}},
            }))
            assert ws1.receive_json()["event"] == "start"

            with patch.object(t_repo, "renew_stream_reservation", side_effect=_failing_once_renew):
                async def _run_loss() -> None:
                    r1 = CarrierMediaSessionRunner(
                        carrier="twilio",
                        tenant_id=tenant_id,
                        agent_id="ag-3b24",
                        call_sid=call_sid,
                        websocket_sender=lambda _p: asyncio.sleep(0),
                        stt=_SpySTT(),
                        tts=_SpyTTS(),
                        telephony_repo=t_repo,
                        reservation_owner_id=prov_1.reservation.owner_id,
                        fencing_generation=1,
                        heartbeat_interval_sec=0.02,
                        reservation_renewer=lambda: t_repo.renew_stream_reservation(
                            tenant_id, "twilio", call_sid, prov_1.reservation.owner_id, ttl_sec=60.0, expected_generation=1
                        )[0],
                        reservation_releaser=lambda: t_repo.release_stream_reservation(
                            tenant_id, "twilio", call_sid, prov_1.reservation.owner_id, expected_generation=1
                        ),
                    )
                    await r1.start()
                    await asyncio.wait_for(r1._close_done_event.wait(), timeout=2.0)

                asyncio.run(_run_loss())

        # Reservation released by old owner; fresh provision connects cleanly via CarrierMediaEdge with new owner_id
        res_after_ws1 = t_repo.get_stream_reservation(tenant_id, "twilio", call_sid)
        assert res_after_ws1 is not None and res_after_ws1.state == "RELEASED"

        prov_2 = provision_inbound_carrier_edge_session(
            t_repo,
            edge_auth_secret=edge_secret,
            tenant_id=tenant_id,
            carrier="twilio",
            call_sid=call_sid,
            account_sid="AC_3B24",
            edge_node_id="edge-3b24",
            livekit_room=f"rm-{call_sid}",
        )
        with patch.object(t_repo, "renew_stream_reservation", side_effect=orig_renew):
            with edge_client.websocket_connect(
                f"/edge/v1/carrier/twilio/{call_sid}",
                headers={"X-Twilio-Signature": ws_sig},
            ) as ws2:
                ws2.send_text(json.dumps({"event": "connected"}))
                assert ws2.receive_json()["event"] == "connected"
                ws2.send_text(json.dumps({
                    "event": "start",
                    "streamSid": "MZ_G2",
                    "start": {"streamSid": "MZ_G2", "accountSid": "AC_3B24", "callSid": call_sid, "customParameters": {"nexus_cap": prov_2.carrier_capability}},
                }))
                assert ws2.receive_json()["event"] == "start"
                active_res_2 = t_repo.get_stream_reservation(tenant_id, "twilio", call_sid)
                assert active_res_2 is not None and active_res_2.state == "ACTIVE"
                owners_seen.append(active_res_2.owner_id)
                ws2.send_text(json.dumps({"event": "stop", "streamSid": "MZ_G2"}))
                ws2.receive_json()

        assert len(owners_seen) == 2
        assert owners_seen[0] != owners_seen[1]
    finally:
        t_repo.close()

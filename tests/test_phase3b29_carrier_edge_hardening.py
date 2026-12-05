"""
Phase 3B.2.9 Local Carrier Edge Hardening Verification Suite.

Tests cleanly and deterministically (using local simulators and isolated PG):
- Finding 1 (§5): Atomic carrier egress & revocation ordering (`ACTIVE -> REVOKING -> SENDS_DRAINED -> SOCKET_CLOSED -> REVOKED`),
  old `loop.create_task` race demonstration, barrier-driven in-flight draining, error/cancellation/timeout propagation,
  concurrent revoke serialization, and zero untracked tasks.
- Finding 2 (§6-§10): Carrier-native WebSocket auth state machine (`CONNECTED_UNAUTHENTICATED -> START_RECEIVED -> AUTHENTICATED -> MEDIA_ADMITTED`),
  Twilio `X-Twilio-Signature` handshake + trusted-proxy WSS URL reconstruction + `start.customParameters` capability,
  and Exotel `connected -> start.custom_parameters` capability + pre-auth timeouts/replays/redaction.
- Finding 4 (§11-§12): Fail-closed strict-mode and CarrierMediaEdge enforcement disabling legacy
  `/ws/streams/twilio/{call_sid}` and `/ws/streams/exotel/{call_sid}` routes by default and on invalid/contradictory config.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
from pathlib import Path
import sys
import threading
import time
from typing import Any, Dict, List, Optional
import uuid

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
import httpx
import jwt
import psycopg
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
VOICE_AGENT_ROOT = REPO_ROOT / "poc" / "voice-agent"
if str(VOICE_AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(VOICE_AGENT_ROOT))

from src.core.auth import InMemoryJTIRevocationStore, JWKSKeyResolver, OIDCPrincipalAuthenticator
from src.core.schema_migrations import apply_schema_migrations
from src.telephony.carrier_edge import (
    CarrierAuthState,
    CarrierEgressGate,
    CarrierMediaEdge,
    EdgeEgressState,
    create_carrier_edge_app,
    mint_carrier_capability_token,
    record_and_mint_carrier_capability,
)
from src.telephony.persistence import PostgresTelephonyRepository
from src.telephony.twilio_validator import TwilioRequestValidator
from src.web.security_middleware import TrustedProxyConfig
from src.web.server import (
    ControlPlaneDependencies,
    _sign_stream_token,
    create_control_plane_app,
    resolve_legacy_worker_ws_policy,
)

ISO_TEST_DB = "nexus_phase3b2_test"
EDGE_AUTH_SECRET = "edge-3b29-auth-hmac-secret-at-least-32-chars"
EDGE_CTRL_SECRET = "edge-3b29-ctrl-hmac-secret-at-least-32-chars"
TWILIO_AUTH_TOKEN = "tw-3b29-official-auth-secret-token"
METRICS_3B29_PATH = Path(
    # Allow test runner or artifact collection override
    str(Path(__file__).resolve().parent.parent / ".pytest_cache" / "phase_3b29_metrics.json")
)


def _iso_urls():
    return (
        f"host=127.0.0.1 port=5433 user=nexus_app dbname={ISO_TEST_DB}",
        f"host=127.0.0.1 port=5433 user=nexus_admin dbname={ISO_TEST_DB}",
        f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={ISO_TEST_DB}",
    )


def _tw_sig(url: str, auth_token: str = TWILIO_AUTH_TOKEN) -> str:
    return TwilioRequestValidator(auth_token).compute_signature(url, None)


@pytest.fixture(scope="module")
def isolated_pg_3b29():
    runtime_url, admin_url, maint_url = _iso_urls()
    try:
        with psycopg.connect(admin_url, connect_timeout=2) as conn:
            conn.execute("SELECT 1;")
    except Exception as exc:
        pytest.skip(f"Isolated PostgreSQL unavailable: {exc}")
    apply_schema_migrations(admin_url)
    yield runtime_url, admin_url, maint_url


# ---------------------------------------------------------------------------
# Finding 1 (§5): Atomic Carrier Egress Gate & Deterministic Concurrency Tests
# ---------------------------------------------------------------------------

def test_3b29_f1_reproduces_old_untracked_task_race_vs_atomic_carrier_egress_gate():
    """
    Reproduces the pre-3B.2.9 untracked `loop.create_task(_carrier_send)` race where socket close
    races with a pending send task, and proves `CarrierEgressGate` closes it atomically.
    """
    async def _run() -> None:
        # 1. Demonstrate old broken pattern: check -> loop.create_task() -> immediate close leaves dangling/raced send
        old_revoked = False
        old_socket_closed = False
        old_sent_after_close: List[str] = []
        send_started = asyncio.Event()
        allow_finish = asyncio.Event()

        async def _old_sender(txt: str) -> None:
            send_started.set()
            await allow_finish.wait()
            if not old_revoked:
                old_sent_after_close.append(txt)

        loop = asyncio.get_running_loop()
        # Simulate check passing right before revocation flips, then scheduling without awaiting drain
        if not old_revoked:
            t_old = loop.create_task(_old_sender("stale-payload"))
        await asyncio.sleep(0)  # started but blocked before transport completion
        old_revoked = True
        old_socket_closed = True  # Old code closed WS without waiting for t_old to drain!
        assert old_socket_closed is True and not t_old.done()  # Socket closed while send still in-flight!
        allow_finish.set()
        await t_old

        # 2. Hardened Phase 3B.2.9 CarrierEgressGate: socket CANNOT close until in-flight sends drain
        events: List[str] = []
        gate_send_entered = asyncio.Event()
        gate_release = asyncio.Event()
        socket_closed_flag = False

        async def _hardened_raw_send(payload: str) -> None:
            events.append(f"send_start:{payload}")
            gate_send_entered.set()
            await gate_release.wait()
            events.append(f"send_end:{payload}")

        async def _close_socket() -> None:
            nonlocal socket_closed_flag
            socket_closed_flag = True
            events.append("socket_closed")

        gate = CarrierEgressGate(carrier="twilio", raw_sender=_hardened_raw_send, send_timeout_sec=5.0, drain_timeout_sec=2.0)
        send_task = asyncio.create_task(gate.send_text("frame-1"))
        await gate_send_entered.wait()
        assert gate.in_flight_count == 1

        # Begin revocation while frame-1 is blocked at barrier
        revoke_task = asyncio.create_task(gate.revoke_and_drain(close_fn=_close_socket, reason="TEST_REVOKE"))
        await asyncio.sleep(0.02)

        # Immediately: state is REVOKING, new sends MUST reject, socket MUST still be open!
        assert gate.state == EdgeEgressState.REVOKING
        assert socket_closed_flag is False
        rejected_mid_drain = await gate.send_text("frame-2-during-revoke")
        assert rejected_mid_drain.rejected_before_dispatch is True
        assert gate.schedule_tracked_send("frame-3-callback", loop=loop) is None

        # Release send barrier -> drain completes -> ONLY THEN socket closes -> REVOKED!
        gate_release.set()
        r_send1 = await send_task
        report = await revoke_task
        assert r_send1.completed is True and r_send1.completed_after_fence is True
        assert report.closed_confirmed is True and report.clean_drain is True
        assert report.in_flight_at_fence == 1
        assert report.states_observed == ("ACTIVE", "REVOKING", "SENDS_DRAINED", "SOCKET_CLOSED", "REVOKED")
        assert events == ["send_start:frame-1", "send_end:frame-1", "socket_closed"]

        # New sends after REVOKED are rejected & repeated revoke is idempotent
        post_rej = await gate.send_text("frame-post-revoke")
        assert post_rej.rejected_before_dispatch is True
        assert gate.schedule_tracked_send("frame-post-cb", loop=loop) is None
        rep2 = await gate.revoke_and_drain(close_fn=_close_socket)
        assert rep2 == report and events.count("socket_closed") == 1

    asyncio.run(_run())


def test_3b29_f1_concurrent_sends_exceptions_cancellation_timeout_and_concurrent_revokes():
    """
    Tests §5 requirements:
    - Multiple concurrent sends all tracked and drained before close.
    - Sender exception fails `clean_drain=False` and records error (not discarded!).
    - Drain timeout fails `clean_drain=False` and `drain_timed_out=True` before closing socket.
    - Task cancellation during send handled cleanly.
    - Concurrent revoke calls serialize cleanly without deadlock.
    """
    async def _run() -> None:
        # A. 5 concurrent sends + 3 concurrent revoke calls
        entered = 0
        all_entered = asyncio.Event()
        release = asyncio.Event()
        close_calls = 0

        async def _multi_send(payload: str) -> None:
            nonlocal entered
            entered += 1
            if entered == 5:
                all_entered.set()
            await release.wait()

        async def _close_multi() -> None:
            nonlocal close_calls
            close_calls += 1

        gate_m = CarrierEgressGate(carrier="exotel", raw_sender=_multi_send, send_timeout_sec=5.0, drain_timeout_sec=2.0)
        sends = [asyncio.create_task(gate_m.send_text(f"m-{i}")) for i in range(5)]
        await all_entered.wait()
        assert gate_m.in_flight_count == 5

        revokes = [asyncio.create_task(gate_m.revoke_and_drain(close_fn=_close_multi)) for _ in range(3)]
        await asyncio.sleep(0.02)
        assert close_calls == 0  # Socket still open until all 5 drain!
        release.set()

        send_results = await asyncio.gather(*sends)
        rev_reports = await asyncio.gather(*revokes)
        assert all(r.completed for r in send_results)
        assert close_calls == 1
        assert all(r.closed_confirmed and r.clean_drain for r in rev_reports)
        assert gate_m.in_flight_count == 0

        # B. Sender exception must propagate into report (`clean_drain=False`)
        err_entered = asyncio.Event()
        err_release = asyncio.Event()

        async def _boom_send(_p: str) -> None:
            err_entered.set()
            await err_release.wait()
            raise RuntimeError("broken carrier write")

        closed_b = False
        async def _close_b() -> None:
            nonlocal closed_b
            closed_b = True

        gate_b = CarrierEgressGate(carrier="twilio", raw_sender=_boom_send, send_timeout_sec=2.0, drain_timeout_sec=2.0)
        t_boom = asyncio.create_task(gate_b.send_text("bad"))
        await err_entered.wait()
        t_rev_b = asyncio.create_task(gate_b.revoke_and_drain(close_fn=_close_b))
        await asyncio.sleep(0.01)
        err_release.set()
        res_boom = await t_boom
        rep_boom = await t_rev_b
        assert res_boom.failed is True and "RuntimeError" in (res_boom.reason or "")
        assert closed_b is True
        assert rep_boom.clean_drain is False and any("RuntimeError" in e for e in rep_boom.drain_errors)
        assert gate_b.in_flight_count == 0

        # C. Drain timeout fails `clean_drain=False` & `drain_timed_out=True` and still closes socket
        never_finish = asyncio.Event()
        hung_entered = asyncio.Event()
        async def _hung_send(_p: str) -> None:
            hung_entered.set()
            await never_finish.wait()

        closed_t = False
        async def _close_t() -> None:
            nonlocal closed_t
            closed_t = True

        gate_t = CarrierEgressGate(carrier="twilio", raw_sender=_hung_send, send_timeout_sec=5.0, drain_timeout_sec=0.05)
        t_hung = asyncio.create_task(gate_t.send_text("hang"))
        await hung_entered.wait()
        rep_to = await gate_t.revoke_and_drain(close_fn=_close_t)
        res_hung = await t_hung
        assert res_hung.cancelled is True or res_hung.failed is True
        assert rep_to.drain_timed_out is True and rep_to.clean_drain is False
        assert closed_t is True and rep_to.closed_confirmed is True
        assert gate_t.in_flight_count == 0

        # D. External cancellation during send handled cleanly
        c_entered = asyncio.Event()
        async def _cancel_send(_p: str) -> None:
            c_entered.set()
            await asyncio.sleep(5.0)
        gate_c = CarrierEgressGate(carrier="exotel", raw_sender=_cancel_send)
        tc = asyncio.create_task(gate_c.send_text("c"))
        await c_entered.wait()
        tc.cancel()
        with pytest.raises(asyncio.CancelledError):
            await tc
        assert gate_c.in_flight_count == 0

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Finding 2 (§10): Twilio & Exotel Carrier-Native Auth Simulator Tests
# ---------------------------------------------------------------------------

def test_3b29_f2_twilio_carrier_native_auth_simulator(isolated_pg_3b29, caplog):
    """
    [SIMULATOR TEST — NOT LIVE CARRIER QUALIFICATION]
    Exercises all §10 Twilio authentication & protocol cases against `CarrierMediaEdge`.
    """
    runtime_url, _, maint_url = isolated_pg_3b29
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=4)
    # Trusted proxy strictly allows 127.0.0.1/32 (not Starlette `testclient` unless configured)
    edge = CarrierMediaEdge(
        repo=repo,
        edge_node_id="edge-tw-3b29",
        edge_auth_secret=EDGE_AUTH_SECRET,
        control_secret=EDGE_CTRL_SECRET,
        expected_account_sid="AC_3B29",
        twilio_auth_token=TWILIO_AUTH_TOKEN,
        trusted_proxies=TrustedProxyConfig(trusted_cidrs=("127.0.0.1/32",)),
        pre_auth_timeout_sec=0.35,
    )
    app = create_carrier_edge_app(edge)
    client = TestClient(app)
    tenant = "tenant-3b29-tw"

    def _prep_call(call_sid: str, *, ttl_cap: float = 30.0) -> str:
        ok, _, _ = repo.acquire_stream_reservation(t_id := tenant, "twilio", call_sid, owner_id="w-tw-1", ttl_sec=30.0, isolate_rooms=True)
        assert ok
        esid = f"es-{uuid.uuid4().hex[:8]}"
        ok_e, _, _ = repo.acquire_edge_session(t_id, "twilio", call_sid, edge_session_id=esid, edge_node_id="edge-tw-3b29", owner_worker_id="w-tw-1", fencing_generation=1)
        assert ok_e
        cap, _ = record_and_mint_carrier_capability(
            repo, secret=EDGE_AUTH_SECRET, tenant_id=t_id, carrier="twilio", call_sid=call_sid,
            account_sid="AC_3B29", fencing_generation=1, edge_session_id=esid, worker_id="w-tw-1",
            expected_stream_sid=f"MZ_{call_sid}", ttl_sec=ttl_cap,
        )
        return cap

    try:
        caplog.set_level(logging.INFO)
        # 1. Valid signed handshake + valid start capability -> authenticates & admits media
        sid_ok = f"CA_OK_{uuid.uuid4().hex[:6]}"
        cap_ok = _prep_call(sid_ok)
        url_ok = f"ws://testserver/edge/v1/carrier/twilio/{sid_ok}"
        with client.websocket_connect(f"/edge/v1/carrier/twilio/{sid_ok}", headers={"X-Twilio-Signature": _tw_sig(url_ok)}) as ws:
            ws.send_text(json.dumps({"event": "connected"}))
            assert ws.receive_json()["event"] == "connected"
            ws.send_text(json.dumps({
                "event": "start",
                "streamSid": f"MZ_{sid_ok}",
                "start": {"streamSid": f"MZ_{sid_ok}", "accountSid": "AC_3B29", "callSid": sid_ok, "customParameters": {"nexus_cap": cap_ok}},
            }))
            assert ws.receive_json()["event"] == "start"
            # Duplicate start MUST be rejected!
            ws.send_text(json.dumps({"event": "media", "streamSid": f"MZ_{sid_ok}", "media": {"payload": base64.b64encode(b"\xff" * 80).decode()}}))
            assert ws.receive_json()["ack"] == "ok"
            ws.send_text(json.dumps({"event": "start", "streamSid": f"MZ_{sid_ok}", "start": {"streamSid": f"MZ_{sid_ok}", "accountSid": "AC_3B29", "callSid": sid_ok}}))
            dup = ws.receive_json()
            assert dup["error"] == "DUPLICATE_START_REJECTED"

        # 2. Replayed capability MUST fail closed even with a freshly signed Twilio handshake!
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/twilio/{sid_ok}", headers={"X-Twilio-Signature": _tw_sig(url_ok)}) as ws_rep:
                ws_rep.send_text(json.dumps({"event": "connected"})); ws_rep.receive_json()
                ws_rep.send_text(json.dumps({
                    "event": "start", "streamSid": f"MZ_{sid_ok}",
                    "start": {"streamSid": f"MZ_{sid_ok}", "accountSid": "AC_3B29", "callSid": sid_ok, "customParameters": {"nexus_cap": cap_ok}},
                }))
                ws_rep.receive_json()

        # 3. Missing signature & Invalid signature rejected BEFORE accept
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/twilio/{sid_ok}"):
                pass
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/twilio/{sid_ok}", headers={"X-Twilio-Signature": "deadbeefsig"}):
                pass

        # 4. Untrusted proxy forwarded headers ignored (spoofed X-Forwarded-Proto/Host signature rejected!)
        spoofed_sig = _tw_sig(f"wss://evil.example/edge/v1/carrier/twilio/{sid_ok}")
        with pytest.raises(Exception):
            with client.websocket_connect(
                f"/edge/v1/carrier/twilio/{sid_ok}",
                headers={"X-Twilio-Signature": spoofed_sig, "X-Forwarded-Proto": "wss", "X-Forwarded-Host": "evil.example"},
            ):
                pass

        # 5. Wrong account / call / stream binding + altered capability + missing capability + query string cap
        sid_b = f"CA_BAD_{uuid.uuid4().hex[:6]}"
        cap_b = _prep_call(sid_b)
        url_b = f"ws://testserver/edge/v1/carrier/twilio/{sid_b}"

        # 5a. Query-string capability rejected even with valid signature
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/twilio/{sid_b}?token={cap_b}", headers={"X-Twilio-Signature": _tw_sig(f"{url_b}?token={cap_b}")}):
                pass
        # 5b. Wrong accountSid in start
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/twilio/{sid_b}", headers={"X-Twilio-Signature": _tw_sig(url_b)}) as ws:
                ws.send_text(json.dumps({"event": "connected"})); ws.receive_json()
                ws.send_text(json.dumps({"event": "start", "streamSid": f"MZ_{sid_b}", "start": {"streamSid": f"MZ_{sid_b}", "accountSid": "AC_WRONG", "callSid": sid_b, "customParameters": {"nexus_cap": cap_b}}}))
                ws.receive_json()
        # 5c. Wrong streamSid in start
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/twilio/{sid_b}", headers={"X-Twilio-Signature": _tw_sig(url_b)}) as ws:
                ws.send_text(json.dumps({"event": "connected"})); ws.receive_json()
                ws.send_text(json.dumps({"event": "start", "streamSid": "MZ_WRONG", "start": {"streamSid": "MZ_WRONG", "accountSid": "AC_3B29", "callSid": sid_b, "customParameters": {"nexus_cap": cap_b}}}))
                ws.receive_json()
        # 5d. Missing / altered capability
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/twilio/{sid_b}", headers={"X-Twilio-Signature": _tw_sig(url_b)}) as ws:
                ws.send_text(json.dumps({"event": "connected"})); ws.receive_json()
                ws.send_text(json.dumps({"event": "start", "streamSid": f"MZ_{sid_b}", "start": {"streamSid": f"MZ_{sid_b}", "accountSid": "AC_3B29", "callSid": sid_b, "customParameters": {"nexus_cap": cap_b[:-4] + "ZZZZ"}}}))
                ws.receive_json()

        # 6. Media before start/authentication rejected + Pre-start timeout closes connection
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/twilio/{sid_b}", headers={"X-Twilio-Signature": _tw_sig(url_b)}) as ws:
                ws.send_text(json.dumps({"event": "media", "media": {"payload": base64.b64encode(b"\xff" * 40).decode()}}))
                ws.receive_json()

        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/twilio/{sid_b}", headers={"X-Twilio-Signature": _tw_sig(url_b)}) as ws:
                time.sleep(0.45)  # Exceeds 0.35s pre_auth_timeout_sec
                ws.receive_json()

        # 7. Expired capability rejected
        sid_exp = f"CA_EXP_{uuid.uuid4().hex[:6]}"
        cap_exp = _prep_call(sid_exp, ttl_cap=1.0)
        time.sleep(1.15)
        url_exp = f"ws://testserver/edge/v1/carrier/twilio/{sid_exp}"
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/twilio/{sid_exp}", headers={"X-Twilio-Signature": _tw_sig(url_exp)}) as ws:
                ws.send_text(json.dumps({"event": "connected"})); ws.receive_json()
                ws.send_text(json.dumps({"event": "start", "streamSid": f"MZ_{sid_exp}", "start": {"streamSid": f"MZ_{sid_exp}", "accountSid": "AC_3B29", "callSid": sid_exp, "customParameters": {"nexus_cap": cap_exp}}}))
                ws.receive_json()

        # 8. Secret & PII redaction check across logs and audit table
        all_logs = "\n".join(r.getMessage() for r in caplog.records)
        assert TWILIO_AUTH_TOKEN not in all_logs
        assert cap_ok not in all_logs
        audits_str = json.dumps(repo.get_edge_audit_events(tenant, "twilio", sid_ok))
        assert cap_ok not in audits_str and TWILIO_AUTH_TOKEN not in audits_str
    finally:
        repo.close()


def test_3b29_f2_exotel_carrier_native_auth_simulator(isolated_pg_3b29, caplog):
    """
    [SIMULATOR TEST — NOT LIVE CARRIER QUALIFICATION]
    Exercises all §10 Exotel authentication cases (`connected -> start.custom_parameters.nexus_cap`),
    verifying no undocumented Exotel WebSocket headers or signatures are required/invented.
    """
    runtime_url, _, maint_url = isolated_pg_3b29
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=4)
    edge = CarrierMediaEdge(
        repo=repo,
        edge_node_id="edge-ex-3b29",
        edge_auth_secret=EDGE_AUTH_SECRET,
        control_secret=EDGE_CTRL_SECRET,
        expected_account_sid="EX_ACC_1",
        pre_auth_timeout_sec=0.35,
    )
    app = create_carrier_edge_app(edge)
    client = TestClient(app)
    tenant = "tenant-3b29-ex"

    def _prep_ex(call_sid: str, *, ttl_cap: float = 30.0) -> str:
        ok, _, _ = repo.acquire_stream_reservation(tenant, "exotel", call_sid, owner_id="w-ex-1", ttl_sec=30.0, isolate_rooms=True)
        assert ok
        esid = f"esx-{uuid.uuid4().hex[:8]}"
        ok_e, _, _ = repo.acquire_edge_session(tenant, "exotel", call_sid, edge_session_id=esid, edge_node_id="edge-ex-3b29", owner_worker_id="w-ex-1", fencing_generation=1)
        assert ok_e
        cap, _ = record_and_mint_carrier_capability(
            repo, secret=EDGE_AUTH_SECRET, tenant_id=tenant, carrier="exotel", call_sid=call_sid,
            account_sid="EX_ACC_1", fencing_generation=1, edge_session_id=esid, worker_id="w-ex-1", ttl_sec=ttl_cap,
        )
        assert len(cap) < 256  # Fits comfortably within Exotel 256-char custom parameter guidance
        return cap

    try:
        caplog.set_level(logging.INFO)
        # 1. Valid Exotel Voicebot sequence (`connected` -> `start.custom_parameters.nexus_cap`) WITHOUT custom HTTP headers
        sid_ok = f"EXO_OK_{uuid.uuid4().hex[:6]}"
        cap_ok = _prep_ex(sid_ok)
        with client.websocket_connect(f"/edge/v1/carrier/exotel/{sid_ok}") as ws:
            ws.send_text(json.dumps({"event": "connected"}))
            assert ws.receive_json()["event"] == "connected"
            ws.send_text(json.dumps({
                "event": "start",
                "start": {"call_sid": sid_ok, "account_sid": "EX_ACC_1", "custom_parameters": {"nexus_cap": cap_ok}},
            }))
            assert ws.receive_json()["event"] == "start"
            ws.send_text(json.dumps({"event": "media", "media": {"payload": base64.b64encode(b"\x10\x00" * 160).decode()}}))
            assert ws.receive_json()["ack"] == "ok"
            # Duplicate start rejected
            ws.send_text(json.dumps({"event": "start", "start": {"call_sid": sid_ok}}))
            assert ws.receive_json()["error"] == "DUPLICATE_START_REJECTED"

        # 2. Replay of consumed Exotel capability fails closed
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/exotel/{sid_ok}") as ws:
                ws.send_text(json.dumps({"event": "connected"})); ws.receive_json()
                ws.send_text(json.dumps({"event": "start", "start": {"call_sid": sid_ok, "account_sid": "EX_ACC_1", "custom_parameters": {"nexus_cap": cap_ok}}}))
                ws.receive_json()

        # 3. Missing, invalid, query-string, wrong call/account, media-before-start, unexpected-event-before-start, disconnect-before-auth, timeout
        sid_bad = f"EXO_BAD_{uuid.uuid4().hex[:6]}"
        cap_bad = _prep_ex(sid_bad)
        # Query-string capability prohibited
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/exotel/{sid_bad}?token={cap_bad}"):
                pass
        # Missing capability -> generic close reason without tenant/call enumeration
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/exotel/{sid_bad}") as ws:
                ws.send_text(json.dumps({"event": "connected"})); ws.receive_json()
                ws.send_text(json.dumps({"event": "start", "start": {"call_sid": sid_bad, "account_sid": "EX_ACC_1", "custom_parameters": {}}}))
                ws.receive_json()
        # Wrong account_sid
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/exotel/{sid_bad}") as ws:
                ws.send_text(json.dumps({"event": "connected"})); ws.receive_json()
                ws.send_text(json.dumps({"event": "start", "start": {"call_sid": sid_bad, "account_sid": "EX_EVIL", "custom_parameters": {"nexus_cap": cap_bad}}}))
                ws.receive_json()
        # Media before start -> rejected
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/exotel/{sid_bad}") as ws:
                ws.send_text(json.dumps({"event": "media", "media": {"payload": base64.b64encode(b"\x10\x00" * 40).decode()}}))
                ws.receive_json()
        # Unexpected event (`dtmf`) after `connected` before `start` -> rejected
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/exotel/{sid_bad}") as ws:
                ws.send_text(json.dumps({"event": "connected"})); ws.receive_json()
                ws.send_text(json.dumps({"event": "dtmf", "digit": "1"}))
                ws.receive_json()
        # Pre-start timeout
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/exotel/{sid_bad}") as ws:
                ws.send_text(json.dumps({"event": "connected"})); ws.receive_json()
                time.sleep(0.45)
                ws.receive_json()
        # Disconnect before auth leaves edge cleanly unused so valid auth right afterward STILL succeeds!
        with client.websocket_connect(f"/edge/v1/carrier/exotel/{sid_bad}") as ws_dc:
            ws_dc.send_text(json.dumps({"event": "connected"})); ws_dc.receive_json()
        assert len(edge._sessions_by_id) == 0
        with client.websocket_connect(f"/edge/v1/carrier/exotel/{sid_bad}") as ws_after_dc:
            ws_after_dc.send_text(json.dumps({"event": "connected"})); ws_after_dc.receive_json()
            ws_after_dc.send_text(json.dumps({"event": "start", "start": {"call_sid": sid_bad, "account_sid": "EX_ACC_1", "custom_parameters": {"nexus_cap": cap_bad}}}))
            assert ws_after_dc.receive_json()["event"] == "start"

        # Expired capability rejected
        sid_exp = f"EXO_EXP_{uuid.uuid4().hex[:6]}"
        cap_exp = _prep_ex(sid_exp, ttl_cap=1.0)
        time.sleep(1.15)
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/exotel/{sid_exp}") as ws:
                ws.send_text(json.dumps({"event": "connected"})); ws.receive_json()
                ws.send_text(json.dumps({"event": "start", "start": {"call_sid": sid_exp, "account_sid": "EX_ACC_1", "custom_parameters": {"nexus_cap": cap_exp}}}))
                ws.receive_json()

        # Secret & PII redaction
        all_logs = "\n".join(r.getMessage() for r in caplog.records)
        assert cap_ok not in all_logs
        audits_str = json.dumps(repo.get_edge_audit_events(tenant, "exotel", sid_ok))
        assert cap_ok not in audits_str
    finally:
        repo.close()


# ---------------------------------------------------------------------------
# Finding 4 (§12): Strict-Mode & Edge Enforcement Legacy Route Gating Tests
# ---------------------------------------------------------------------------

def test_3b29_f4_legacy_worker_ws_gating(monkeypatch, isolated_pg_3b29):
    """
    Tests §12 route table AND live WebSocket client behavior across:
    - Safe default configuration (disabled!)
    - Strict mode (disabled even with contradictory opt-in!)
    - Edge enforcement enabled (disabled even with contradictory opt-in!)
    - Invalid/contradictory env values (fail closed!)
    - Explicit development-only opt-in (enabled ONLY when strict_mode=False & edge=False)
    """
    runtime_url, _, maint_url = isolated_pg_3b29
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=2)
    secret = "legacy-ws-gating-secret-32chars-long"
    auth = OIDCPrincipalAuthenticator(
        issuer="https://idp.test",
        jwks_resolver=JWKSKeyResolver("https://idp.test/jwks", http_client=httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"keys": []})))),
        audience="nexus-api",
        allowed_algorithms=("RS256",),
        revocation_store=InMemoryJTIRevocationStore(),
    )

    def _route_paths(app) -> set[str]:
        return {getattr(r, "path", "") for r in app.routes}

    def _assert_legacy_rejected(deps: ControlPlaneDependencies, tag: str) -> None:
        app = create_control_plane_app(deps=deps, mount_static_ui=False)
        paths = _route_paths(app)
        assert "/ws/streams/twilio/{call_sid}" not in paths
        assert "/ws/streams/exotel/{call_sid}" not in paths
        c = TestClient(app)
        for carrier in ("twilio", "exotel"):
            sid = f"CA_LEGACY_{tag}_{carrier}"
            tok = _sign_stream_token(secret, "t-leg", carrier, sid)
            with pytest.raises(Exception):
                with c.websocket_connect(f"/ws/streams/{carrier}/{sid}?token={tok}"):
                    pass
            # Must NEVER create a reservation or worker session!
            assert repo.get_stream_reservation("t-leg", carrier, sid) is None

    try:
        # 1. Missing env / default config -> disabled!
        monkeypatch.delenv("NEXUS_ENABLE_LEGACY_WORKER_WS", raising=False)
        monkeypatch.delenv("NEXUS_REQUIRE_CARRIER_EDGE", raising=False)
        d_def = ControlPlaneDependencies(authenticator=auth, telephony_repo=repo, stream_token_secret=secret)
        assert d_def.legacy_worker_ws_enabled is False
        _assert_legacy_rejected(d_def, "default")

        # 2. Strict mode (even with enable_legacy_worker_ws=True contradictory opt-in!) -> disabled!
        d_strict = ControlPlaneDependencies(
            authenticator=auth, telephony_repo=repo, stream_token_secret=secret,
            strict_mode=True, enable_legacy_worker_ws=True,
        )
        assert d_strict.legacy_worker_ws_enabled is False
        _assert_legacy_rejected(d_strict, "strict")

        # 3. CarrierMediaEdge enforcement enabled (even with enable_legacy_worker_ws=True) -> disabled!
        d_edge = ControlPlaneDependencies(
            authenticator=auth, telephony_repo=repo, stream_token_secret=secret,
            strict_mode=False, require_carrier_edge=True, enable_legacy_worker_ws=True,
        )
        assert d_edge.legacy_worker_ws_enabled is False
        _assert_legacy_rejected(d_edge, "edge_arg")

        # 4. Invalid env strings -> fail closed!
        monkeypatch.setenv("NEXUS_ENABLE_LEGACY_WORKER_WS", "yes_enable")
        assert resolve_legacy_worker_ws_policy(strict_mode=False)[0] is False
        monkeypatch.setenv("NEXUS_ENABLE_LEGACY_WORKER_WS", "true")
        monkeypatch.setenv("NEXUS_REQUIRE_CARRIER_EDGE", "bogus_invalid")
        assert resolve_legacy_worker_ws_policy(strict_mode=False)[0] is False
        monkeypatch.setenv("NEXUS_REQUIRE_CARRIER_EDGE", "true")
        monkeypatch.setenv("NEXUS_ENV", "development")
        d_env_edge = ControlPlaneDependencies(authenticator=auth, telephony_repo=repo, stream_token_secret=secret, strict_mode=False)
        assert d_env_edge.legacy_worker_ws_enabled is False
        _assert_legacy_rejected(d_env_edge, "env_edge")

        # 5. Explicit development-only opt-in ONLY when strict_mode=False and edge enforcement=False
        monkeypatch.delenv("NEXUS_REQUIRE_CARRIER_EDGE", raising=False)
        monkeypatch.setenv("NEXUS_ENABLE_LEGACY_WORKER_WS", "true")
        monkeypatch.setenv("NEXUS_ENV", "development")
        d_dev = ControlPlaneDependencies(
            authenticator=auth, telephony_repo=repo, stream_token_secret=secret,
            strict_mode=False, require_carrier_edge=False, enable_legacy_worker_ws=True,
        )
        assert d_dev.legacy_worker_ws_enabled is True
        app_dev = create_control_plane_app(deps=d_dev, mount_static_ui=False)
        assert "/ws/streams/twilio/{call_sid}" in _route_paths(app_dev)
        assert "/ws/streams/exotel/{call_sid}" in _route_paths(app_dev)
    finally:
        repo.close()

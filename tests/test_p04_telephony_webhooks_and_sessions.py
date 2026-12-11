"""Phase 3B.2 P0.4 verification tests: Telephony webhooks, WebSocket cleanup, Cartesia headers, bounded bridges, and VoiceSession."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock
import xml.etree.ElementTree as ET

import httpx
import pytest
import zoneinfo
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]
VOICE_AGENT_ROOT = REPO_ROOT / "poc" / "voice-agent"
if str(VOICE_AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(VOICE_AGENT_ROOT))

from src.core.auth import PrincipalAuthenticator
from src.core.kms import LocalDevKMSProvider
from src.core.model_manager import ExecutionMode, ModelManager, ProviderType
from src.core.security import VoiceSecurityValidator
from src.core.session import VoiceSession
from src.speech.cartesia_tts import CartesiaTTS
from src.telephony.base import CallDirection, CallStatus, ExotelCredentials, OutboundCallRequest, TwilioCredentials
from src.telephony.carrier_edge import CarrierAuthState, CarrierMediaEdge, create_carrier_edge_app
from src.telephony.exotel_adapter import ExotelAdapter
from src.telephony.livekit_bridge import TwilioMediaStreamBridge
from src.telephony.persistence import PostgresTelephonyRepository
from src.telephony.twilio_adapter import TwilioAdapter
from src.telephony.twilio_validator import TwilioRequestValidator
from src.web.security_middleware import TrustedProxyConfig
from src.web.server import ControlPlaneDependencies, create_control_plane_app


def _twilio_sig(url: str, params: Dict[str, Any], auth_token: str) -> str:
    data = url
    for k in sorted(params.keys()):
        data += f"{k}{params[k]}"
    return base64.b64encode(
        hmac.new(auth_token.encode("utf-8"), data.encode("utf-8"), hashlib.sha1).digest()
    ).decode("utf-8")


@pytest.fixture()
def isolated_telephony_pg(monkeypatch):
    import os
    from src.core.db_config import (
        RuntimeDatabaseIdentityError,
        assert_isolated_test_db_url,
        assert_scratch_db_marker_on_connection,
        psycopg,
    )
    from src.core.schema_migrations import apply_schema_migrations

    if psycopg is None:
        pytest.skip("psycopg not installed")
    if os.environ.get("NEXUS_ALLOW_DESTRUCTIVE_TEST_DB") != "1":
        pytest.skip("NEXUS_ALLOW_DESTRUCTIVE_TEST_DB=1 required for isolated scratch PostgreSQL tests")

    raw_test_url = (os.environ.get("NEXUS_DB_TEST_URL") or "").strip()
    raw_maint_url = (os.environ.get("NEXUS_DB_TEST_MAINT_URL") or "").strip()
    if not raw_test_url or not raw_maint_url:
        pytest.skip("NEXUS_DB_TEST_URL and NEXUS_DB_TEST_MAINT_URL not configured (no default URL fallback)")

    try:
        run_url = assert_isolated_test_db_url(raw_test_url, label="NEXUS_DB_TEST_URL")
        assert_isolated_test_db_url(raw_maint_url, label="NEXUS_DB_TEST_MAINT_URL")
        with psycopg.connect(run_url, autocommit=True) as conn:
            assert_scratch_db_marker_on_connection(conn)
        raw_admin_url = (os.environ.get("NEXUS_DB_TEST_ADMIN_URL") or "").strip()
        if raw_admin_url:
            admin_url = assert_isolated_test_db_url(raw_admin_url, label="NEXUS_DB_TEST_ADMIN_URL")
            with psycopg.connect(admin_url, autocommit=True) as aconn:
                assert_scratch_db_marker_on_connection(aconn)
            apply_schema_migrations(admin_url)
    except RuntimeDatabaseIdentityError as exc:
        pytest.skip(f"Isolated scratch PostgreSQL guard rejected target: {exc}")
    kms = LocalDevKMSProvider(root_keys_by_version={"dev-kms-v1": b"k" * 32})
    wrapped_kek = kms.wrap_kek(b"M" * 32, kms.default_key_id)
    repo = PostgresTelephonyRepository(
        conninfo=run_url,
        wrapped_master_kek=wrapped_kek,
        kms_provider=kms,
    )
    previous = VoiceSecurityValidator.get_durable_telephony_repo()
    VoiceSecurityValidator.set_durable_telephony_repo(repo)
    try:
        yield repo
    finally:
        VoiceSecurityValidator.set_durable_telephony_repo(previous)


# ---------------------------------------------------------------------------
# 1. Signature Before Replay Mutation & Missing Tenant Fail Closed
# ---------------------------------------------------------------------------

def test_forged_twilio_signature_does_not_burn_valid_replay_window():
    VoiceSecurityValidator.set_durable_telephony_repo(None)
    auth_token = "tw-secret-p04-123456"
    url = "https://voice.nexus.example/webhooks/twilio/voice"
    payload = {"CallSid": "CA_p04_001", "From": "+14155550101", "To": "+18005550199"}
    valid_sig = _twilio_sig(url, payload, auth_token)

    # Attacker sends a forged signature matching length or invalid value first
    forged_ok = VoiceSecurityValidator.validate_twilio_signature(
        url=url,
        post_data=payload,
        signature="forged_sig_should_fail",
        auth_token=auth_token,
        tenant_id="tenant-p04-a",
    )
    assert forged_ok is False

    # Missing tenant_id must fail closed
    assert VoiceSecurityValidator.validate_twilio_signature(
        url=url,
        post_data=payload,
        signature=valid_sig,
        auth_token=auth_token,
        tenant_id=None,
    ) is False

    # Genuine carrier delivery immediately afterwards succeeds cleanly
    assert VoiceSecurityValidator.validate_twilio_signature(
        url=url,
        post_data=payload,
        signature=valid_sig,
        auth_token=auth_token,
        tenant_id="tenant-p04-a",
    ) is True

    # Exact duplicate replay after verified delivery is blocked
    assert VoiceSecurityValidator.validate_twilio_signature(
        url=url,
        post_data=payload,
        signature=valid_sig,
        auth_token=auth_token,
        tenant_id="tenant-p04-a",
    ) is False


def test_exotel_distinct_lifecycle_events_allowed_identical_replay_rejected():
    VoiceSecurityValidator.set_durable_telephony_repo(None)
    adapter = ExotelAdapter(api_token="exo-tok-p04-secret")
    headers = {"Authorization": "Bearer exo-tok-p04-secret"}

    p1 = {"CallSid": "exo_p04_777", "Status": "in-progress", "DialWhomNumber": "080111222"}
    p2 = {"CallSid": "exo_p04_777", "Status": "completed", "DialWhomNumber": "080111222"}

    assert adapter.validate_incoming_webhook("https://voice.nexus.example/webhooks/exotel/status", headers, p1, tenant_id="tenant-exo") is True
    # Distinct event status for same CallSid succeeds
    assert adapter.validate_incoming_webhook("https://voice.nexus.example/webhooks/exotel/status", headers, p2, tenant_id="tenant-exo") is True
    # Identical replay of p2 is blocked
    assert adapter.validate_incoming_webhook("https://voice.nexus.example/webhooks/exotel/status", headers, p2, tenant_id="tenant-exo") is False


# ---------------------------------------------------------------------------
# 2. ASGI Carrier Webhooks + Proxy Spoofing Defense + WebSocket Cleanup
# ---------------------------------------------------------------------------

def test_asgi_twilio_and_exotel_webhooks_and_websocket_cleanup():
    VoiceSecurityValidator.set_durable_telephony_repo(None)
    tw_secret = "tw-asgi-token-9999"
    exo_secret = "exo-asgi-token-8888"

    def route_resolver(carrier: str, destination: str, payload: Dict[str, Any]):
        if carrier == "twilio" and destination == "+18005550199":
            return {
                "tenant_id": "tenant-acme",
                "agent_id": "agent-support",
                "account_sid": "AC_TEST_123",
                "auth_token": tw_secret,
                "caller_id": "+18005550199",
            }
        if carrier == "exotel" and destination == "08045678900":
            return {
                "tenant_id": "tenant-bharat",
                "agent_id": "agent-hindi",
                "account_sid": "EXO_TEST_456",
                "auth_token": exo_secret,
                "api_key": "exo_key",
                "caller_id": "08045678900",
            }
        return None

    # Allow 127.0.0.1/32 or testclient? TestClient peer_ip is "testclient" (not IP), so configure empty trusted CIDR first to verify untrusted proxy ignored
    edge_secret = "ws-stream-hmac-secret-001"
    deps = ControlPlaneDependencies(
        authenticator=PrincipalAuthenticator(signing_key="test-jwt-secret-1234567890abcdef"),
        trusted_proxies=TrustedProxyConfig(trusted_cidrs=("127.0.0.1/32",)),
        carrier_route_resolver=route_resolver,
        stream_token_secret=edge_secret,
        carrier_edge_public_url="wss://edge.nexus.example",
        carrier_edge_auth_secret=edge_secret,
    )
    app = create_control_plane_app(deps=deps, mount_static_ui=False)
    client = TestClient(app)

    # 1. Spoofed X-Forwarded-Host from untrusted peer ("testclient") does NOT poison external URL
    tw_params = {
        "CallSid": "CA_ASGI_101",
        "AccountSid": "AC_TEST_123",
        "From": "+14155550123",
        "To": "+18005550199",
        "CustomTenantOverride": "tenant-victim",  # ignored by server
    }
    attacker_sig = _twilio_sig("https://attacker.evil/webhooks/twilio/voice", tw_params, tw_secret)
    spoof_resp = client.post(
        "/webhooks/twilio/voice",
        data=tw_params,
        headers={
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "attacker.evil",
            "X-Twilio-Signature": attacker_sig,
        },
    )
    assert spoof_resp.status_code == 403

    # 2. Valid Twilio webhook emits TwiML pointing to CarrierMediaEdge (no query token!) + <Parameter name="nexus_cap">
    valid_tw_sig = _twilio_sig("http://testserver/webhooks/twilio/voice", tw_params, tw_secret)
    tw_ok = client.post(
        "/webhooks/twilio/voice",
        data=tw_params,
        headers={"X-Twilio-Signature": valid_tw_sig},
    )
    assert tw_ok.status_code == 200
    assert "application/xml" in tw_ok.headers["content-type"]
    root = ET.fromstring(tw_ok.text)
    stream_el = root.find("./Connect/Stream")
    assert stream_el is not None
    assert stream_el.attrib["url"] == "wss://edge.nexus.example/edge/v1/carrier/twilio/CA_ASGI_101"
    assert "?" not in stream_el.attrib["url"]
    tw_cap_params = {p.attrib["name"]: p.attrib["value"] for p in stream_el.findall("./Parameter")}
    assert "nexus_cap" in tw_cap_params

    # Legacy worker route remains unmounted by default
    with pytest.raises(Exception):
        with client.websocket_connect("/ws/streams/twilio/CA_ASGI_101?token=bad.tok.1.2"):
            pass

    # 3. CarrierMediaEdge rejects invalid signatures/capabilities and admits valid carrier handshake + cap
    edge = CarrierMediaEdge(
        repo=app.state._dev_telephony_repo,
        edge_node_id="carrier-edge-1",
        edge_auth_secret=edge_secret,
        control_secret="p04-edge-ctrl-secret-32-chars-ok!",
        expected_account_sid="AC_TEST_123",
        twilio_auth_token=tw_secret,
    )
    edge_client = TestClient(create_carrier_edge_app(edge))
    with pytest.raises(Exception):
        with edge_client.websocket_connect("/edge/v1/carrier/twilio/CA_ASGI_101"):
            pass

    ws_sig = TwilioRequestValidator(tw_secret).compute_signature("ws://testserver/edge/v1/carrier/twilio/CA_ASGI_101", None)
    with edge_client.websocket_connect(
        "/edge/v1/carrier/twilio/CA_ASGI_101",
        headers={"X-Twilio-Signature": ws_sig},
    ) as ws:
        ws.send_text(json.dumps({"event": "connected"}))
        assert ws.receive_json()["event"] == "connected"
        ws.send_text(json.dumps({
            "event": "start",
            "streamSid": "MZ_1",
            "start": {"streamSid": "MZ_1", "accountSid": "AC_TEST_123", "callSid": "CA_ASGI_101", "customParameters": tw_cap_params},
        }))
        ack_start = ws.receive_json()
        assert ack_start["ack"] == "ok"

        mulaw_chunk = base64.b64encode(b"\xff\x7f" * 80).decode("ascii")
        ws.send_text(json.dumps({"event": "media", "streamSid": "MZ_1", "media": {"payload": mulaw_chunk}}))
        ack_media = ws.receive_json()
        assert ack_media["ack"] == "ok"

        ws.send_text(json.dumps({"event": "stop", "streamSid": "MZ_1"}))
        ack_stop = ws.receive_json()
        assert ack_stop["event"] == "stop"

    # After disconnect/stop, active edge sessions MUST be empty & replay must fail closed
    assert len(edge._sessions_by_id) == 0
    with pytest.raises(Exception):
        with edge_client.websocket_connect(
            "/edge/v1/carrier/twilio/CA_ASGI_101",
            headers={"X-Twilio-Signature": ws_sig},
        ) as ws_rep:
            ws_rep.send_text(json.dumps({"event": "connected"})); ws_rep.receive_json()
            ws_rep.send_text(json.dumps({
                "event": "start",
                "streamSid": "MZ_1",
                "start": {"streamSid": "MZ_1", "accountSid": "AC_TEST_123", "callSid": "CA_ASGI_101", "customParameters": tw_cap_params},
            }))
            ws_rep.receive_json()

    # 4. Exotel default webhook fails closed (documented lack of queryless parameter delivery)
    exo_params = {"CallSid": "exo_asgi_202", "CallFrom": "+919876500001", "DialWhomNumber": "08045678900"}
    exo_fail = client.post(
        "/webhooks/exotel/voice",
        data=exo_params,
        headers={"Authorization": f"Bearer {exo_secret}"},
    )
    assert exo_fail.status_code == 501
    assert exo_fail.json()["detail"]["error_code"] == "ERR_EXOTEL_QUERYLESS_CAPABILITY_UNSUPPORTED"

    # Explicit non-strict dev compat opt-in only works when strict_mode=False and require_carrier_edge=False
    assert ControlPlaneDependencies(
        authenticator=PrincipalAuthenticator(signing_key="test-jwt-secret-1234567890abcdef"),
        strict_mode=True,
        enable_legacy_worker_ws=True,
        stream_token_secret=edge_secret,
    ).legacy_worker_ws_enabled is False
    dev_deps = ControlPlaneDependencies(
        authenticator=PrincipalAuthenticator(signing_key="test-jwt-secret-1234567890abcdef"),
        trusted_proxies=TrustedProxyConfig(trusted_cidrs=("127.0.0.1/32",)),
        carrier_route_resolver=route_resolver,
        stream_token_secret=edge_secret,
        strict_mode=False,
        require_carrier_edge=False,
        enable_legacy_worker_ws=True,
    )
    dev_app = create_control_plane_app(deps=dev_deps, mount_static_ui=False)
    dev_client = TestClient(dev_app)
    exo_params_dev = {"CallSid": "exo_asgi_dev_203", "CallFrom": "+919876500001", "DialWhomNumber": "08045678900"}
    exo_ok = dev_client.post(
        "/webhooks/exotel/voice",
        data=exo_params_dev,
        headers={"Authorization": f"Bearer {exo_secret}"},
    )
    assert exo_ok.status_code == 200
    exo_body = exo_ok.json()
    assert exo_body["tenant_id"] == "tenant-bharat"
    assert "?" not in exo_body["url"]
    from src.web.server import _sign_stream_token

    exo_token = _sign_stream_token(edge_secret, "tenant-bharat", "exotel", "exo_asgi_dev_203")
    with dev_client.websocket_connect(
        "/ws/streams/exotel/exo_asgi_dev_203",
        headers={"Authorization": f"Bearer {exo_token}"},
    ) as ws:
        assert len(dev_app.state.active_streams) == 1
        ws.send_text(json.dumps({"event": "start", "callSid": "exo_asgi_dev_203"}))
        # D.6.3: the legacy handler plays disclosure audio (pre-start egress)
        # before it reads/acks the carrier start message, so media frames may
        # precede the start ack. Drain until the ack, requiring the ack event.
        ack_payload = None
        for _ in range(50):
            frame = ws.receive_json()
            if isinstance(frame, dict) and frame.get("ack") == "ok":
                ack_payload = frame
                break
        assert ack_payload is not None and ack_payload.get("event") == "start"
    assert len(dev_app.state.active_streams) == 0


# ---------------------------------------------------------------------------
# 3. Cartesia Header Auth (No API Key in Query Params)
# ---------------------------------------------------------------------------

def test_cartesia_tts_uses_headers_not_url_query():
    tts = CartesiaTTS(api_key="sk_cartesia_secret_123")
    url = tts.build_ws_url()
    headers = tts.build_ws_headers()
    assert "api_key" not in url
    assert "sk_cartesia" not in url
    assert url.startswith("wss://")
    assert headers["X-API-Key"] == "sk_cartesia_secret_123"
    assert "Cartesia-Version" in headers


# ---------------------------------------------------------------------------
# 4. Bounded Bridge Queues (No Unbounded Memory Growth)
# ---------------------------------------------------------------------------

def test_twilio_bridge_drops_oldest_when_queue_saturated():
    bridge = TwilioMediaStreamBridge(
        stream_sid="MZ_q_test",
        call_sid="CA_q_test",
        tenant_id="tenant-q",
        agent_id="agent-q",
        max_queue_frames=3,
    )
    try:
        for i in range(7):
            bridge.process_inbound_mulaw(bytes([i, i + 1]) * 16)
            bridge.format_outbound_agent_audio(bytes([i, i + 2]) * 32)
        assert bridge.inbound_dropped_frames == 4
        assert bridge.outbound_dropped_frames == 4
        assert len(bridge._inbound_queue) == 3
        assert len(bridge._outbound_queue) == 3
    finally:
        bridge.close()


# ---------------------------------------------------------------------------
# 5. Exotel Fail-Closed Call Details & Unified HTTP / Opt-Out Compliance
# ---------------------------------------------------------------------------

def test_exotel_verify_call_details_fails_closed_without_transport():
    adapter = ExotelAdapter(api_key="k", api_token="t", account_sid="acc", emulator_mode=False)
    ok, err = adapter.verify_call_details_api("exo_real_looking_sid_12345")
    assert ok is False
    assert "failing closed" in (err or "").lower()


def test_exotel_and_twilio_outbound_http_dispatch_and_durable_opt_out(isolated_telephony_pg):
    repo = isolated_telephony_pg
    tenant_id = "tenant-optout-p04"
    repo.record_outbound_opt_out(tenant_id, "+14155550999", reason="DNC_STOP_DTMF")

    calls_seen: List[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls_seen.append(str(req.url))
        if "twilio.com" in str(req.url):
            return httpx.Response(201, json={"sid": "CA_HTTP_DISPATCH_1", "status": "queued"})
        return httpx.Response(200, json={"Call": {"Sid": "exo_http_dispatch_1", "Status": "queued"}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    tw = TwilioAdapter(http_client=client, telephony_repo=repo)
    exo = ExotelAdapter(http_client=client, telephony_repo=repo)

    la_day = datetime(2026, 11, 25, 14, 0, tzinfo=zoneinfo.ZoneInfo("America/Los_Angeles"))
    in_day = datetime(2026, 11, 25, 14, 0, tzinfo=zoneinfo.ZoneInfo("Asia/Kolkata"))

    # Opted-out number MUST fail compliance before dispatching HTTP
    blocked = tw.dispatch_outbound_call_http(
        OutboundCallRequest(
            idempotency_key="idem-optout-1",
            tenant_id=tenant_id,
            agent_id="agent-1",
            from_number="+18005550100",
            to_number="+14155550999",
        ),
        credentials=TwilioCredentials("AC123", "tok123", "+18005550100"),
        reference_dt=la_day,
    )
    assert blocked.success is False
    assert "OPTED_OUT" in (blocked.error_message or "").upper()
    assert len(calls_seen) == 0

    # Clean number dispatches over HTTP transport
    ok_tw = tw.dispatch_outbound_call_http(
        OutboundCallRequest(
            idempotency_key="idem-tw-ok-1",
            tenant_id=tenant_id,
            agent_id="agent-1",
            from_number="+18005550100",
            to_number="+14155550188",
        ),
        credentials=TwilioCredentials("AC123", "tok123", "+18005550100"),
        reference_dt=la_day,
    )
    assert ok_tw.success is True
    assert ok_tw.call_sid == "CA_HTTP_DISPATCH_1"

    ok_exo = exo.dispatch_outbound_call_http(
        OutboundCallRequest(
            idempotency_key="idem-exo-ok-1",
            tenant_id=tenant_id,
            agent_id="agent-1",
            from_number="08045678900",
            to_number="+919876500099",
            dlt_template_id="DLT_SUPPORT_01",
        ),
        credentials=ExotelCredentials("EXO123", "key1", "tok1", "08045678900"),
        reference_dt=in_day,
    )
    assert ok_exo.success is True
    assert ok_exo.call_sid == "exo_http_dispatch_1"
    assert len(calls_seen) == 2


# ---------------------------------------------------------------------------
# 6. VoiceSession -> ModelManager + Postgres History & Consent Revocation
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_voice_session_model_manager_routing_and_consent_revocation(isolated_telephony_pg):
    repo = isolated_telephony_pg
    tenant_id = "tenant-session-p04"
    call_sid = "CA_SESSION_P04_1"
    from src.core.events import VoiceEventType
    from src.core.model_manager import (
        ChatRequest,
        ChatResponse,
        MockProviderAdapter,
        ModelLifecycle,
        ModelMetadata,
        ModelPricing,
    )
    from src.telephony.base import CallSessionInfo

    repo.save_call_session(
        CallSessionInfo(
            call_sid=call_sid,
            carrier="twilio",
            from_number="+14155550122",
            to_number="+18005550100",
            direction=CallDirection.INBOUND,
            status=CallStatus.IN_PROGRESS,
            tenant_id=tenant_id,
            agent_id="agent-voice-1",
        )
    )

    mock_adapter = MockProviderAdapter()
    mock_adapter.custom_reply_text = "Your appointment is confirmed for tomorrow."
    mm = ModelManager(
        execution_mode=ExecutionMode.MOCK_ALLOWED,
        central_openrouter_key_resolver=lambda: "sk-or-central-test",
    )
    mm.register_model(
        ModelMetadata(
            model_id="openrouter/openai/gpt-4o-mini",
            provider=ProviderType.OPENROUTER,
            display_name="GPT-4o Mini (OpenRouter)",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=128000,
            max_output_tokens=16384,
            pricing=ModelPricing(input_usd_per_m=0.15, cached_input_usd_per_m=0.075, output_usd_per_m=0.60),
            is_voice_certified=True,
        )
    )
    mm.set_tenant_quota_usd(tenant_id, 5.0)
    mm.adapters[ProviderType.OPENROUTER] = mock_adapter

    events = []
    erased_buffers: List[str] = []

    class _StubSTT:
        async def initialize(self): pass
        async def push_audio(self, chunk: bytes): pass
        async def stream_results(self):
            if False:
                yield None

    class _StubTTS:
        async def initialize(self): pass
        async def interrupt(self): pass
        async def synthesize_stream(self, text: str):
            yield MagicMock(audio_bytes=b"\x00\x00" * 160, is_final=True)

    session = VoiceSession(
        session_id=call_sid,
        tenant_id=tenant_id,
        agent_id="agent-voice-1",
        stt=_StubSTT(),
        tts=_StubTTS(),
        on_event=lambda evt: events.append(evt),
        model_manager=mm,
        model_id="openrouter/openai/gpt-4o-mini",
        credential_mode="CENTRAL",
        telephony_repo=repo,
        call_sid=call_sid,
        recording_consent_granted=True,
        on_recording_stop=lambda: erased_buffers.append(call_sid),
    )
    session._is_active = True
    await session.handle_user_audio_chunk(b"\x01\x02" * 160)
    assert len(session._capture_buffer) == 1

    # 1. Normal turn routes through ModelManager and persists redacted history
    await session.process_user_turn("Hello, confirm appointment for john@example.com")
    assert any(h["role"] == "assistant" and "confirmed" in h["content"] for h in session.history)
    assert any(e.event_type == VoiceEventType.AUDIO_OUTPUT_CHUNK for e in events)
    assert session.recording_consent_state == "GRANTED"
    assert session.recording_suppressed is False

    # Verify DB history persisted with redacted email
    with repo.tenant_context(tenant_id) as cur:
        cur.execute(
            "SELECT conversation_history, recording_consent_state, recording_suppressed "
            "FROM telephony_call_sessions WHERE tenant_id = %s AND call_sid = %s;",
            (tenant_id, call_sid),
        )
        row = cur.fetchone()
    assert row is not None
    serialized = json.dumps(row["conversation_history"])
    assert "confirmed" in serialized
    assert "john@example.com" not in serialized

    # 2. Revoking consent immediately suppresses capture, clears buffer, invokes callback, and persists REVOKED in PG
    await session.process_user_turn("Stop recording me right now!")
    assert session.recording_consent_state == "REVOKED"
    assert session.recording_suppressed is True
    assert len(session._capture_buffer) == 0
    assert erased_buffers == [call_sid]
    assert any(e.event_type == VoiceEventType.CONSENT_REVOKED for e in events)

    with repo.tenant_context(tenant_id) as cur:
        cur.execute(
            "SELECT recording_consent_state, recording_suppressed "
            "FROM telephony_call_sessions WHERE tenant_id = %s AND call_sid = %s;",
            (tenant_id, call_sid),
        )
        row_after = cur.fetchone()
    assert row_after is not None
    assert row_after["recording_consent_state"] == "REVOKED"
    assert row_after["recording_suppressed"] is True


def test_isolated_telephony_pg_skips_without_connection_when_unset(monkeypatch):
    import src.core.db_config as db_config
    import src.core.schema_migrations as sm

    monkeypatch.delenv("NEXUS_ALLOW_DESTRUCTIVE_TEST_DB", raising=False)
    monkeypatch.delenv("NEXUS_DB_TEST_URL", raising=False)
    monkeypatch.delenv("NEXUS_DB_TEST_MAINT_URL", raising=False)
    # Even if runtime/migration defaults are present, fixture must never fall back to them.
    monkeypatch.setenv("NEXUS_DB_RUNTIME_URL", "host=127.0.0.1 port=5433 user=nexus_app dbname=nexus_telephony")
    monkeypatch.setenv("NEXUS_DB_MIGRATION_URL", "host=127.0.0.1 port=5433 user=nexus_admin dbname=nexus_telephony")

    called = {"connect": False, "migrate": False}

    def _forbid_connect(*args, **kwargs):
        called["connect"] = True
        raise AssertionError("psycopg.connect must not be called when scratch test env vars are unset")

    def _forbid_migrate(*args, **kwargs):
        called["migrate"] = True
        raise AssertionError("apply_schema_migrations must not be called when scratch test env vars are unset")

    monkeypatch.setattr(db_config.psycopg, "connect", _forbid_connect)
    monkeypatch.setattr(sm, "apply_schema_migrations", _forbid_migrate)

    gen = isolated_telephony_pg.__wrapped__(monkeypatch)
    with pytest.raises(pytest.skip.Exception):
        next(gen)
    assert called == {"connect": False, "migrate": False}

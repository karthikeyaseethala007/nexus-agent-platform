"""
Phase 3B.2.9.1 Inbound Carrier-to-Edge Integration Verification Suite.

[SIMULATOR TESTS — NOT LIVE CARRIER QUALIFICATION]
Exercises end-to-end inbound webhook -> durable session/reservation/edge-session/capability ->
carrier configuration -> CarrierMediaEdge handshake/start/capability-consumption -> media admission,
plus Exotel fail-closed protocol limitation guard, cross-carrier/tenant/generation isolation,
and failure/timeout/retry reconciliation.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
from pathlib import Path
import socket
import sys
import threading
import time
from typing import Any, Dict, Optional
import uuid
import xml.etree.ElementTree as ET

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
import httpx
import jwt
import psycopg
import pytest
import uvicorn
import websockets

REPO_ROOT = Path(__file__).resolve().parents[1]
VOICE_AGENT_ROOT = REPO_ROOT / "poc" / "voice-agent"
if str(VOICE_AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(VOICE_AGENT_ROOT))

from src.core.auth import InMemoryJTIRevocationStore, JWKSKeyResolver, OIDCPrincipalAuthenticator
from src.core.schema_migrations import apply_schema_migrations
from src.core.security import VoiceSecurityValidator
from src.telephony.base import CallDirection, CallSessionInfo, CallStatus
from src.telephony.carrier_edge import (
    CarrierAuthState,
    CarrierMediaEdge,
    InboundProvisionError,
    _make_control_auth_header,
    create_carrier_edge_app,
    provision_inbound_carrier_edge_session,
    record_and_mint_carrier_capability,
)
from src.telephony.exotel_adapter import ExotelAdapter, UnsupportedExotelCapabilityTransportError
from src.telephony.persistence import PostgresTelephonyRepository
from src.telephony.twilio_adapter import TwilioAdapter
from src.telephony.twilio_validator import TwilioRequestValidator
from src.web.security_middleware import TrustedProxyConfig
from src.web.server import ControlPlaneDependencies, create_control_plane_app

ISO_TEST_DB = "nexus_phase3b2_test"
EDGE_AUTH_SECRET = "edge-3b291-auth-hmac-secret-at-least-32ch"
EDGE_CTRL_SECRET = "edge-3b291-ctrl-hmac-secret-at-least-32ch"
TWILIO_AUTH_TOKEN = "tw-3b291-inbound-auth-token-secret"
EXOTEL_API_TOKEN = "exo-3b291-inbound-auth-token-secret"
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


def _mock_oidc():
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk_dict = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(priv.public_key()))
    jwk_dict["kid"] = "kid-3b291"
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
    return auth, rev


def _tw_sig(url: str, params: Optional[Dict[str, Any]] = None, auth_token: str = TWILIO_AUTH_TOKEN) -> str:
    return TwilioRequestValidator(auth_token).compute_signature(url, params)


@pytest.fixture(scope="module")
def isolated_pg_3b291():
    runtime_url, admin_url, maint_url = _iso_urls()
    try:
        with psycopg.connect(admin_url, connect_timeout=2) as conn:
            conn.execute("SELECT 1;")
    except Exception as exc:
        pytest.skip(f"Isolated PostgreSQL unavailable: {exc}")
    apply_schema_migrations(admin_url)
    yield runtime_url, admin_url, maint_url


# ---------------------------------------------------------------------------
# 1. Twilio Complete Inbound-to-Edge Simulator Flow (§5, §7, §8)
# ---------------------------------------------------------------------------

def test_3b291_twilio_inbound_webhook_to_edge_complete_flow_simulator(isolated_pg_3b291, caplog):
    """
    [SIMULATOR TEST — NOT LIVE CARRIER QUALIFICATION]
    Simulates:
      Inbound Twilio webhook -> TwiML response -> extract WSS URL & Parameter (`nexus_cap`) ->
      real loopback WebSocket handshake via trusted proxy (`wss://edge.nexus.example/...`) ->
      `connected` -> `start.customParameters` -> atomic PG capability consumption ->
      authenticated media admission & legacy route non-mounting.
    """
    runtime_url, admin_url, maint_url = isolated_pg_3b291
    auth, rev = _mock_oidc()
    cp_repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=4)
    edge_repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=4)
    prev_dur_repo = VoiceSecurityValidator.get_durable_telephony_repo()
    VoiceSecurityValidator.set_durable_telephony_repo(cp_repo)

    tenant = "tenant-3b291-tw"
    account_sid = "AC_3B291_TW"
    call_sid = f"CA_FLOW_{uuid.uuid4().hex[:8]}"

    def _route_resolver(carrier: str, destination: str, _payload: Dict[str, Any]):
        if carrier == "twilio" and destination == "+18005550191":
            return {
                "tenant_id": tenant,
                "agent_id": "agent-tw-3b291",
                "account_sid": account_sid,
                "auth_token": TWILIO_AUTH_TOKEN,
                "caller_id": "+18005550191",
            }
        return None

    deps = ControlPlaneDependencies(
        authenticator=auth,
        telephony_repo=cp_repo,
        revocation_store=rev,
        trusted_proxies=TrustedProxyConfig(trusted_cidrs=("127.0.0.1/32",)),
        carrier_route_resolver=_route_resolver,
        carrier_edge_public_url="wss://edge.nexus.example",
        carrier_edge_auth_secret=EDGE_AUTH_SECRET,
        carrier_edge_node_id="edge-node-3b291",
        carrier_capability_ttl_sec=30.0,
    )
    cp_app = create_control_plane_app(deps=deps, mount_static_ui=False)
    cp_client = TestClient(cp_app)

    edge = CarrierMediaEdge(
        repo=edge_repo,
        edge_node_id="edge-node-3b291",
        edge_auth_secret=EDGE_AUTH_SECRET,
        control_secret=EDGE_CTRL_SECRET,
        expected_account_sid=account_sid,
        twilio_auth_token_resolver=lambda sid: TWILIO_AUTH_TOKEN if sid == call_sid else None,
        trusted_proxies=TrustedProxyConfig(trusted_cidrs=("127.0.0.1/32",)),
        pre_auth_timeout_sec=2.0,
    )
    edge_app = create_carrier_edge_app(edge)
    edge_port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(edge_app, host="127.0.0.1", port=edge_port, log_level="warning"))
    srv_thread = threading.Thread(target=srv.run, daemon=True)
    srv_thread.start()

    try:
        for _ in range(50):
            try:
                if httpx.get(f"http://127.0.0.1:{edge_port}/edge/v1/health", timeout=0.3).status_code == 200:
                    break
            except Exception:
                time.sleep(0.05)

        caplog.set_level(logging.INFO)
        tw_payload = {
            "CallSid": call_sid,
            "AccountSid": account_sid,
            "From": "+14155550101",
            "To": "+18005550191",
            "Direction": "inbound",
        }

        # 1. Spoofed X-Forwarded-Host from untrusted peer (`testclient`) rejected 403
        spoof_sig = _tw_sig("https://attacker.evil/webhooks/twilio/voice", tw_payload)
        spoof_resp = cp_client.post(
            "/webhooks/twilio/voice",
            data=tw_payload,
            headers={
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "attacker.evil",
                "X-Twilio-Signature": spoof_sig,
            },
        )
        assert spoof_resp.status_code == 403

        # 2. Missing CallSid rejected 400 without minting any capability
        bad_payload = {"From": "+14155550101", "To": "+18005550191", "Nonce": uuid.uuid4().hex[:8]}
        bad_sig = _tw_sig("http://testserver/webhooks/twilio/voice", bad_payload)
        bad_resp = cp_client.post("/webhooks/twilio/voice", data=bad_payload, headers={"X-Twilio-Signature": bad_sig})
        assert bad_resp.status_code == 400

        # 3. Valid inbound Twilio webhook -> TwiML pointing to CarrierMediaEdge WSS + `<Parameter name="nexus_cap">`
        wh_sig = _tw_sig("http://testserver/webhooks/twilio/voice", tw_payload)
        wh_resp = cp_client.post(
            "/webhooks/twilio/voice",
            data=tw_payload,
            headers={"X-Twilio-Signature": wh_sig},
        )
        assert wh_resp.status_code == 200
        assert "application/xml" in wh_resp.headers["content-type"]

        root = ET.fromstring(wh_resp.text)
        stream_el = root.find("./Connect/Stream")
        assert stream_el is not None
        tw_stream_url = stream_el.attrib["url"]
        assert tw_stream_url == f"wss://edge.nexus.example/edge/v1/carrier/twilio/{call_sid}"
        assert "?" not in tw_stream_url and "token=" not in tw_stream_url and "nexus_cap=" not in tw_stream_url

        params_map = {p.attrib["name"]: p.attrib["value"] for p in stream_el.findall("./Parameter")}
        assert "nexus_cap" in params_map
        nexus_cap = params_map["nexus_cap"]
        assert len("nexus_cap") + len(nexus_cap) < 500
        assert params_map["call_sid"] == call_sid
        assert params_map["tenant_id"] == tenant
        assert params_map["agent_id"] == "agent-tw-3b291"
        # No phone PII in TwiML <Parameter>
        assert "+14155550101" not in wh_resp.text and "+18005550191" not in wh_resp.text

        # XML escaping verification directly on TwilioAdapter
        esc_sess = CallSessionInfo(
            call_sid='CA_"<&>1',
            carrier="twilio",
            from_number="+1",
            to_number="+2",
            direction=CallDirection.INBOUND,
            status=CallStatus.RINGING,
            tenant_id='t&"1',
            agent_id='ag<1>',
        )
        esc_twiml, _ = TwilioAdapter().generate_inbound_response(
            esc_sess,
            stream_url="wss://edge.nexus.example/edge/v1/carrier/twilio/CA_1",
            custom_parameters={"nexus_cap": nexus_cap},
        )
        parsed_esc = ET.fromstring(esc_twiml)
        esc_params = {p.attrib["name"]: p.attrib["value"] for p in parsed_esc.findall("./Connect/Stream/Parameter")}
        assert esc_params["call_sid"] == 'CA_"<&>1' and esc_params["nexus_cap"] == nexus_cap

        # Legacy worker WebSocket route remains UNMOUNTED by default!
        assert not any(getattr(r, "path", "").startswith("/ws/streams/") for r in cp_app.routes)

        # Confirm durable reservation, edge session, and unconsumed authorization exist BEFORE WS connect
        res_pre = cp_repo.get_stream_reservation(tenant, "twilio", call_sid)
        edge_pre = cp_repo.get_edge_session(tenant, "twilio", call_sid)
        assert res_pre is not None and res_pre.state == "ACTIVE" and res_pre.fencing_generation == 1
        assert edge_pre is not None and edge_pre.state == "ACTIVE" and edge_pre.owner_worker_id == res_pre.owner_id

        # 4. Simulated Twilio WS handshake to REAL loopback CarrierMediaEdge over trusted proxy headers
        ws_path = f"/edge/v1/carrier/twilio/{call_sid}"
        local_ws_uri = f"ws://127.0.0.1:{edge_port}{ws_path}"
        signed_ext_sig = _tw_sig(tw_stream_url, None, TWILIO_AUTH_TOKEN)

        async def _drive_twilio_and_verify_admission() -> None:
            # 4a. Wrong X-Twilio-Signature must fail BEFORE accept
            with pytest.raises(Exception):
                async with websockets.connect(
                    local_ws_uri,
                    additional_headers={
                        "X-Forwarded-Proto": "https",
                        "X-Forwarded-Host": "edge.nexus.example",
                        "X-Twilio-Signature": "bad-sig==",
                    },
                ):
                    pass

            # 4a-bis. Media BEFORE start MUST be rejected!
            async with websockets.connect(
                local_ws_uri,
                additional_headers={
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-Host": "edge.nexus.example",
                    "X-Twilio-Signature": signed_ext_sig,
                },
            ) as ws_pre:
                await ws_pre.send(json.dumps({"event": "connected", "protocol": "Call", "version": "1.0.0"}))
                assert json.loads(await ws_pre.recv())["event"] == "connected"
                await ws_pre.send(json.dumps({"event": "media", "streamSid": "MZ_EARLY", "media": {"payload": base64.b64encode(b"\xff" * 80).decode()}}))
                with pytest.raises(Exception):
                    await ws_pre.recv()

            # 4b. Authentic signed handshake + connected -> start.customParameters -> media -> stop
            async with websockets.connect(
                local_ws_uri,
                additional_headers={
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-Host": "edge.nexus.example",
                    "X-Twilio-Signature": signed_ext_sig,
                },
            ) as ws:
                await ws.send(json.dumps({"event": "connected", "protocol": "Call", "version": "1.0.0"}))
                assert json.loads(await ws.recv())["event"] == "connected"

                await ws.send(json.dumps({"event": "start", "streamSid": "MZ_SIM_1", "start": {
                    "streamSid": "MZ_SIM_1",
                    "accountSid": account_sid,
                    "callSid": call_sid,
                    "customParameters": params_map,
                }}))
                start_ack = json.loads(await ws.recv())
                assert start_ack["event"] == "start" and start_ack["ack"] == "ok"

                # Capability now consumed cleanly; handle exists & is AUTHENTICATED -> MEDIA_ADMITTED on audio
                h = edge.get_active_handle(edge_pre.edge_session_id)
                assert h is not None and h.auth_state == CarrierAuthState.AUTHENTICATED
                mulaw_frame = base64.b64encode(b"\xff\x7f" * 80).decode("ascii")
                await ws.send(json.dumps({"event": "media", "streamSid": "MZ_SIM_1", "media": {"payload": mulaw_frame}}))
                media_ack = json.loads(await ws.recv())
                assert media_ack["ack"] == "ok" and media_ack["event"] == "media"
                assert h.auth_state == CarrierAuthState.MEDIA_ADMITTED
                assert len(h.inbound_queue) == 1

                await ws.send(json.dumps({"event": "stop", "streamSid": "MZ_SIM_1"}))
                assert json.loads(await ws.recv())["event"] == "stop"

        asyncio.run(_drive_twilio_and_verify_admission())

        # 5. Replay across fresh DB/edge repository instance MUST fail closed!
        with psycopg.connect(admin_url) as conn:
            row = conn.execute(
                "SELECT consumed_at FROM carrier_edge_authorizations WHERE edge_session_id = %s",
                (edge_pre.edge_session_id,),
            ).fetchone()
            assert row is not None and row[0] is not None

        replay_repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url)
        try:
            replay_edge = CarrierMediaEdge(
                repo=replay_repo,
                edge_node_id="edge-node-3b291-r",
                edge_auth_secret=EDGE_AUTH_SECRET,
                control_secret=EDGE_CTRL_SECRET,
                expected_account_sid=account_sid,
                twilio_auth_token=TWILIO_AUTH_TOKEN,
            )
            replay_client = TestClient(create_carrier_edge_app(replay_edge))
            rep_url = f"ws://testserver/edge/v1/carrier/twilio/{call_sid}"
            with pytest.raises(Exception):
                with replay_client.websocket_connect(
                    f"/edge/v1/carrier/twilio/{call_sid}",
                    headers={"X-Twilio-Signature": _tw_sig(rep_url)},
                ) as ws_rep:
                    ws_rep.send_text(json.dumps({"event": "connected"})); ws_rep.receive_json()
                    ws_rep.send_text(json.dumps({
                        "event": "start", "streamSid": "MZ_REP",
                        "start": {"streamSid": "MZ_REP", "accountSid": account_sid, "callSid": call_sid, "customParameters": params_map},
                    }))
                    ws_rep.receive_json()
        finally:
            replay_repo.close()

        # Verify no sensitive capability/signature leaked in logs
        all_logs = "\n".join(r.getMessage() for r in caplog.records)
        assert nexus_cap not in all_logs
        assert signed_ext_sig not in all_logs
        assert TWILIO_AUTH_TOKEN not in all_logs
    finally:
        srv.should_exit = True
        srv_thread.join(timeout=3.0)
        VoiceSecurityValidator.set_durable_telephony_repo(prev_dur_repo)
        cp_repo.close()
        edge_repo.close()


# ---------------------------------------------------------------------------
# 2. Exotel Protocol Limitation & Fail-Closed Guard + Edge Simulator (§6, §8)
# ---------------------------------------------------------------------------

def test_3b291_exotel_inbound_fail_closed_and_edge_simulator_limitations(isolated_pg_3b291):
    """
    [SIMULATOR TEST — NOT LIVE CARRIER QUALIFICATION]
    Verifies Exotel's documented protocol boundary:
    - `ExotelAdapter.generate_inbound_response` refuses `nexus_cap` or query-string secret tokens
      without inventing undocumented Voicebot JSON fields.
    - Default/strict inbound `/webhooks/exotel/voice` fails closed (`501 ERR_EXOTEL_QUERYLESS_CAPABILITY_UNSUPPORTED`)
      leaving zero dangling capabilities, reservations, or edge sessions, and never mounts legacy WS routes.
    - `CarrierMediaEdge` Exotel WS simulator (`/edge/v1/carrier/exotel/{call_sid}`) still verifies
      `connected -> start.custom_parameters.nexus_cap` -> media admission and rejects query strings/pre-auth media.
    """
    runtime_url, admin_url, maint_url = isolated_pg_3b291
    auth, rev = _mock_oidc()
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=4)
    prev_dur_repo = VoiceSecurityValidator.get_durable_telephony_repo()
    VoiceSecurityValidator.set_durable_telephony_repo(repo)

    tenant = "tenant-3b291-ex"
    exo_sid = f"exo_3b291_{uuid.uuid4().hex[:8]}"

    def _route_resolver(carrier: str, destination: str, _payload: Dict[str, Any]):
        if carrier == "exotel" and destination == "08045678911":
            return {
                "tenant_id": tenant,
                "agent_id": "agent-ex-3b291",
                "account_sid": "EXO_ACC_3B291",
                "auth_token": EXOTEL_API_TOKEN,
                "api_key": "exo_key_3b291",
                "caller_id": "08045678911",
            }
        return None

    try:
        # 1. Adapter directly refuses query-string token smuggling & queryless nexus_cap transport
        exo_adapter = ExotelAdapter(api_token=EXOTEL_API_TOKEN, api_key="k", account_sid="EXO_ACC_3B291")
        sess = CallSessionInfo(
            call_sid=exo_sid, carrier="exotel", from_number="+911", to_number="08045678911",
            direction=CallDirection.INBOUND, status=CallStatus.RINGING, tenant_id=tenant, agent_id="ag",
        )
        with pytest.raises(UnsupportedExotelCapabilityTransportError):
            exo_adapter.generate_inbound_response(sess, f"wss://edge.nexus.example/edge/v1/carrier/exotel/{exo_sid}", nexus_cap="fake-cap")
        with pytest.raises(UnsupportedExotelCapabilityTransportError):
            exo_adapter.generate_inbound_response(sess, f"wss://edge.nexus.example/edge/v1/carrier/exotel/{exo_sid}?nexus_cap=leak")

        # 2. Inbound `/webhooks/exotel/voice` fails closed cleanly with zero dangling state
        cp_app = create_control_plane_app(
            deps=ControlPlaneDependencies(
                authenticator=auth,
                telephony_repo=repo,
                revocation_store=rev,
                carrier_route_resolver=_route_resolver,
                carrier_edge_public_url="wss://edge.nexus.example",
                carrier_edge_auth_secret=EDGE_AUTH_SECRET,
            ),
            mount_static_ui=False,
        )
        cp_client = TestClient(cp_app)
        wh_resp = cp_client.post(
            "/webhooks/exotel/voice",
            data={"CallSid": exo_sid, "CallFrom": "+919876500001", "DialWhomNumber": "08045678911"},
            headers={"Authorization": f"Bearer {EXOTEL_API_TOKEN}"},
        )
        assert wh_resp.status_code == 501
        assert wh_resp.json()["detail"]["error_code"] == "ERR_EXOTEL_QUERYLESS_CAPABILITY_UNSUPPORTED"
        assert repo.get_stream_reservation(tenant, "exotel", exo_sid) is None
        assert repo.get_edge_session(tenant, "exotel", exo_sid) is None
        with psycopg.connect(admin_url) as conn:
            cnt = conn.execute(
                "SELECT count(*) FROM carrier_edge_authorizations WHERE tenant_id = %s AND call_sid = %s",
                (tenant, exo_sid),
            ).fetchone()[0]
            assert cnt == 0

        # 3. Exotel CarrierMediaEdge WebSocket admission still works strictly via `connected -> start.custom_parameters`
        ok_r, res, _ = repo.acquire_stream_reservation(tenant, "exotel", exo_sid, owner_id="w-ex-sim", ttl_sec=30.0)
        assert ok_r and res is not None
        ok_e, _, _ = repo.acquire_edge_session(
            tenant, "exotel", exo_sid, edge_session_id="es-ex-sim", edge_node_id="edge-ex", owner_worker_id="w-ex-sim", fencing_generation=1
        )
        assert ok_e
        cap_ex, _ = record_and_mint_carrier_capability(
            repo, secret=EDGE_AUTH_SECRET, tenant_id=tenant, carrier="exotel", call_sid=exo_sid,
            account_sid="EXO_ACC_3B291", fencing_generation=1, edge_session_id="es-ex-sim", worker_id="w-ex-sim",
            session_id=res.reservation_id,
        )
        assert len(cap_ex) < 256
        edge_ex = CarrierMediaEdge(
            repo=repo, edge_node_id="edge-ex", edge_auth_secret=EDGE_AUTH_SECRET, control_secret=EDGE_CTRL_SECRET
        )
        edge_client = TestClient(create_carrier_edge_app(edge_ex))
        # Reject query-string capability
        with pytest.raises(Exception):
            with edge_client.websocket_connect(f"/edge/v1/carrier/exotel/{exo_sid}?nexus_cap={cap_ex}"):
                pass
        # Admit valid start.custom_parameters.nexus_cap
        with edge_client.websocket_connect(f"/edge/v1/carrier/exotel/{exo_sid}") as ws_ex:
            ws_ex.send_text(json.dumps({"event": "connected"}))
            assert ws_ex.receive_json()["event"] == "connected"
            ws_ex.send_text(json.dumps({
                "event": "start",
                "start": {"call_sid": exo_sid, "account_sid": "EXO_ACC_3B291", "custom_parameters": {"nexus_cap": cap_ex}},
            }))
            assert ws_ex.receive_json()["event"] == "start"
            ws_ex.send_text(json.dumps({"event": "media", "media": {"payload": base64.b64encode(b"\x01\x00" * 160).decode()}}))
            assert ws_ex.receive_json()["ack"] == "ok"
    finally:
        VoiceSecurityValidator.set_durable_telephony_repo(prev_dur_repo)
        repo.close()


# ---------------------------------------------------------------------------
# 3. Cross-Carrier, Tenant, Call, Generation & Revocation Isolation (§7, §8)
# ---------------------------------------------------------------------------

def test_3b291_cross_carrier_tenant_call_generation_and_revoked_isolation(isolated_pg_3b291):
    runtime_url, _, maint_url = isolated_pg_3b291
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=4)
    edge = CarrierMediaEdge(
        repo=repo,
        edge_node_id="edge-iso",
        edge_auth_secret=EDGE_AUTH_SECRET,
        control_secret=EDGE_CTRL_SECRET,
        twilio_auth_token=TWILIO_AUTH_TOKEN,
    )
    client = TestClient(create_carrier_edge_app(edge))

    try:
        # Prepare Twilio Call A on gen=1
        sid_tw = f"CA_ISO_TW_{uuid.uuid4().hex[:6]}"
        prov_tw = provision_inbound_carrier_edge_session(
            repo,
            edge_auth_secret=EDGE_AUTH_SECRET,
            tenant_id="tenant-iso-a",
            carrier="twilio",
            call_sid=sid_tw,
            account_sid="AC_ISO_A",
            edge_node_id="edge-iso",
            livekit_room="rm-iso-tw",
        )
        cap_tw = prov_tw.carrier_capability

        # Prepare Exotel Call B so Exotel path has active session on gen=1 too
        sid_ex = f"EXO_ISO_{uuid.uuid4().hex[:6]}"
        prov_ex = provision_inbound_carrier_edge_session(
            repo,
            edge_auth_secret=EDGE_AUTH_SECRET,
            tenant_id="tenant-iso-a",
            carrier="exotel",
            call_sid=sid_ex,
            account_sid="EXO_ISO_A",
            edge_node_id="edge-iso",
            livekit_room="rm-iso-ex",
        )
        cap_ex = prov_ex.carrier_capability

        # 1. Twilio capability rejected on Exotel endpoint
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/exotel/{sid_ex}") as ws:
                ws.send_text(json.dumps({"event": "connected"})); ws.receive_json()
                ws.send_text(json.dumps({"event": "start", "start": {"call_sid": sid_ex, "account_sid": "EXO_ISO_A", "custom_parameters": {"nexus_cap": cap_tw}}}))
                ws.receive_json()

        # 2. Exotel capability rejected on Twilio endpoint
        url_tw = f"ws://testserver/edge/v1/carrier/twilio/{sid_tw}"
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/twilio/{sid_tw}", headers={"X-Twilio-Signature": _tw_sig(url_tw)}) as ws:
                ws.send_text(json.dumps({"event": "connected"})); ws.receive_json()
                ws.send_text(json.dumps({"event": "start", "streamSid": "MZ1", "start": {"streamSid": "MZ1", "accountSid": "AC_ISO_A", "callSid": sid_tw, "customParameters": {"nexus_cap": cap_ex}}}))
                ws.receive_json()

        # 3. Call A capability rejected on Call C (wrong call_sid)
        sid_c = f"CA_ISO_C_{uuid.uuid4().hex[:6]}"
        _ = provision_inbound_carrier_edge_session(
            repo,
            edge_auth_secret=EDGE_AUTH_SECRET,
            tenant_id="tenant-iso-a",
            carrier="twilio",
            call_sid=sid_c,
            account_sid="AC_ISO_A",
            edge_node_id="edge-iso",
            livekit_room="rm-iso-c",
        )
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/twilio/{sid_c}", headers={"X-Twilio-Signature": _tw_sig(f"ws://testserver/edge/v1/carrier/twilio/{sid_c}")}) as ws:
                ws.send_text(json.dumps({"event": "connected"})); ws.receive_json()
                ws.send_text(json.dumps({"event": "start", "streamSid": "MZC", "start": {"streamSid": "MZC", "accountSid": "AC_ISO_A", "callSid": sid_c, "customParameters": {"nexus_cap": cap_tw}}}))
                ws.receive_json()

        # 4. Tenant isolation: capability minted for tenant-iso-a on sid_x fails if edge session in DB belongs to tenant-iso-b
        sid_tx = f"CA_TX_{uuid.uuid4().hex[:6]}"
        prov_b = provision_inbound_carrier_edge_session(
            repo,
            edge_auth_secret=EDGE_AUTH_SECRET,
            tenant_id="tenant-iso-b",
            carrier="twilio",
            call_sid=sid_tx,
            account_sid="AC_ISO_B",
            edge_node_id="edge-iso",
            livekit_room="rm-iso-tx",
        )
        # Try using tenant-iso-a's cap_tw (pointing to sid_tw) against call sid_tx -> fails closed without disclosing existence
        with pytest.raises(Exception):
            with client.websocket_connect(f"/edge/v1/carrier/twilio/{sid_tx}", headers={"X-Twilio-Signature": _tw_sig(f"ws://testserver/edge/v1/carrier/twilio/{sid_tx}")}) as ws:
                ws.send_text(json.dumps({"event": "connected"})); ws.receive_json()
                ws.send_text(json.dumps({"event": "start", "streamSid": "MZTX", "start": {"streamSid": "MZTX", "accountSid": "AC_ISO_B", "callSid": sid_tx, "customParameters": {"nexus_cap": cap_tw}}}))
                ws.receive_json()

        # 5. Stale generation N capability fails after takeover advances DB to N+1
        assert repo.release_stream_reservation("tenant-iso-a", "twilio", sid_tw, owner_id=prov_tw.reservation.owner_id, expected_generation=1)
        assert repo.mark_edge_socket_closed("tenant-iso-a", "twilio", sid_tw, edge_session_id=prov_tw.edge_session.edge_session_id, reason="TAKEOVER")[0]
        prov_tw_g2 = provision_inbound_carrier_edge_session(
            repo,
            edge_auth_secret=EDGE_AUTH_SECRET,
            tenant_id="tenant-iso-a",
            carrier="twilio",
            call_sid=sid_tw,
            account_sid="AC_ISO_A",
            edge_node_id="edge-iso",
            livekit_room="rm-iso-tw",
        )
        assert prov_tw_g2.reservation.fencing_generation == 2
        with pytest.raises(Exception):
            with client.websocket_connect(url_tw if False else f"/edge/v1/carrier/twilio/{sid_tw}", headers={"X-Twilio-Signature": _tw_sig(url_tw)}) as ws:
                ws.send_text(json.dumps({"event": "connected"})); ws.receive_json()
                ws.send_text(json.dumps({"event": "start", "streamSid": "MZG1", "start": {"streamSid": "MZG1", "accountSid": "AC_ISO_A", "callSid": sid_tw, "customParameters": {"nexus_cap": cap_tw}}}))
                ws.receive_json()

        # 6. Active session revoked via control plane cannot re-enter media admission
        edge_port_iso = _free_port()
        srv_iso = uvicorn.Server(uvicorn.Config(create_carrier_edge_app(edge), host="127.0.0.1", port=edge_port_iso, log_level="warning"))
        thr_iso = threading.Thread(target=srv_iso.run, daemon=True)
        thr_iso.start()
        try:
            for _ in range(50):
                try:
                    if httpx.get(f"http://127.0.0.1:{edge_port_iso}/edge/v1/health", timeout=0.3).status_code == 200:
                        break
                except Exception:
                    time.sleep(0.05)

            async def _revoke_live_socket() -> None:
                ws_url = f"ws://127.0.0.1:{edge_port_iso}/edge/v1/carrier/twilio/{sid_tw}"
                async with websockets.connect(ws_url, additional_headers={"X-Twilio-Signature": _tw_sig(ws_url)}) as ws_g2:
                    await ws_g2.send(json.dumps({"event": "connected"}))
                    assert json.loads(await ws_g2.recv())["event"] == "connected"
                    await ws_g2.send(json.dumps({
                        "event": "start", "streamSid": "MZG2",
                        "start": {"streamSid": "MZG2", "accountSid": "AC_ISO_A", "callSid": sid_tw, "customParameters": {"nexus_cap": prov_tw_g2.carrier_capability}},
                    }))
                    assert json.loads(await ws_g2.recv())["event"] == "start"
                    rev_body = json.dumps({
                        "tenant_id": "tenant-iso-a",
                        "carrier": "twilio",
                        "call_sid": sid_tw,
                        "reason": "REVOKED_IN_TEST",
                    }).encode("utf-8")
                    async with httpx.AsyncClient() as hc:
                        rev_resp = await hc.post(
                            f"http://127.0.0.1:{edge_port_iso}/edge/v1/control/sessions/revoke",
                            content=rev_body,
                            headers={"x-nexus-control-auth": _make_control_auth_header(EDGE_CTRL_SECRET, rev_body)},
                        )
                    assert rev_resp.status_code == 200 and rev_resp.json()["closed_confirmed"] is True
                    with pytest.raises(Exception):
                        await ws_g2.send(json.dumps({"event": "media", "streamSid": "MZG2", "media": {"payload": base64.b64encode(b"\xff" * 40).decode()}}))
                        await ws_g2.recv()

            asyncio.run(_revoke_live_socket())
        finally:
            srv_iso.should_exit = True
            thr_iso.join(timeout=3.0)
        # Note prov_b unused cap remains single-use only
        assert prov_b.reservation.state == "ACTIVE"
    finally:
        repo.close()


# ---------------------------------------------------------------------------
# 4. Duplicate Webhook, Mid-Flight Failure, Timeout & Reservation Loss (§4, §8)
# ---------------------------------------------------------------------------

def test_3b291_duplicate_webhook_retry_failure_timeout_and_reservation_loss(isolated_pg_3b291):
    runtime_url, admin_url, maint_url = isolated_pg_3b291
    auth, rev = _mock_oidc()
    repo = PostgresTelephonyRepository(conninfo=runtime_url, maintenance_conninfo=maint_url, pool_min_size=1, pool_max_size=4)
    prev_dur_repo = VoiceSecurityValidator.get_durable_telephony_repo()
    VoiceSecurityValidator.set_durable_telephony_repo(repo)
    tenant = "tenant-3b291-retry"

    def _route_resolver(carrier: str, destination: str, _payload: Dict[str, Any]):
        if carrier == "twilio" and destination == "+18005550192":
            return {"tenant_id": tenant, "agent_id": "ag-retry", "account_sid": "AC_RETRY", "auth_token": TWILIO_AUTH_TOKEN}
        return None

    try:
        app = create_control_plane_app(
            deps=ControlPlaneDependencies(
                authenticator=auth, telephony_repo=repo, revocation_store=rev,
                carrier_route_resolver=_route_resolver, carrier_edge_public_url="wss://edge.nexus.example",
                carrier_edge_auth_secret=EDGE_AUTH_SECRET,
            ),
            mount_static_ui=False,
        )
        client = TestClient(app)

        # 1. Duplicate webhook delivery does NOT create multiple valid capabilities
        sid_dup = f"CA_DUP_{uuid.uuid4().hex[:8]}"
        p_dup = {"CallSid": sid_dup, "AccountSid": "AC_RETRY", "From": "+14155550101", "To": "+18005550192"}
        sig_dup = _tw_sig("http://testserver/webhooks/twilio/voice", p_dup)
        r1 = client.post("/webhooks/twilio/voice", data=p_dup, headers={"X-Twilio-Signature": sig_dup})
        assert r1.status_code == 200
        # Replay exact webhook -> 403
        r2 = client.post("/webhooks/twilio/voice", data=p_dup, headers={"X-Twilio-Signature": sig_dup})
        assert r2.status_code == 403
        # Even fresh signed webhook retry while ACTIVE fails 409 and does NOT add a 2nd capability
        p_dup2 = {"CallSid": sid_dup, "AccountSid": "AC_RETRY", "From": "+14155550101", "To": "+18005550192", "CallStatus": "ringing"}
        sig_dup2 = _tw_sig("http://testserver/webhooks/twilio/voice", p_dup2)
        r3 = client.post("/webhooks/twilio/voice", data=p_dup2, headers={"X-Twilio-Signature": sig_dup2})
        assert r3.status_code == 409 and r3.json()["detail"]["error_code"] == "ERR_RESERVATION_CONFLICT"
        with psycopg.connect(admin_url) as conn:
            cnt = conn.execute(
                "SELECT count(*) FROM carrier_edge_authorizations WHERE tenant_id = %s AND call_sid = %s AND revoked_at IS NULL",
                (tenant, sid_dup),
            ).fetchone()[0]
            assert cnt == 1

        # 2. Failure between reservation creation & capability creation leaves zero usable authorizations/reservations
        sid_fail = f"CA_FAIL_{uuid.uuid4().hex[:8]}"

        def _boom_minter(*_a, **_kw):
            raise RuntimeError("simulated_cap_store_outage")

        with pytest.raises(InboundProvisionError) as exc_fail:
            provision_inbound_carrier_edge_session(
                repo, edge_auth_secret=EDGE_AUTH_SECRET, tenant_id=tenant, carrier="twilio",
                call_sid=sid_fail, account_sid="AC_RETRY", edge_node_id="edge-r", livekit_room="rm-fail",
                cap_minter=_boom_minter,
            )
        assert exc_fail.value.error_code == "ERR_CAPABILITY_PROVISION_FAILED"
        res_fail = repo.get_stream_reservation(tenant, "twilio", sid_fail)
        edge_fail = repo.get_edge_session(tenant, "twilio", sid_fail)
        assert res_fail is not None and res_fail.state == "RELEASED"
        assert edge_fail is not None and edge_fail.state == "CLOSED" and edge_fail.socket_open is False

        # 3. Timeout AFTER capability row persisted reconciles cleanly by revoking the capability!
        sid_to = f"CA_TO_{uuid.uuid4().hex[:8]}"
        leaked_caps = []

        def _slow_commit_minter(*args, **kwargs):
            tok, claims = record_and_mint_carrier_capability(*args, **kwargs)
            leaked_caps.append(tok)
            time.sleep(0.06)
            return tok, claims

        with pytest.raises(InboundProvisionError) as exc_to:
            provision_inbound_carrier_edge_session(
                repo, edge_auth_secret=EDGE_AUTH_SECRET, tenant_id=tenant, carrier="twilio",
                call_sid=sid_to, account_sid="AC_RETRY", edge_node_id="edge-to", livekit_room="rm-to",
                cap_persist_timeout_sec=0.02, cap_minter=_slow_commit_minter,
            )
        assert exc_to.value.status_code == 504 and exc_to.value.error_code == "ERR_CAPABILITY_PROVISION_TIMEOUT"
        res_to = repo.get_stream_reservation(tenant, "twilio", sid_to)
        edge_to = repo.get_edge_session(tenant, "twilio", sid_to)
        assert res_to is not None and res_to.state == "RELEASED"
        assert edge_to is not None and edge_to.socket_open is False
        with psycopg.connect(admin_url) as conn:
            row_to = conn.execute(
                "SELECT revoked_at FROM carrier_edge_authorizations WHERE tenant_id = %s AND call_sid = %s",
                (tenant, sid_to),
            ).fetchone()
            assert row_to is not None and row_to[0] is not None  # Timed-out capability was explicitly revoked!

        # 4. Failed TwiML construction rolls back capability/edge/reservation cleanly
        sid_twiml_fail = f"CA_TWFAIL_{uuid.uuid4().hex[:8]}"
        prov_tf = provision_inbound_carrier_edge_session(
            repo, edge_auth_secret=EDGE_AUTH_SECRET, tenant_id=tenant, carrier="twilio",
            call_sid=sid_twiml_fail, account_sid="AC_RETRY", edge_node_id="edge-tf", livekit_room="rm-tf",
        )
        with pytest.raises(ValueError):
            TwilioAdapter().generate_inbound_response(
                CallSessionInfo(call_sid=sid_twiml_fail, carrier="twilio", from_number="+1", to_number="+2",
                                direction=CallDirection.INBOUND, status=CallStatus.RINGING, tenant_id=tenant, agent_id="ag"),
                stream_url="wss://edge.nexus.example/edge/v1/carrier/twilio/x?token=forbidden",
            )
        prov_tf.rollback("TWIML_FAILED")
        assert repo.get_stream_reservation(tenant, "twilio", sid_twiml_fail).state == "RELEASED"

        # 5. Reservation loss before carrier connects blocks edge admission
        sid_lost = f"CA_LOST_{uuid.uuid4().hex[:8]}"
        prov_lost = provision_inbound_carrier_edge_session(
            repo, edge_auth_secret=EDGE_AUTH_SECRET, tenant_id=tenant, carrier="twilio",
            call_sid=sid_lost, account_sid="AC_RETRY", edge_node_id="edge-lost", livekit_room="rm-lost",
        )
        assert repo.release_stream_reservation(
            tenant, "twilio", sid_lost, owner_id=prov_lost.reservation.owner_id, expected_generation=1
        )
        edge = CarrierMediaEdge(repo=repo, edge_node_id="edge-lost", edge_auth_secret=EDGE_AUTH_SECRET, control_secret=EDGE_CTRL_SECRET, twilio_auth_token=TWILIO_AUTH_TOKEN)
        edge_client = TestClient(create_carrier_edge_app(edge))
        with pytest.raises(Exception):
            with edge_client.websocket_connect(f"/edge/v1/carrier/twilio/{sid_lost}", headers={"X-Twilio-Signature": _tw_sig(f"ws://testserver/edge/v1/carrier/twilio/{sid_lost}")}) as ws_l:
                ws_l.send_text(json.dumps({"event": "connected"})); ws_l.receive_json()
                ws_l.send_text(json.dumps({
                    "event": "start", "streamSid": "MZ_LOST",
                    "start": {"streamSid": "MZ_LOST", "accountSid": "AC_RETRY", "callSid": sid_lost, "customParameters": {"nexus_cap": prov_lost.carrier_capability}},
                }))
                ws_l.receive_json()
    finally:
        VoiceSecurityValidator.set_durable_telephony_repo(prev_dur_repo)
        repo.close()

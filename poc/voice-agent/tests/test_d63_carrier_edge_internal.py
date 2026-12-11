"""D.6.3 CarrierMediaEdge internal-channel lifecycle tests (EDGE-CG-01..05).

Uses FastAPI TestClient against a stub repo (no DB, no network beyond the
in-process ASGI transport). Covers: authenticated consent_gate application,
monotonic seq + replay rejection, seq continuity across an authenticated
reconnect, duplicate internal-socket occupancy, frame binding mismatch,
oversized control frames, and disconnect cleanup.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, Optional

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from src.telephony.carrier_edge import (
    MAX_EDGE_FRAME_BYTES,
    ActiveEdgeHandle,
    CarrierEgressGate,
    CarrierMediaEdge,
    TakeoverState,
    create_carrier_edge_app,
    record_and_mint_edge_authorization,
)

SECRET = "d63-test-edge-secret-0001"
TENANT = "tenant-edge"
CARRIER = "twilio"
CALL_SID = "CA_D63_1"
EDGE_SID = "edge-d63-1"
WORKER = "worker-1"
GENERATION = 3


class _StubRepo:
    def __init__(self) -> None:
        self.consumed_nonces: set = set()
        self.audit_events: list = []

    def record_edge_authorization(self, tenant_id, nonce, **kw):
        return True, None

    def validate_edge_session(self, tenant_id, carrier, call_sid, **kw):
        if (
            tenant_id == TENANT and carrier == CARRIER and call_sid == CALL_SID
            and kw.get("edge_session_id") == EDGE_SID
            and kw.get("worker_id") == WORKER
            and int(kw.get("expected_generation") or 0) == GENERATION
        ):
            return True, None
        return False, "stub session mismatch"

    def get_stream_reservation(self, tenant_id, carrier, call_sid):
        return SimpleNamespace(
            owner_id=WORKER,
            fencing_generation=GENERATION,
            takeover_state=TakeoverState.ACTIVE_NEW.value,
        )

    def consume_edge_authorization(self, tenant_id, nonce, **kw):
        if nonce in self.consumed_nonces:
            return False, "nonce replayed"
        self.consumed_nonces.add(nonce)
        return True, None

    def record_edge_audit_event(self, *a, **kw):
        self.audit_events.append((a, kw))

    def mark_edge_socket_closed(self, *a, **kw):
        return None

    def revoke_edge_authorizations(self, *a, **kw):
        return None

    def get_edge_session(self, *a, **kw):
        return None


async def _noop_send(_txt: str) -> None:
    return None


def _setup():
    repo = _StubRepo()
    edge = CarrierMediaEdge(
        repo=repo,
        edge_node_id="edge-node-1",
        edge_auth_secret=SECRET,
        control_secret="d63-test-control-secret-0001",
    )
    gate = CarrierEgressGate(carrier=CARRIER, raw_sender=_noop_send)
    handle = ActiveEdgeHandle(
        tenant_id=TENANT, carrier=CARRIER, call_sid=CALL_SID,
        edge_session_id=EDGE_SID, fencing_generation=GENERATION, egress_gate=gate,
    )
    edge._sessions_by_id[EDGE_SID] = handle  # test-only direct registration
    app = create_carrier_edge_app(edge)
    client = TestClient(app, raise_server_exceptions=False)
    return repo, edge, handle, client


def _mint(repo: _StubRepo) -> str:
    token, _claims = record_and_mint_edge_authorization(
        repo,
        secret=SECRET,
        tenant_id=TENANT,
        carrier=CARRIER,
        call_sid=CALL_SID,
        fencing_generation=GENERATION,
        edge_session_id=EDGE_SID,
        worker_id=WORKER,
        ttl_sec=30.0,
    )
    return token


def _headers(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Nexus-Worker-Id": WORKER}


def _consent_frame(seq: int, **overrides: Any) -> str:
    payload: Dict[str, Any] = {
        "msg_type": "consent_gate",
        "tenant_id": TENANT,
        "carrier": CARRIER,
        "call_sid": CALL_SID,
        "edge_session_id": EDGE_SID,
        "generation": GENERATION,
        "seq": seq,
        "disclosure_satisfied": True,
        "recording_consent_granted": True,
    }
    payload.update(overrides)
    return json.dumps(payload)


def test_consent_gate_applies_acks_and_replay_seq_rejected() -> None:
    repo, _edge, handle, client = _setup()
    with client.websocket_connect("/edge/v1/internal/stream", headers=_headers(_mint(repo))) as ws:
        ws.send_text(_consent_frame(seq=1))
        ack = json.loads(ws.receive_text())
        assert ack["ok"] is True and ack["seq"] == 1
        assert handle.is_inbound_capture_permitted() is True
        # Replay: same seq must fail closed and drop the connection.
        ws.send_text(_consent_frame(seq=1))
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()
    # Disconnect cleanup: gate closed again, socket released, seq preserved.
    assert handle.internal_ws is None
    assert handle.disclosure_satisfied is False
    assert handle.recording_consent_granted is False
    assert handle.outbound_last_seq == 1


def test_reconnect_continues_sequence_and_duplicate_socket_rejected() -> None:
    repo, _edge, handle, client = _setup()
    with client.websocket_connect("/edge/v1/internal/stream", headers=_headers(_mint(repo))) as ws1:
        ws1.send_text(_consent_frame(seq=1))
        assert json.loads(ws1.receive_text())["ok"] is True

        # A second internal socket for the same handle must be rejected.
        dup_disconnected = False
        try:
            with client.websocket_connect(
                "/edge/v1/internal/stream", headers=_headers(_mint(repo))
            ) as ws2:
                ws2.send_text(_consent_frame(seq=2))
                try:
                    ws2.receive_text()
                except WebSocketDisconnect:
                    dup_disconnected = True
        except WebSocketDisconnect:
            dup_disconnected = True
        assert dup_disconnected is True
        assert handle.outbound_last_seq == 1, "duplicate socket must not consume receiver sequence state"

    # Authenticated reconnect with a fresh token: seq continues, replay still rejected.
    with client.websocket_connect("/edge/v1/internal/stream", headers=_headers(_mint(repo))) as ws:
        ws.send_text(_consent_frame(seq=1))
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()
    with client.websocket_connect("/edge/v1/internal/stream", headers=_headers(_mint(repo))) as ws:
        ws.send_text(_consent_frame(seq=2))
        ack = json.loads(ws.receive_text())
        assert ack["ok"] is True and ack["seq"] == 2
        assert handle.outbound_last_seq == 2


def test_seq_survives_handle_recreation_for_same_session() -> None:
    """D4: replay protection must not reset when the handle object is recreated."""
    repo, edge, handle, client = _setup()
    with client.websocket_connect("/edge/v1/internal/stream", headers=_headers(_mint(repo))) as ws:
        ws.send_text(_consent_frame(seq=1))
        assert json.loads(ws.receive_text())["ok"] is True

    # Simulate carrier-socket reconnect recreating the handle for the same
    # edge session (fresh object, outbound_last_seq reset to 0 in memory).
    import src.telephony.carrier_edge as ce

    fresh = ce.ActiveEdgeHandle(
        tenant_id=TENANT, carrier=CARRIER, call_sid=CALL_SID,
        edge_session_id=EDGE_SID, fencing_generation=GENERATION, egress_gate=handle.egress_gate,
    )
    assert fresh.outbound_last_seq == 0
    edge._sessions_by_id[EDGE_SID] = fresh

    # Replayed seq=1 on the recreated handle must still be rejected.
    with client.websocket_connect("/edge/v1/internal/stream", headers=_headers(_mint(repo))) as ws:
        ws.send_text(_consent_frame(seq=1))
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()
    # Continuing sequence is accepted.
    with client.websocket_connect("/edge/v1/internal/stream", headers=_headers(_mint(repo))) as ws:
        ws.send_text(_consent_frame(seq=2))
        assert json.loads(ws.receive_text())["ok"] is True


def test_binding_mismatch_and_oversized_control_frame_rejected() -> None:
    repo, _edge, handle, client = _setup()
    # Tenant binding mismatch in an echoed frame field fails closed.
    with client.websocket_connect("/edge/v1/internal/stream", headers=_headers(_mint(repo))) as ws:
        ws.send_text(_consent_frame(seq=1, tenant_id="tenant-other"))
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()
    assert handle.disclosure_satisfied is False

    # Authentic but oversized control frame (> MAX_EDGE_FRAME_BYTES) rejected pre-apply.
    padded = json.loads(_consent_frame(seq=1))
    padded["pad"] = "x" * (MAX_EDGE_FRAME_BYTES + 1024)
    with client.websocket_connect("/edge/v1/internal/stream", headers=_headers(_mint(repo))) as ws:
        ws.send_text(json.dumps(padded))
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()
    assert handle.disclosure_satisfied is False


def test_revocation_clears_queue_and_closes_gate() -> None:
    repo, edge, handle, client = _setup()
    handle.disclosure_satisfied = True
    handle.recording_consent_granted = True
    handle.inbound_queue.append(b"\x01\x00" * 160)
    handle.inbound_queue.append(b"\x02\x00" * 160)
    import asyncio as _asyncio

    async def _run() -> None:
        await edge.revoke_and_close_session(
            tenant_id=TENANT, carrier=CARRIER, call_sid=CALL_SID,
            edge_session_id=EDGE_SID, reason="D63_TEST_REVOKE",
        )

    _asyncio.run(_run())
    assert handle.revoked is True
    assert handle.disclosure_satisfied is False
    assert handle.recording_consent_granted is False
    assert len(handle.inbound_queue) == 0
    assert handle.is_inbound_capture_permitted() is False

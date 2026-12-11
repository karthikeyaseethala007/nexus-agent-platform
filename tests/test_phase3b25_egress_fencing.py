"""
Phase 3B.2.5 Asynchronous Media Egress Fencing Deterministic Race Suite.

Covers Scenarios A-I:
- A: Lease loss / fence before admission (zero dispatch, handler parity)
- B: Send waiting for admission rejected cleanly on fence establishment
- C: Lease loss during an active blocking send (immediate gate closure, bounded cancel/drain)
- D: Concurrent explicit stop and lease loss (idempotent cleanup, zero deadlock, single release)
- E: Send failure, send timeout, and caller cancellation clear in-flight registry cleanly
- F: Twilio and Exotel egress parity through shared MediaEgressGate
- G: Delayed transport regression (bounded shutdown & post-fence rejection)
- H: Shutdown timeout when transport ignores CancelledError (bounded exit, retains CLOSED fence, owner-checked release)
- I: Repeated/concurrent shutdown idempotency & low-cardinality Prometheus metrics verification
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any, AsyncIterator, List

import pytest

from src.core.events import VoiceEventType
from src.core.observability import GLOBAL_METRICS
from src.speech.base import BaseSTT, BaseTTS, STTResult, TTSAudioChunk
from src.telephony.media_runtime import (
    CarrierMediaSessionRunner,
    EgressGateState,
    MediaEgressGate,
)
from src.telephony.persistence import PostgresTelephonyRepository

try:
    import psycopg
except ImportError:
    psycopg = None  # type: ignore

ISO_TEST_DB = "nexus_phase3b2_test"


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
        yield TTSAudioChunk(audio_bytes=b"\x00\x00" * 160, sample_rate=16000, is_final=True)

    async def interrupt(self) -> None:
        pass

    async def close(self) -> None:
        pass


@pytest.mark.asyncio
async def test_a_lease_loss_before_admission():
    """A: Once shutdown fence is established, no new send is admitted or dispatched."""
    raw_sent: List[str] = []

    async def _raw_send(payload: str) -> None:
        raw_sent.append(payload)

    # D.6.3: renewal succeeds through the startup window (disclosure must
    # drain through transport before start completes), then fails so the
    # lease-loss fence lands before any post-start admission, as intended.
    _renew_calls = {"n": 0}

    def _renew_startup_then_fail() -> bool:
        _renew_calls["n"] += 1
        return _renew_calls["n"] <= 25

    runner = CarrierMediaSessionRunner(
        carrier="twilio",
        tenant_id="tenant-3b25-a",
        agent_id="ag-a",
        call_sid="CA_3B25_A",
        websocket_sender=_raw_send,
        stt=_StubSTT(),
        tts=_StubTTS(),
        reservation_owner_id="own-a",
        reservation_renewer=_renew_startup_then_fail,
        heartbeat_interval_sec=0.01,
    )
    await runner.start()
    # D.6.3: startup disclosure legitimately dispatched once through the gate;
    # snapshot baselines so post-start fence assertions measure only new sends.
    _handed_baseline = runner.egress_gate.handed_to_transport_count
    _rejected_baseline = runner.egress_gate.rejected_before_dispatch_count
    raw_sent.clear()
    try:
        await asyncio.wait_for(runner._close_done_event.wait(), timeout=2.0)
        assert runner.egress_gate.state == EgressGateState.CLOSED

        r_ws = await runner.websocket_sender(json.dumps({"event": "media"}))
        r_ctl = await runner.send_control_payload(json.dumps({"ack": "ok"}))
        runner.handler.stream_sid = "MZ_A"
        r_media = await runner.handler.send_media(b"\x01\x02" * 160, source_rate=16000)
        r_mark = await runner.handler.send_mark("m1")
        r_clear = await runner.handler.handle_barge_in()

        assert r_ws.admitted is False and r_ws.dispatched is False and r_ws.rejected_before_dispatch is True
        assert r_ctl.admitted is False and r_ctl.rejected_before_dispatch is True
        assert r_media is None and r_mark is None and r_clear == ""
        assert raw_sent == []
        assert runner.egress_gate.handed_to_transport_count == _handed_baseline
        assert runner.egress_gate.rejected_before_dispatch_count >= _rejected_baseline + 5
        assert runner.egress_gate.completed_after_fence_count == 0
    finally:
        await runner.close()


@pytest.mark.asyncio
async def test_b_send_waiting_for_admission_rejected_on_fence():
    """B: Hold admission lock, queue a send, establish fence, release lock -> waiting send never dispatched."""
    raw_sent: List[str] = []

    async def _raw_send(payload: str) -> None:
        raw_sent.append(payload)

    runner = CarrierMediaSessionRunner(
        carrier="twilio",
        tenant_id="tenant-3b25-b",
        agent_id="ag-b",
        call_sid="CA_3B25_B",
        websocket_sender=_raw_send,
        stt=_StubSTT(),
        tts=_StubTTS(),
        reservation_owner_id="own-b",
    )
    await runner.start()
    # D.6.3: startup disclosure legitimately dispatches through the egress
    # gate. Snapshot counters and clear the capture so assertions below measure
    # only the post-start waiting send under test.
    _handed_baseline = runner.egress_gate.handed_to_transport_count
    _rejected_baseline = runner.egress_gate.rejected_before_dispatch_count
    raw_sent.clear()
    try:
        # Hold admission lock externally before queueing a send
        await runner.egress_gate._admission_lock.acquire()
        waiting_task = asyncio.create_task(runner.websocket_sender('{"event":"media","seq":1}'))
        await asyncio.sleep(0.02)  # allow waiting_task to reach _admission_lock.acquire()
        assert raw_sent == []
        assert runner.egress_gate.in_flight_count == 0

        # Establish lease-loss shutdown fence BEFORE releasing admission lock
        runner._begin_shutdown_sync(reason="RESERVATION_LEASE_LOST", lease_lost=True)
        assert runner.egress_gate.state == EgressGateState.CLOSING

        runner.egress_gate._admission_lock.release()
        send_res = await asyncio.wait_for(waiting_task, timeout=1.0)

        assert send_res.admitted is False
        assert send_res.dispatched is False
        assert send_res.completed is False
        assert send_res.rejected_before_dispatch is True
        assert runner.egress_gate.rejected_before_dispatch_count == _rejected_baseline + 1
        assert runner.egress_gate.handed_to_transport_count == _handed_baseline
        assert raw_sent == []
    finally:
        if runner.egress_gate._admission_lock.locked():
            runner.egress_gate._admission_lock.release()
        await runner.close()


@pytest.mark.asyncio
async def test_c_lease_loss_during_active_send_cancels_within_bound():
    """C: Active blocking transport send is tracked, cancelled/drained within bound on lease loss; new sends rejected."""
    entered_transport = asyncio.Event()
    never_finish = asyncio.Event()
    raw_dispatched: List[str] = []
    allow_renew = True
    renew_called = asyncio.Event()

    # D.6.3: blocking applies only to the post-start send under test; the
    # disclosure egress during start must pass through so startup completes.
    block_enabled = {"on": False}

    async def _blocking_transport(payload: str) -> None:
        if not block_enabled["on"]:
            return
        raw_dispatched.append(payload)
        entered_transport.set()
        await never_finish.wait()

    def _renew() -> bool:
        renew_called.set()
        return allow_renew

    runner = CarrierMediaSessionRunner(
        carrier="twilio",
        tenant_id="tenant-3b25-c",
        agent_id="ag-c",
        call_sid="CA_3B25_C",
        websocket_sender=_blocking_transport,
        stt=_StubSTT(),
        tts=_StubTTS(),
        reservation_owner_id="own-c",
        reservation_renewer=_renew,
        heartbeat_interval_sec=0.015,
        cleanup_timeout_sec=0.3,
        egress_send_timeout_sec=5.0,
        egress_drain_timeout_sec=0.15,
    )
    await runner.start()
    block_enabled["on"] = True
    _handed_baseline = runner.egress_gate.handed_to_transport_count  # disclosure dispatched once at startup
    try:
        send1_task = asyncio.create_task(runner.websocket_sender('{"event":"media","id":1}'))
        await asyncio.wait_for(entered_transport.wait(), timeout=1.0)
        assert runner.egress_gate.in_flight_count == 1
        assert runner.egress_gate.handed_to_transport_count == _handed_baseline + 1

        # Trigger lease loss while send1 is actively blocked inside transport
        allow_renew = False
        await asyncio.wait_for(runner.wait_for_closure(), timeout=2.0)
        assert runner.egress_gate.state in (EgressGateState.CLOSING, EgressGateState.CLOSED)

        # Any later send after fence must be rejected before dispatch
        send2_res = await runner.websocket_sender('{"event":"media","id":2}')
        assert send2_res.admitted is False and send2_res.dispatched is False and send2_res.rejected_before_dispatch is True

        await asyncio.wait_for(runner._close_done_event.wait(), timeout=2.0)
        send1_res = await asyncio.wait_for(send1_task, timeout=1.0)
        assert send1_res.admitted is True
        assert send1_res.dispatched is True
        assert send1_res.cancelled is True
        assert send1_res.completed is False
        assert runner.egress_gate.in_flight_at_shutdown_count == 1
        assert runner.egress_gate.in_flight_count == 0
        assert runner.egress_gate.state == EgressGateState.CLOSED
        assert len(raw_dispatched) == 1
        assert runner.egress_gate.completed_after_fence_count == 0
    finally:
        never_finish.set()
        await runner.close()


@pytest.mark.asyncio
async def test_d_concurrent_stop_and_lease_loss_single_idempotent_cleanup():
    """D: Concurrent explicit carrier stop + lease loss runs cleanup exactly once with zero deadlock or duplicate release."""
    entered = asyncio.Event()
    gate_block = asyncio.Event()
    hb_sync = asyncio.Event()
    hb_release = asyncio.Event()
    releases: List[str] = []

    # D.6.3: slow/blocking behavior applies only after startup completes;
    # disclosure egress during start passes through immediately.
    block_enabled = {"on": False}

    async def _slow_transport(_payload: str) -> None:
        if not block_enabled["on"]:
            return
        entered.set()
        await gate_block.wait()

    async def _renew() -> bool:
        hb_sync.set()
        await hb_release.wait()
        return False

    runner = CarrierMediaSessionRunner(
        carrier="exotel",
        tenant_id="tenant-3b25-d",
        agent_id="ag-d",
        call_sid="CA_3B25_D",
        websocket_sender=_slow_transport,
        stt=_StubSTT(),
        tts=_StubTTS(),
        reservation_owner_id="own-d",
        reservation_renewer=_renew,
        reservation_releaser=lambda: releases.append("own-d") or True,
        heartbeat_interval_sec=0.01,
        egress_drain_timeout_sec=0.1,
    )
    await runner.start()
    block_enabled["on"] = True
    send_t = asyncio.create_task(runner.websocket_sender('{"event":"media"}'))
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    await asyncio.wait_for(hb_sync.wait(), timeout=1.0)

    hb_release.set()
    stop_res, _ = await asyncio.wait_for(
        asyncio.gather(
            runner.handle_ws_message(json.dumps({"event": "stop"})),
            runner.close(reason="CARRIER_STOP"),
        ),
        timeout=2.0,
    )
    await asyncio.wait_for(runner._close_done_event.wait(), timeout=2.0)
    await asyncio.wait_for(send_t, timeout=1.0)

    assert stop_res is not None
    assert runner._cleanup_runs == 1
    assert releases == ["own-d"]
    assert runner.egress_gate.state == EgressGateState.CLOSED
    assert runner.egress_gate.in_flight_count == 0


@pytest.mark.asyncio
async def test_e_send_failure_timeout_and_cancellation_clears_registry():
    """E: Transport exceptions, send timeouts, and task cancellation always clear _in_flight; closed gate stays closed."""
    mode = {"kind": "exc"}
    entered_cancel = asyncio.Event()
    hold_cancel = asyncio.Event()

    async def _flaky_transport(_payload: str) -> None:
        if mode["kind"] == "exc":
            raise RuntimeError("socket error sk-or-v1-secret")
        if mode["kind"] == "timeout":
            await asyncio.sleep(5.0)
        if mode["kind"] == "cancel":
            entered_cancel.set()
            await hold_cancel.wait()

    gate = MediaEgressGate(
        carrier="twilio",
        raw_sender=_flaky_transport,
        session_active_check=lambda: True,
        send_timeout_sec=0.04,
        drain_timeout_sec=0.1,
    )

    # 1. Sender exception
    r_exc = await gate.send('{"a":1}')
    assert r_exc.failed is True and r_exc.completed is False and gate.in_flight_count == 0
    assert gate.failed_count == 1

    # 2. Send timeout
    mode["kind"] = "timeout"
    r_to = await gate.send('{"a":2}')
    assert r_to.timed_out is True and r_to.completed is False and gate.in_flight_count == 0
    assert gate.timed_out_count == 1

    # 3. Caller cancellation of active send
    mode["kind"] = "cancel"
    t_cancel = asyncio.create_task(gate.send('{"a":3}'))
    await asyncio.wait_for(entered_cancel.wait(), timeout=1.0)
    assert gate.in_flight_count == 1
    t_cancel.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_cancel
    await asyncio.sleep(0.01)
    assert gate.in_flight_count == 0

    # 4. Closing gate drains and never reopens
    await gate.close_and_drain(reason="EXPLICIT_CLOSE", timeout_sec=0.1)
    assert gate.state == EgressGateState.CLOSED
    r_closed = await gate.send('{"a":4}')
    assert r_closed.rejected_before_dispatch is True and r_closed.admitted is False


@pytest.mark.asyncio
async def test_f_twilio_and_exotel_parity_through_shared_egress_gate():
    """F: Both Twilio (media/mark/clear/pump) and Exotel (media/CLEAR/pump) share MediaEgressGate with zero bypass."""
    for carrier in ("twilio", "exotel"):
        sent: List[str] = []

        async def _send(msg: str, buf=sent) -> None:
            buf.append(msg)

        runner = CarrierMediaSessionRunner(
            carrier=carrier,
            tenant_id=f"tenant-{carrier}",
            agent_id="ag-parity",
            call_sid=f"CA_PAR_{carrier}",
            websocket_sender=_send,
            stt=_StubSTT(),
            tts=_StubTTS(),
            reservation_owner_id=f"own-{carrier}",
        )
        await runner.start()
        try:
            # Start protocol stream normally
            start_evt = (
                {"event": "start", "streamSid": f"MZ_{carrier}", "start": {"callSid": f"CA_PAR_{carrier}"}}
                if carrier == "twilio"
                else {"event": "start", "callSid": f"CA_PAR_{carrier}"}
            )
            await runner.handle_ws_message(json.dumps(start_evt))

            # Verify outbound audio + barge-in clear go through shared gate while OPEN
            runner.enqueue_agent_audio(b"\x01\x02" * 240, source_sample_rate=24000)
            await runner.drain_queues(timeout_sec=0.5)
            clear_pkt = await runner.trigger_barge_in()
            assert clear_pkt != ""
            assert runner.egress_gate.completed_total_count >= 2
            if carrier == "twilio":
                mark_pkt = await runner.handler.send_mark("sync-1")
                assert mark_pkt is not None
            else:
                # Verify Exotel 320-byte framing alignment preserved
                media_pkts = [json.loads(p) for p in sent if json.loads(p).get("event") == "media"]
                assert media_pkts
                import base64
                raw_pcm = base64.b64decode(media_pkts[0]["media"]["payload"])
                assert len(raw_pcm) % 320 == 0

            pre_fence_sent = len(sent)
            await runner.close(reason="RESERVATION_LEASE_LOST")

            # After fence: EVERY adapter path rejects with zero bypass
            assert await runner.handler.send_media(b"\x03\x04" * 160, source_rate=16000) is None
            assert await runner.handler.handle_barge_in() == ""
            assert await runner.trigger_barge_in() == ""
            if carrier == "twilio":
                assert await runner.handler.send_mark("sync-2") is None
            assert len(sent) == pre_fence_sent
            assert runner.egress_gate.rejected_before_dispatch_count >= 2
        finally:
            await runner.close()


@pytest.mark.asyncio
async def test_g_delayed_transport_bounded_shutdown_and_post_fence_rejection():
    """G: Delayed transport completes cleanly if finished before timeout OR cancels deterministically; post-fence sends rejected."""
    entered = asyncio.Event()
    finish_transport = asyncio.Event()
    handed: List[str] = []

    # D.6.3: delayed/blocking behavior applies only after startup; the
    # disclosure egress during start completes immediately.
    block_enabled = {"on": False}

    async def _delayed_transport(payload: str) -> None:
        if not block_enabled["on"]:
            return
        handed.append(payload)
        entered.set()
        await finish_transport.wait()

    runner = CarrierMediaSessionRunner(
        carrier="exotel",
        tenant_id="tenant-3b25-g",
        agent_id="ag-g",
        call_sid="CA_3B25_G",
        websocket_sender=_delayed_transport,
        stt=_StubSTT(),
        tts=_StubTTS(),
        cleanup_timeout_sec=0.1,
        egress_send_timeout_sec=5.0,
        egress_drain_timeout_sec=0.08,
    )
    await runner.start()
    block_enabled["on"] = True
    _handed_baseline = runner.egress_gate.handed_to_transport_count  # disclosure dispatched once at startup
    t0 = time.monotonic()
    t_send = asyncio.create_task(runner.websocket_sender('{"event":"media","n":1}'))
    await asyncio.wait_for(entered.wait(), timeout=1.0)

    await runner.close(reason="RESERVATION_LEASE_LOST", cleanup_timeout_sec=0.08)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.8
    assert runner.egress_gate.state == EgressGateState.CLOSED
    assert runner.egress_gate.in_flight_at_shutdown_count == 1
    assert runner.egress_gate.handed_to_transport_count == _handed_baseline + 1

    # Any send attempted after fence MUST be rejected before dispatch
    r_late = await runner.websocket_sender('{"event":"media","n":2}')
    assert r_late.rejected_before_dispatch is True and r_late.dispatched is False
    assert len(handed) == 1
    finish_transport.set()
    await t_send


def test_h_uninterruptible_transport_bounds_shutdown_and_preserves_pg_ownership(isolated_pg_env_3b25=None):
    """
    H: Transport ignoring CancelledError does not deadlock shutdown; cleanup_timed_out recorded,
    gate remains CLOSED permanently, and Worker A cannot release Worker B's Postgres reservation.
    """
    if psycopg is None:
        pytest.skip("psycopg not installed")
    runtime = f"host=127.0.0.1 port=5433 user=nexus_app dbname={ISO_TEST_DB}"
    maint = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={ISO_TEST_DB}"
    try:
        repo_a = PostgresTelephonyRepository(conninfo=runtime, maintenance_conninfo=maint, pool_min_size=1, pool_max_size=2)
        repo_b = PostgresTelephonyRepository(conninfo=runtime, maintenance_conninfo=maint, pool_min_size=1, pool_max_size=2)
    except Exception as exc:
        pytest.skip(f"Isolated PostgreSQL unavailable: {exc}")

    call_sid = f"CA_3B25_H_{uuid.uuid4().hex[:8]}"
    tenant_id = "tenant-3b25-h"
    try:
        ok_a, _, _ = repo_a.acquire_stream_reservation(tenant_id, "twilio", call_sid, owner_id="own-a", ttl_sec=0.05)
        assert ok_a is True
        time.sleep(0.08)
        # Worker B claims expired reservation cleanly before Worker A finishes
        ok_b, _, _ = repo_b.acquire_stream_reservation(tenant_id, "twilio", call_sid, owner_id="own-b", ttl_sec=30.0)
        assert ok_b is True

        async def _run() -> None:
            entered = asyncio.Event()
            release_after_test = asyncio.Event()
            handed: List[str] = []

            async def _uninterruptible_transport(payload: str) -> None:
                handed.append(payload)
                entered.set()
                while not release_after_test.is_set():
                    try:
                        await release_after_test.wait()
                    except asyncio.CancelledError:
                        # Simulate buggy network driver swallowing CancelledError
                        await release_after_test.wait()

            runner = CarrierMediaSessionRunner(
                carrier="twilio",
                tenant_id=tenant_id,
                agent_id="ag-h",
                call_sid=call_sid,
                websocket_sender=_uninterruptible_transport,
                stt=_StubSTT(),
                tts=_StubTTS(),
                reservation_owner_id="own-a",
                reservation_releaser=lambda: repo_a.release_stream_reservation(tenant_id, "twilio", call_sid, "own-a"),
                cleanup_timeout_sec=0.08,
                egress_send_timeout_sec=5.0,
                egress_drain_timeout_sec=0.08,
            )
            await runner.start()
            bg = asyncio.create_task(runner.websocket_sender('{"event":"media","n":1}'))
            await asyncio.wait_for(entered.wait(), timeout=1.0)

            t0 = time.monotonic()
            await runner.close(reason="RESERVATION_LEASE_LOST", cleanup_timeout_sec=0.08)
            elapsed = time.monotonic() - t0
            assert elapsed < 0.8
            assert runner.egress_gate.cleanup_timed_out is True
            assert "egress.drain:TimeoutError" in runner.cleanup_errors
            assert runner.egress_gate.state == EgressGateState.CLOSED
            assert any(e.payload.get("error_code") == "EGRESS_DRAIN_TIMEOUT" for e in runner.events)

            # Gate stays closed after timeout and rejects new sends
            late_res = await runner.websocket_sender('{"event":"media","n":2}')
            assert late_res.rejected_before_dispatch is True
            assert len(handed) == 1

            release_after_test.set()
            await asyncio.wait_for(bg, timeout=1.0)

        asyncio.run(_run())
        res_b = repo_b.get_stream_reservation(tenant_id, "twilio", call_sid)
        assert res_b is not None and res_b.state == "ACTIVE" and res_b.owner_id == "own-b"
        assert repo_b.release_stream_reservation(tenant_id, "twilio", call_sid, "own-b") is True
    finally:
        repo_a.close()
        repo_b.close()


@pytest.mark.asyncio
async def test_i_repeated_and_concurrent_shutdown_idempotent_and_low_card_metrics():
    """I: Repeated & concurrent close() is strictly idempotent and Prometheus metrics avoid high-cardinality labels."""
    async def _send(_msg: str) -> None:
        pass

    runner = CarrierMediaSessionRunner(
        carrier="twilio",
        tenant_id="tenant-secret-pii-999",
        agent_id="ag-i",
        call_sid="CA_SECRET_CALL_SID_888",
        websocket_sender=_send,
        stt=_StubSTT(),
        tts=_StubTTS(),
    )
    await runner.start()
    await asyncio.gather(*(runner.close(reason="STOP") for _ in range(6)))
    await runner.close(reason="RESERVATION_LEASE_LOST")

    assert runner._cleanup_runs == 1
    assert runner.egress_gate.state == EgressGateState.CLOSED
    snap = runner.egress_metrics_snapshot()
    assert snap["gate_state"] == "CLOSED"

    prom = GLOBAL_METRICS.export_prometheus_text()
    assert "nexus_media_egress_gate_closures_total" in prom
    assert "tenant-secret-pii-999" not in prom
    assert "CA_SECRET_CALL_SID_888" not in prom

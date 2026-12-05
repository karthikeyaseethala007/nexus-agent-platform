"""Unit tests for the complete Twilio Media Streams protocol handler.

Covers all 6 documented Twilio events:
1. connected
2. start
3. media
4. dtmf
5. mark
6. stop

Also verifies:
- Sequence tracking and out-of-order detection.
- Mark emission and acknowledgment tracking.
- Clear event emission through active WebSocket on barge-in.
- Cancellation of in-flight audio generation.
"""

from __future__ import annotations

import asyncio
import base64
import json
import pytest

from src.telephony.twilio_stream_handler import TwilioMediaStreamHandler


@pytest.mark.asyncio
async def test_twilio_stream_full_lifecycle_and_sequence_tracking():
    sent_messages = []

    async def mock_ws_sender(msg: str):
        sent_messages.append(msg)

    received_frames = []
    received_dtmf = []
    received_marks = []
    is_stopped = False

    def on_frame(pcm):
        received_frames.append(pcm)

    def on_dtmf(digit):
        received_dtmf.append(digit)

    def on_mark(name):
        received_marks.append(name)

    def on_stop():
        nonlocal is_stopped
        is_stopped = True

    handler = TwilioMediaStreamHandler(
        expected_account_sid="AC12345",
        expected_call_sid="CA67890",
        websocket_sender=mock_ws_sender,
        on_audio_frame=on_frame,
        on_dtmf=on_dtmf,
        on_mark=on_mark,
        on_stop=on_stop,
        target_sample_rate=16000,
    )

    # 1. Event: connected
    msg_connected = json.dumps({"event": "connected", "protocol": "Call", "version": "1.0.0"})
    res_conn = await handler.handle_message(msg_connected)
    assert res_conn["status"] == "ok"
    assert handler.is_connected is True

    # 2. Event: start
    msg_start = json.dumps({
        "event": "start",
        "sequenceNumber": "1",
        "streamSid": "MZ_stream_001",
        "start": {
            "accountSid": "AC12345",
            "callSid": "CA67890",
            "streamSid": "MZ_stream_001",
            "tracks": ["inbound"],
            "customParameters": {"tenant": "tenant_alpha"},
        },
    })
    res_start = await handler.handle_message(msg_start)
    assert res_start["status"] == "ok"
    assert handler.is_started is True
    assert handler.stream_sid == "MZ_stream_001"

    # 3. Event: media (160 bytes mu-law = 20ms)
    dummy_mulaw = base64.b64encode(bytes([0x80] * 160)).decode("utf-8")
    msg_media = json.dumps({
        "event": "media",
        "sequenceNumber": "2",
        "streamSid": "MZ_stream_001",
        "media": {
            "track": "inbound",
            "chunk": "1",
            "timestamp": "12345",
            "payload": dummy_mulaw,
        },
    })
    res_media = await handler.handle_message(msg_media)
    assert res_media["status"] == "ok"
    assert len(received_frames) == 1
    # 160 samples resampled to 16kHz produces 320 samples (640 bytes)
    assert len(received_frames[0]) == 640

    # 4. Sequence gap detection: send sequence 5 instead of 3
    msg_media_gap = json.dumps({
        "event": "media",
        "sequenceNumber": "5",
        "streamSid": "MZ_stream_001",
        "media": {"payload": dummy_mulaw},
    })
    await handler.handle_message(msg_media_gap)
    assert handler.sequence_gaps_detected == 1

    # 5. Outbound Media Transmission
    pcm_out = b"\x00\x00" * 320  # 320 samples at 16kHz
    out_payload = await handler.send_media(pcm_out, source_rate=16000)
    assert out_payload is not None
    assert len(sent_messages) == 1
    sent_data = json.loads(sent_messages[0])
    assert sent_data["event"] == "media"
    assert sent_data["streamSid"] == "MZ_stream_001"

    # 6. Mark synchronization
    await handler.send_mark("mark_segment_1")
    assert "mark_segment_1" in handler.pending_marks

    # Twilio returns mark
    msg_mark = json.dumps({
        "event": "mark",
        "sequenceNumber": "6",
        "streamSid": "MZ_stream_001",
        "mark": {"name": "mark_segment_1"},
    })
    await handler.handle_message(msg_mark)
    assert "mark_segment_1" not in handler.pending_marks
    assert "mark_segment_1" in handler.acknowledged_marks
    assert len(received_marks) == 1

    # 7. DTMF event
    msg_dtmf = json.dumps({
        "event": "dtmf",
        "sequenceNumber": "7",
        "streamSid": "MZ_stream_001",
        "dtmf": {"digit": "5", "track": "inbound"},
    })
    await handler.handle_message(msg_dtmf)
    assert len(received_dtmf) == 1
    assert received_dtmf[0] == "5"

    # 8. Barge-in / Interruption: sends clear packet and cancels audio tasks
    cancelled = False

    def cancel_task():
        nonlocal cancelled
        cancelled = True

    handler.register_cancellation_callback(cancel_task)
    clear_msg = await handler.handle_barge_in()
    assert cancelled is True
    assert handler.stale_audio_canceled is True
    clear_data = json.loads(clear_msg)
    assert clear_data["event"] == "clear"
    assert clear_data["streamSid"] == "MZ_stream_001"

    # 9. Stop event
    msg_stop = json.dumps({
        "event": "stop",
        "sequenceNumber": "8",
        "streamSid": "MZ_stream_001",
        "stop": {"accountSid": "AC12345", "callSid": "CA67890"},
    })
    await handler.handle_message(msg_stop)
    assert is_stopped is True
    assert handler.is_stopped is True


@pytest.mark.asyncio
async def test_twilio_stream_account_mismatch_rejection():
    handler = TwilioMediaStreamHandler(
        expected_account_sid="AC_TRUSTED",
        expected_call_sid="CA_TRUSTED",
    )
    # Tampered accountSid in start event
    tampered_start = json.dumps({
        "event": "start",
        "start": {
            "accountSid": "AC_ATTACKER",
            "callSid": "CA_TRUSTED",
            "streamSid": "MZ_1",
        },
    })
    res = await handler.handle_message(tampered_start)
    assert res["status"] == "error"
    assert res["error"] == "ACCOUNT_SID_MISMATCH"
    assert handler.is_started is False

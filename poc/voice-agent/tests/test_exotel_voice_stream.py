"""Unit tests for the Exotel AgentStream / Voicebot bidirectional WebSocket protocol handler."""

from __future__ import annotations

import asyncio
import base64
import json
import pytest

from src.telephony.exotel_stream_handler import ExotelVoiceStreamHandler


@pytest.mark.asyncio
async def test_exotel_voice_stream_lifecycle_and_320_byte_alignment():
    sent_messages = []

    async def mock_ws_sender(msg: str):
        sent_messages.append(msg)

    received_audio_chunks = []
    received_dtmf = []
    is_stopped = False

    def on_audio(pcm):
        received_audio_chunks.append(pcm)

    def on_dtmf(digit):
        received_dtmf.append(digit)

    def on_stop():
        nonlocal is_stopped
        is_stopped = True

    handler = ExotelVoiceStreamHandler(
        sample_rate=16000,
        websocket_sender=mock_ws_sender,
        on_audio_frame=on_audio,
        on_dtmf=on_dtmf,
        on_stop=on_stop,
    )

    # 1. connected event
    res_conn = await handler.handle_message(json.dumps({"event": "connected"}))
    assert res_conn["status"] == "ok"
    assert handler.is_connected is True

    # 2. start event
    res_start = await handler.handle_message(json.dumps({
        "event": "start",
        "callSid": "exo_call_555",
        "customParameters": {"tenant": "tenant_in"},
    }))
    assert res_start["status"] == "ok"
    assert handler.is_started is True
    assert handler.call_sid == "exo_call_555"

    # 3. media event: Exotel streams raw 16-bit PCM in Base64 (e.g. 640 bytes = 20ms at 16kHz)
    dummy_pcm = b"\x01\x00" * 320
    b64_in = base64.b64encode(dummy_pcm).decode("utf-8")
    res_media = await handler.handle_message(json.dumps({
        "event": "media",
        "media": {"payload": b64_in},
    }))
    assert res_media["status"] == "ok"
    assert len(received_audio_chunks) == 1
    assert len(received_audio_chunks[0]) == 640

    # 4. Outbound media with 320-byte alignment constraint enforcement
    # Sending 500 bytes (not multiple of 320): must be padded to 640 bytes
    unaligned_pcm = b"\x00" * 500
    out_payload = await handler.send_media(unaligned_pcm, source_rate=16000)
    assert out_payload is not None
    sent_obj = json.loads(out_payload)
    decoded_sent = base64.b64decode(sent_obj["media"]["payload"])
    assert len(decoded_sent) % 320 == 0
    assert len(decoded_sent) == 640

    # 5. DTMF event
    res_dtmf = await handler.handle_message(json.dumps({
        "event": "dtmf",
        "digit": "9",
    }))
    assert res_dtmf["status"] == "ok"
    assert received_dtmf == ["9"]

    # 6. Interruption: sends official Exotel CLEAR packet
    cancelled = False

    def cancel_speech():
        nonlocal cancelled
        cancelled = True

    handler.register_cancellation_callback(cancel_speech)
    clear_msg = await handler.handle_barge_in()
    assert cancelled is True
    clear_obj = json.loads(clear_msg)
    assert clear_obj["event"] == "CLEAR"

    # 7. stop event
    res_stop = await handler.handle_message(json.dumps({"event": "stop"}))
    assert res_stop["status"] == "ok"
    assert is_stopped is True
    assert handler.is_stopped is True

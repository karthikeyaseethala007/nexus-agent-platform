"""
Stage 2 — Step 2M: Deepgram Transport Failure Handling Tests (Offline)
Covers send/receive/disconnect/reconnect/cancellation/malformed JSON/billing invariants.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any, List
from unittest.mock import patch

import pytest
import websockets

ROOT_DIR = Path(__file__).resolve().parents[1]
VOICE_AGENT_DIR = ROOT_DIR / "poc" / "voice-agent"
if str(VOICE_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(VOICE_AGENT_DIR))

from src.core.session import VoiceEventType, VoiceSession
from src.speech.deepgram_stt import (
    DeepgramConnectionClosedError,
    DeepgramLimitExceededError,
    DeepgramSTT,
    DeepgramTransportError,
)
from src.speech.mock_speech import MockTTS


class _FakeWS:
    def __init__(self, *, send_exc: BaseException = None, recv_items: List[Any] = None):
        self.sent: List[Any] = []
        self.send_exc = send_exc
        self.recv_items = list(recv_items or [])
        self.closed = False

    async def send(self, data: Any) -> None:
        if self.send_exc is not None:
            raise self.send_exc
        self.sent.append(data)

    async def recv(self) -> Any:
        while self.recv_items:
            item = self.recv_items.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        await asyncio.sleep(0.5)
        raise websockets.ConnectionClosed(None, None)

    async def close(self) -> None:
        self.closed = True


def _make_stt() -> DeepgramSTT:
    return DeepgramSTT(
        api_key="dg-secret-never-expose",
        sample_rate=16000,
        channels=1,
        sample_width_bytes=2,
        max_audio_duration_sec=15.0,
        max_session_duration_sec=60.0,
    )


def test_01_successful_audio_send():
    stt = _make_stt()
    ws = _FakeWS()
    stt._ws = ws
    stt.is_connected = True
    stt._session_started_at = time.monotonic()

    asyncio.run(stt.push_audio(b"\x01\x02" * 100))
    assert len(ws.sent) == 1
    assert stt._total_audio_bytes == 200
    assert stt.is_connected is True


def test_02_websocket_already_closed_raises():
    stt = _make_stt()
    stt.is_connected = False
    stt._ws = None
    with pytest.raises(DeepgramConnectionClosedError, match="not connected"):
        asyncio.run(stt.push_audio(b"\x00" * 100))
    assert stt._total_audio_bytes == 0


def test_03_connection_closes_during_send():
    stt = _make_stt()
    ws = _FakeWS(send_exc=websockets.ConnectionClosed(None, None))
    stt._ws = ws
    stt.is_connected = True
    stt._session_started_at = time.monotonic()

    with pytest.raises(DeepgramConnectionClosedError, match="closed during send"):
        asyncio.run(stt.push_audio(b"\x00" * 320))
    assert stt.is_connected is False
    assert stt._ws is None
    assert stt._total_audio_bytes == 320  # conservative accounting retained


def test_04_generic_transport_exception_sanitized():
    stt = _make_stt()
    ws = _FakeWS(send_exc=OSError("raw socket error dg-secret-never-expose"))
    stt._ws = ws
    stt.is_connected = True
    stt._session_started_at = time.monotonic()

    with pytest.raises(DeepgramTransportError) as exc_info:
        asyncio.run(stt.push_audio(b"\x00" * 640))
    assert "dg-secret-never-expose" not in str(exc_info.value)
    assert "dg-secret-never-expose" not in (stt._last_failure_reason or "")
    assert stt.is_connected is False
    assert stt._total_audio_bytes == 640


def test_05_cancellation_during_send_propagates():
    stt = _make_stt()
    ws = _FakeWS(send_exc=asyncio.CancelledError())
    stt._ws = ws
    stt.is_connected = True
    stt._session_started_at = time.monotonic()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(stt.push_audio(b"\x00" * 128))
    assert stt.is_connected is False
    assert stt._total_audio_bytes == 128


def test_06_cancellation_during_receive_no_task_leak():
    async def _run():
        stt = _make_stt()
        ws = _FakeWS()
        stt._ws = ws
        stt.is_connected = True
        stt._session_started_at = time.monotonic()
        stt._receive_task = asyncio.create_task(stt._receive_loop())
        await asyncio.sleep(0.01)
        await stt.close()
        assert stt._receive_task is None
        assert stt.is_connected is False
        assert ws.closed is True

    asyncio.run(_run())


def test_07_receive_loop_unexpected_exception_surfaces_to_session():
    async def _run():
        stt = _make_stt()
        ws = _FakeWS(recv_items=[RuntimeError("Unexpected frame decode boom")])
        stt._ws = ws
        stt.is_connected = True
        stt._session_started_at = time.monotonic()

        events = []
        session = VoiceSession(
            session_id="sess-2m",
            tenant_id="tenant-2m",
            agent_id="agent-2m",
            stt=stt,
            tts=MockTTS(),
            on_event=lambda e: events.append(e),
        )
        session._is_active = True
        stt._receive_task = asyncio.create_task(stt._receive_loop())
        await session._consume_stt_stream()
        await stt.close()

        err_events = [e for e in events if e.event_type == VoiceEventType.ERROR]
        assert len(err_events) == 1
        assert err_events[0].payload["error_code"] == "STT_PROVIDER_ERROR"

    asyncio.run(_run())


def test_08_and_09_malformed_json_and_missing_alternatives_safe():
    async def _run():
        stt = _make_stt()
        valid_msg = json.dumps(
            {
                "is_final": True,
                "speech_final": True,
                "channel": {"alternatives": [{"transcript": "hello", "confidence": 0.99}]},
            }
        )
        ws = _FakeWS(
            recv_items=[
                "{not-valid-json",
                json.dumps(["unexpected-list"]),
                json.dumps({"channel": "not-a-dict"}),
                json.dumps({"channel": {"alternatives": []}}),
                valid_msg,
                # Clean server close (1000) = stream EOF after malformed frames.
                websockets.ConnectionClosed(
                    websockets.frames.Close(1000, ""), websockets.frames.Close(1000, ""), True
                ),
            ]
        )
        stt._ws = ws
        stt.is_connected = True
        stt._session_started_at = time.monotonic()
        await stt._receive_loop()
        results = [r async for r in stt.stream_results()]
        assert len(results) == 1
        assert results[0].text == "hello"

    asyncio.run(_run())


def test_10_repeated_close_is_idempotent():
    async def _run():
        stt = _make_stt()
        ws = _FakeWS()
        stt._ws = ws
        stt.is_connected = True
        await stt.close()
        await stt.close()
        await stt.close()
        assert stt.is_connected is False
        assert stt._ws is None

    asyncio.run(_run())


def test_11_and_12_reconnect_preserves_cumulative_bytes_and_session_start():
    async def _run():
        stt = _make_stt()
        ws1 = _FakeWS()
        ws2 = _FakeWS()

        async def _fake_connect(*args, **kwargs):
            return ws1 if stt._total_audio_bytes == 0 else ws2

        with patch("src.speech.deepgram_stt.websockets.connect", side_effect=_fake_connect):
            await stt.initialize()
            start_t = stt._session_started_at
            await stt.push_audio(b"\x00" * 16000)
            await stt.close()

            await asyncio.sleep(0.02)
            await stt.initialize()
            assert stt._session_started_at == start_t
            assert stt._total_audio_bytes == 16000
            await stt.push_audio(b"\x00" * 16000)
            assert stt._total_audio_bytes == 32000
            await stt.close()

    asyncio.run(_run())


def test_13_duration_cap_enforced_before_send():
    stt = _make_stt()
    ws = _FakeWS()
    stt._ws = ws
    stt.is_connected = True
    stt._session_started_at = time.monotonic()
    stt._total_audio_bytes = 470_000  # 14.6875s of 15s cap

    with pytest.raises(DeepgramLimitExceededError):
        asyncio.run(stt.push_audio(b"\x00" * 32_000))  # +1.0s > 15s
    assert all(not isinstance(x, bytes) for x in ws.sent)
    assert stt._total_audio_bytes == 470_000


def test_14_and_15_no_retry_and_no_duplicate_chunk_transmission():
    stt = _make_stt()
    attempts = {"count": 0}

    class _CountingFailWS(_FakeWS):
        async def send(self, data: Any) -> None:
            attempts["count"] += 1
            raise TimeoutError("ambiguous send timeout")

    stt._ws = _CountingFailWS()
    stt.is_connected = True
    stt._session_started_at = time.monotonic()

    with pytest.raises(DeepgramTransportError):
        asyncio.run(stt.push_audio(b"\x01" * 500))
    assert attempts["count"] == 1
    assert stt._total_audio_bytes == 500

    # Subsequent send on failed connection must fail closed without calling ws.send
    with pytest.raises(DeepgramConnectionClosedError):
        asyncio.run(stt.push_audio(b"\x01" * 500))
    assert attempts["count"] == 1

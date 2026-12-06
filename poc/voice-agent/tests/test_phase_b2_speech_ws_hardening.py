"""
Offline regression tests for Phase B Priority 2C:
- DeepgramSTT, CartesiaTTS, ElevenLabsTTS WebSocket connect/send/recv timeouts
- Explicit ConnectionClosed propagation (no silent swallow) and socket/task cleanup
- asyncio.CancelledError propagation and ElevenLabs interrupt protocol signaling
"""

from __future__ import annotations

import asyncio
import json

import pytest
import websockets
from websockets.frames import Close

from src.speech.cartesia_tts import CartesiaTTS
from src.speech.deepgram_stt import (
    DeepgramConnectionClosedError,
    DeepgramSTT,
    DeepgramTransportError,
)
from src.speech.elevenlabs_tts import ElevenLabsTTS


def _closed_exc() -> websockets.ConnectionClosedError:
    return websockets.ConnectionClosedError(Close(1006, "abnormal closure"), None)


class _HangingConnect:
    async def __aenter__(self):
        await asyncio.sleep(10)

    async def __aexit__(self, *args):
        return False

    def __await__(self):
        return asyncio.sleep(10).__await__()


class _MockWS:
    def __init__(self, *, send_exc=None, recv_exc=None, recv_items=None, hang_send=False, hang_recv=False):
        self.send_exc = send_exc
        self.recv_exc = recv_exc
        self.recv_items = list(recv_items or [])
        self.hang_send = hang_send
        self.hang_recv = hang_recv
        self.sent = []
        self.closed = False

    async def send(self, data):
        if self.hang_send:
            await asyncio.sleep(10)
        if self.send_exc is not None:
            raise self.send_exc
        self.sent.append(data)

    async def recv(self):
        if self.hang_recv:
            await asyncio.sleep(10)
        if self.recv_items:
            return self.recv_items.pop(0)
        if self.recv_exc is not None:
            raise self.recv_exc
        await asyncio.sleep(10)

    async def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_deepgram_connect_send_recv_timeouts_and_disconnect_propagation(monkeypatch):
    # 1. Connect timeout
    monkeypatch.setattr("src.speech.deepgram_stt.websockets.connect", lambda *a, **kw: asyncio.sleep(10))
    stt = DeepgramSTT(api_key="dg-test", connect_timeout_sec=0.05)
    with pytest.raises(DeepgramTransportError):
        await stt.initialize()
    assert stt.is_connected is False

    # 2. Send timeout + cleanup
    ws_hang_send = _MockWS(hang_send=True)

    async def _connect_send(*a, **kw):
        return ws_hang_send

    monkeypatch.setattr("src.speech.deepgram_stt.websockets.connect", _connect_send)
    stt_send = DeepgramSTT(api_key="dg-test", send_timeout_sec=0.05, recv_timeout_sec=1.0)
    await stt_send.initialize()
    with pytest.raises(DeepgramTransportError, match="timed out"):
        await stt_send.push_audio(b"\x00\x01" * 16)
    assert ws_hang_send.closed is True
    assert stt_send.is_connected is False

    # 3. Receive ConnectionClosed -> propagates via stream_results
    ws_closed_recv = _MockWS(recv_exc=_closed_exc())

    async def _connect_closed(*a, **kw):
        return ws_closed_recv

    monkeypatch.setattr("src.speech.deepgram_stt.websockets.connect", _connect_closed)
    stt_closed = DeepgramSTT(api_key="dg-test", recv_timeout_sec=0.5)
    await stt_closed.initialize()
    with pytest.raises(DeepgramConnectionClosedError):
        async for _ in stt_closed.stream_results():
            pass
    await stt_closed.close()

    # 4. Receive timeout -> propagates via stream_results
    ws_hang_recv = _MockWS(hang_recv=True)

    async def _connect_hang_recv(*a, **kw):
        return ws_hang_recv

    monkeypatch.setattr("src.speech.deepgram_stt.websockets.connect", _connect_hang_recv)
    stt_rto = DeepgramSTT(api_key="dg-test", recv_timeout_sec=0.05)
    await stt_rto.initialize()
    with pytest.raises(DeepgramTransportError, match="timed out"):
        async for _ in stt_rto.stream_results():
            pass
    await stt_rto.close()


@pytest.mark.asyncio
async def test_cartesia_timeouts_disconnect_and_cancellation_cleanup(monkeypatch):
    # 1. Connect timeout
    monkeypatch.setattr("src.speech.cartesia_tts.websockets.connect", lambda *a, **kw: asyncio.sleep(10))
    tts = CartesiaTTS(api_key="cart-test", connect_timeout_sec=0.05)
    with pytest.raises(ConnectionError):
        await tts.initialize()

    # 2. Send timeout
    ws_send_to = _MockWS(hang_send=True)
    monkeypatch.setattr("src.speech.cartesia_tts.websockets.connect", lambda *a, **kw: asyncio.sleep(0, result=ws_send_to))
    tts_st = CartesiaTTS(api_key="cart-test", send_timeout_sec=0.05)
    await tts_st.initialize()
    with pytest.raises(TimeoutError):
        async for _ in tts_st.synthesize_stream("hello"):
            pass
    assert ws_send_to.closed is True

    # 3. Recv timeout
    ws_recv_to = _MockWS(hang_recv=True)
    monkeypatch.setattr("src.speech.cartesia_tts.websockets.connect", lambda *a, **kw: asyncio.sleep(0, result=ws_recv_to))
    tts_rt = CartesiaTTS(api_key="cart-test", recv_timeout_sec=0.05)
    await tts_rt.initialize()
    with pytest.raises(TimeoutError):
        async for _ in tts_rt.synthesize_stream("hello"):
            pass
    assert ws_recv_to.closed is True

    # 4. ConnectionClosed propagates instead of silent empty stream
    ws_disc = _MockWS(recv_exc=_closed_exc())
    monkeypatch.setattr("src.speech.cartesia_tts.websockets.connect", lambda *a, **kw: asyncio.sleep(0, result=ws_disc))
    tts_disc = CartesiaTTS(api_key="cart-test")
    await tts_disc.initialize()
    with pytest.raises(ConnectionError):
        async for _ in tts_disc.synthesize_stream("hello"):
            pass
    assert ws_disc.closed is True

    # 5. CancelledError propagates
    ws_cancel = _MockWS(recv_exc=asyncio.CancelledError())
    monkeypatch.setattr("src.speech.cartesia_tts.websockets.connect", lambda *a, **kw: asyncio.sleep(0, result=ws_cancel))
    tts_cancel = CartesiaTTS(api_key="cart-test")
    await tts_cancel.initialize()
    with pytest.raises(asyncio.CancelledError):
        async for _ in tts_cancel.synthesize_stream("hello"):
            pass
    await tts_cancel.close()
    assert ws_cancel.closed is True


@pytest.mark.asyncio
async def test_elevenlabs_timeouts_disconnect_cancellation_and_interrupt(monkeypatch):
    # 1. Connect timeout
    monkeypatch.setattr("src.speech.elevenlabs_tts.websockets.connect", lambda *a, **kw: asyncio.sleep(10))
    el = ElevenLabsTTS(api_key="el-test", connect_timeout_sec=0.05)
    with pytest.raises(ConnectionError):
        await el.initialize()

    # 2. ConnectionClosed propagates
    ws_disc = _MockWS(recv_exc=_closed_exc())
    monkeypatch.setattr("src.speech.elevenlabs_tts.websockets.connect", lambda *a, **kw: asyncio.sleep(0, result=ws_disc))
    el_disc = ElevenLabsTTS(api_key="el-test")
    await el_disc.initialize()
    with pytest.raises(ConnectionError):
        async for _ in el_disc.synthesize_stream("hello"):
            pass
    assert ws_disc.closed is True

    # 3. Recv timeout
    ws_rto = _MockWS(hang_recv=True)
    monkeypatch.setattr("src.speech.elevenlabs_tts.websockets.connect", lambda *a, **kw: asyncio.sleep(0, result=ws_rto))
    el_rto = ElevenLabsTTS(api_key="el-test", recv_timeout_sec=0.05)
    await el_rto.initialize()
    with pytest.raises(TimeoutError):
        async for _ in el_rto.synthesize_stream("hello"):
            pass
    assert ws_rto.closed is True

    # 4. interrupt() sends EOS {"text": ""} per ElevenLabs protocol and close() cleans up
    ws_ok = _MockWS()
    monkeypatch.setattr("src.speech.elevenlabs_tts.websockets.connect", lambda *a, **kw: asyncio.sleep(0, result=ws_ok))
    el_ok = ElevenLabsTTS(api_key="el-test")
    await el_ok.initialize()
    await el_ok.interrupt()
    assert json.loads(ws_ok.sent[-1]) == {"text": ""}
    await el_ok.close()
    assert ws_ok.closed is True

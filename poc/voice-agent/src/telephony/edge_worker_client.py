"""
Authenticated worker-side client for the CarrierMediaEdge internal channel.

Implements the worker half of `/edge/v1/internal/stream` (D.6.3 EDGE-CG-01):

- Connects with a short-lived, one-time HMAC edge authorization token minted
  and nonce-recorded by `record_and_mint_edge_authorization`. The token is
  sent only in the `Authorization: Bearer` header (query-string tokens are
  rejected by the edge) together with `X-Nexus-Worker-Id`; it is never
  logged, stored on the instance beyond the connect call, or echoed in
  exceptions.
- Because the token is single-use, each `connect()` obtains a fresh token
  from `token_provider` when one is supplied.
- `send_control(payload)` is the async `edge_control_sender` callable shape
  expected by `CarrierMediaSessionRunner.sync_edge_consent_gate`, which
  owns consent payload construction and monotonic sequencing. The client
  deliberately does not generate or reset sequence numbers: per the edge
  replay rule, `outbound_last_seq` stays monotonic for the lifetime of an
  edge handle across reconnects, so a reconnecting producer must continue
  its sequence rather than restart at zero.
- Inbound `audio` frames from the edge are decoded and forwarded to
  `on_audio_frame(pcm_bytes, sample_rate)`; `stop` frames go to `on_stop`.
  Malformed frames are counted and dropped without crashing the recv loop.

This client is the legitimate consent-gate producer transport: consent can
only be granted over this authenticated channel by the authorized worker.
External callers and carrier media messages have no path to `send_control`.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import logging
from typing import Any, Awaitable, Callable, Optional, Union

import websockets

logger = logging.getLogger("nexus.telephony.edge_worker_client")

AudioFrameCallback = Callable[[bytes, int], Union[None, Awaitable[None]]]
TokenProvider = Callable[[], Union[str, Awaitable[str]]]


class EdgeInternalWorkerClient:
    """Worker-side authenticated client for one CarrierMediaEdge internal socket."""

    def __init__(
        self,
        url: str,
        worker_id: str,
        *,
        token: Optional[str] = None,
        token_provider: Optional[TokenProvider] = None,
        on_audio_frame: Optional[AudioFrameCallback] = None,
        on_stop: Optional[Callable[[], Union[None, Awaitable[None]]]] = None,
        ws: Any = None,
        connect_timeout_sec: float = 10.0,
        initial_seq: int = 0,
        tenant_id: Optional[str] = None,
        carrier: Optional[str] = None,
        call_sid: Optional[str] = None,
        edge_session_id: Optional[str] = None,
        generation: Optional[int] = None,
    ) -> None:
        clean_url = (url or "").strip()
        clean_worker = (worker_id or "").strip()
        if not clean_url:
            raise ValueError("EdgeInternalWorkerClient requires a non-empty url.")
        if not clean_worker:
            raise ValueError("EdgeInternalWorkerClient requires a non-empty worker_id.")
        if token is None and token_provider is None and ws is None:
            raise ValueError(
                "EdgeInternalWorkerClient requires a token, a token_provider, or an injected websocket."
            )
        self._url = clean_url
        self._worker_id = clean_worker
        self._token = token
        self._token_provider = token_provider
        self._on_audio_frame = on_audio_frame
        self._on_stop = on_stop
        self._ws = ws
        self._recv_task: Optional[asyncio.Task[Any]] = None
        # Binding context stamped onto every outbound frame (the edge checks
        # edge_session_id + generation on all internal frames, and tenant/
        # carrier/call when present).
        self._tenant_id = tenant_id
        self._carrier = carrier
        self._call_sid = call_sid
        self._edge_session_id = edge_session_id
        self._generation = generation
        # Single sequencer for ALL outbound frames (control + audio): the
        # edge enforces one monotonic seq space per handle. Never resets
        # for the lifetime of this client; a reconnecting producer continues
        # the sequence, and the edge likewise refuses to reset it. A worker
        # that restarts its process can seed the counter from durable local
        # state via initial_seq/seed_sequence (review M-3) — without seeding,
        # the edge's restored seq floor will (fail-closed) reject seq=1.
        self._next_seq: int = max(0, int(initial_seq))
        self._send_lock = asyncio.Lock()
        self._last_inbound_seq: int = 0
        self.connect_timeout_sec = max(0.01, float(connect_timeout_sec))
        self.frames_received: int = 0
        self.audio_frames_forwarded: int = 0
        self.malformed_frames: int = 0
        self.callback_errors: int = 0

    @property
    def worker_id(self) -> str:
        return self._worker_id

    @property
    def is_connected(self) -> bool:
        return self._ws is not None and not (
            self._recv_task is not None and self._recv_task.done()
        )

    async def _resolve_token(self) -> str:
        if self._token_provider is not None:
            tok = self._token_provider()
            if inspect.isawaitable(tok):
                tok = await tok
            tok = str(tok or "").strip()
        else:
            tok = str(self._token or "").strip()
        if not tok:
            raise RuntimeError("EDGE_INTERNAL_TOKEN_MISSING")
        return tok

    async def connect(self) -> "EdgeInternalWorkerClient":
        """Opens the authenticated internal socket (fresh token per connect) and starts the recv loop."""
        if self._ws is not None and self._recv_task is not None and not self._recv_task.done():
            return self
        if self._ws is None:
            token = await self._resolve_token()
            headers = {
                "Authorization": f"Bearer {token}",
                "X-Nexus-Worker-Id": self._worker_id,
            }
            self._ws = await asyncio.wait_for(
                websockets.connect(self._url, additional_headers=headers),
                timeout=self.connect_timeout_sec,
            )
        self._start_recv_loop()
        return self

    def _start_recv_loop(self) -> None:
        # Inbound seq space is per-connection on the edge handle; reset our
        # monotonic tracker on each (re)connect.
        self._last_inbound_seq = 0
        if self._recv_task is None or self._recv_task.done():
            self._recv_task = asyncio.create_task(self._recv_loop(), name="edge-internal-recv")

    def _bind_and_sequence(self, data: dict) -> dict:
        if self._tenant_id is not None:
            data["tenant_id"] = self._tenant_id
        if self._carrier is not None:
            data["carrier"] = self._carrier
        if self._call_sid is not None:
            data["call_sid"] = self._call_sid
        if self._edge_session_id is not None:
            data["edge_session_id"] = self._edge_session_id
        if self._generation is not None:
            data["generation"] = int(self._generation)
        self._next_seq += 1
        data["seq"] = self._next_seq
        return data

    def seed_sequence(self, value: int) -> None:
        """Raises the outbound seq floor (e.g. restored from durable worker state after restart)."""
        self._next_seq = max(self._next_seq, int(value))

    @property
    def current_seq(self) -> int:
        return self._next_seq

    def set_audio_callback(self, callback: Optional[AudioFrameCallback]) -> None:
        self._on_audio_frame = callback

    def set_stop_callback(self, callback: Optional[Callable[[], Union[None, Awaitable[None]]]]) -> None:
        self._on_stop = callback

    async def send_control(self, payload: str) -> None:
        """
        Sends one control payload (e.g. a consent_gate frame) over the authenticated socket.

        JSON-object payloads are bound (tenant/carrier/call/edge_session/
        generation when configured) and re-sequenced by this client, which is
        the single seq authority for the channel; any caller-supplied `seq`
        (e.g. the runner's own counter) is overwritten with the client's.
        Monotonicity receiver-side is what matters — replays still fail closed.
        """
        if self._ws is None:
            raise RuntimeError("EDGE_INTERNAL_NOT_CONNECTED")
        try:
            data = json.loads(payload)
        except Exception as exc:
            raise ValueError("EDGE_INTERNAL_PAYLOAD_NOT_JSON_OBJECT") from exc
        if not isinstance(data, dict):
            raise ValueError("EDGE_INTERNAL_PAYLOAD_NOT_JSON_OBJECT")
        payload = json.dumps(self._bind_and_sequence(data))
        async with self._send_lock:
            await self._ws.send(payload)

    async def send_audio(self, pcm_bytes: bytes, sample_rate: int, encoding: str = "pcm16") -> str:
        """Sends one outbound PCM audio frame to the edge; returns the exact frame JSON sent."""
        if self._ws is None:
            raise RuntimeError("EDGE_INTERNAL_NOT_CONNECTED")
        frame = self._bind_and_sequence({
            "msg_type": "audio",
            "sample_rate": int(sample_rate),
            "encoding": encoding,
            "payload_b64": base64.b64encode(pcm_bytes).decode("ascii"),
        })
        text = json.dumps(frame)
        async with self._send_lock:
            await self._ws.send(text)
        return text

    # Runner `edge_control_sender` shape: the client itself is the callable.
    async def __call__(self, payload: str) -> None:
        await self.send_control(payload)

    async def _recv_loop(self) -> None:
        ws = self._ws
        if ws is None:
            return
        try:
            async for raw in ws:
                self.frames_received += 1
                await self._handle_inbound(raw)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # never log payloads or tokens
            logger.warning("edge internal recv loop ended: %s", type(exc).__name__)
        finally:
            if self._ws is ws:
                self._ws = None

    async def _handle_inbound(self, raw: Any) -> None:
        try:
            data = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
        except Exception:
            self.malformed_frames += 1
            return
        if not isinstance(data, dict):
            self.malformed_frames += 1
            return
        msg_type = str(data.get("msg_type") or "")
        if msg_type in ("audio", "stop"):
            # Binding validation (review L-3): when this client is configured
            # for a specific edge session/generation, drop frames that do not
            # belong to it instead of forwarding misrouted/stale media.
            if self._edge_session_id is not None and str(data.get("edge_session_id") or "") != self._edge_session_id:
                self.malformed_frames += 1
                return
            if self._generation is not None and data.get("generation") is not None:
                try:
                    if int(data["generation"]) != int(self._generation):
                        self.malformed_frames += 1
                        return
                except (TypeError, ValueError):
                    self.malformed_frames += 1
                    return
        if msg_type == "audio":
            # Monotonic inbound seq per connection (edge inbound_seq space).
            raw_seq = data.get("seq")
            if raw_seq is not None:
                try:
                    seq_val = int(raw_seq)
                except (TypeError, ValueError):
                    self.malformed_frames += 1
                    return
                if seq_val <= self._last_inbound_seq:
                    self.malformed_frames += 1
                    return
                self._last_inbound_seq = seq_val
            if self._on_audio_frame is None:
                return
            try:
                pcm = base64.b64decode(str(data.get("payload_b64") or ""), validate=True)
                rate = int(data.get("sample_rate") or 0)
            except Exception:
                self.malformed_frames += 1
                return
            try:
                res = self._on_audio_frame(pcm, rate)
                if inspect.isawaitable(res):
                    await res
                self.audio_frames_forwarded += 1
            except asyncio.CancelledError:
                raise
            except Exception:
                self.callback_errors += 1
            return
        if msg_type == "stop" and self._on_stop is not None:
            try:
                res = self._on_stop()
                if inspect.isawaitable(res):
                    await res
            except asyncio.CancelledError:
                raise
            except Exception:
                self.callback_errors += 1
            return
        # ack/pong and any other edge-originated control frames: drained, not acted on.

    async def close(self) -> None:
        """Cancels the recv loop and closes the socket. Safe to call repeatedly."""
        # Capture the socket before cancelling the recv loop: the loop's
        # finally block clears self._ws, which would otherwise lose the
        # reference needed to close the underlying websocket.
        ws = self._ws
        task = self._recv_task
        self._recv_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._ws = None
        if ws is not None:
            try:
                await asyncio.wait_for(ws.close(), timeout=2.0)
            except Exception:
                pass


class _EdgeHandlerFacet:
    """
    Handler-surface facet backed by the internal edge channel (D.6.3 D2-A).

    Implements the subset of the Twilio/Exotel handler interface that
    `CarrierMediaSessionRunner` uses (stream_sid, is_started/is_stopped,
    register_cancellation_callback, send_media, send_mark, handle_barge_in,
    cleanup) so a runner configured with `handler_override` can run in edge
    topology without code changes to its pump loops.
    """

    def __init__(self, transport: "EdgeInternalTransport") -> None:
        self._transport = transport
        self.stream_sid: Optional[str] = None
        self.is_started: bool = True
        self.is_stopped: bool = False
        self._cancel_callback: Optional[Callable[[], None]] = None

    def register_cancellation_callback(self, callback: Callable[[], None]) -> None:
        self._cancel_callback = callback

    async def send_media(self, pcm_bytes: bytes, source_rate: int = 16000) -> Optional[str]:
        if self.is_stopped:
            return None
        ok = await self._transport.send_outbound_audio(pcm_bytes, source_rate)
        return "edge-audio" if ok else None

    async def send_mark(self, mark_name: str) -> Optional[str]:
        if self.is_stopped:
            return None
        try:
            await self._transport.client.send_control(
                json.dumps({"msg_type": "mark", "mark": mark_name})
            )
            return "edge-mark"
        except Exception:
            return None

    async def handle_barge_in(self) -> str:
        if self._cancel_callback is not None:
            try:
                self._cancel_callback()
            except Exception:
                pass
        try:
            await self._transport.client.send_control(json.dumps({"msg_type": "clear"}))
        except Exception:
            pass
        return ""

    def cleanup(self) -> None:
        self.is_stopped = True


class EdgeInternalTransport:
    """
    Bridges a `CarrierMediaSessionRunner` to `CarrierMediaEdge` over the
    authenticated internal channel (EDGE-GAP-1 decision D2-A).

    - Outbound: the runner's guarded websocket sender receives carrier-bound
      JSON (Twilio bridge μ-law media frames, Exotel PCM media frames, or
      mark/clear/stop control). `send_carrier_text` translates media frames to
      internal `audio` frames (μ-law decoded + resampled to the edge rate for
      Twilio; PCM passed/resampled for Exotel) and control events to internal
      msg_types. Unrecognized carrier payloads (e.g. direct-path acks, which
      the edge generates itself in edge topology) are dropped and counted.
    - Inbound: edge `audio` frames are resampled to the runner's target rate
      and delivered to `runner._on_inbound_pcm16`; edge `stop` maps to the
      runner's stop signal. Wired via `attach(runner)`.
    - Consent: the runner's `edge_control_sender` should be this client
      (`sync_edge_consent_gate`); the client sequences/binds every frame.
    """

    def __init__(
        self,
        client: EdgeInternalWorkerClient,
        *,
        carrier: str,
        target_sample_rate: int,
        edge_sample_rate: int = 16000,
    ) -> None:
        self.client = client
        self.carrier = carrier.strip().lower()
        self.target_sample_rate = int(target_sample_rate)
        self.edge_sample_rate = int(edge_sample_rate)
        self.handler = _EdgeHandlerFacet(self)
        self.dropped_control_payloads: int = 0
        self.translated_audio_frames: int = 0

    def attach(self, runner: Any) -> "EdgeInternalTransport":
        """Wires edge inbound audio/stop into the runner's media entry points."""
        from src.telephony.codecs import LinearAudioResampler

        target_rate = self.target_sample_rate

        def _on_edge_audio(pcm: bytes, rate: int) -> None:
            out = pcm
            if rate and int(rate) != target_rate:
                out = LinearAudioResampler.resample_pcm16(pcm, in_rate=int(rate), out_rate=target_rate)
            runner._on_inbound_pcm16(out)

        self.client.set_audio_callback(_on_edge_audio)
        self.client.set_stop_callback(runner._on_stop_signal)
        return self

    async def connect_and_sync(self, runner: Any) -> None:
        """Connects the client, attaches inbound routing, and syncs initial consent state."""
        await self.client.connect()
        await runner.sync_edge_consent_gate()

    async def send_outbound_audio(self, pcm_bytes: bytes, source_sample_rate: int) -> bool:
        if not pcm_bytes or not self.client.is_connected:
            return False
        from src.telephony.codecs import LinearAudioResampler

        out = pcm_bytes
        if int(source_sample_rate) != self.edge_sample_rate:
            out = LinearAudioResampler.resample_pcm16(
                pcm_bytes, in_rate=int(source_sample_rate), out_rate=self.edge_sample_rate
            )
        try:
            await self.client.send_audio(out, self.edge_sample_rate)
        except Exception:
            return False
        self.translated_audio_frames += 1
        return True

    async def send_carrier_text(self, payload: str) -> None:
        """Runner `websocket_sender` shape: translate one carrier-bound payload to an internal frame."""
        from src.telephony.codecs import MuLawCodec

        try:
            data = json.loads(payload)
        except Exception:
            self.dropped_control_payloads += 1
            return
        if not isinstance(data, dict):
            self.dropped_control_payloads += 1
            return
        event = str(data.get("event") or "")
        if event == "media":
            b64 = str((data.get("media") or {}).get("payload") or "")
            if not b64:
                self.dropped_control_payloads += 1
                return
            raw = base64.b64decode(b64)
            if self.carrier == "twilio":
                pcm8k = MuLawCodec.mulaw_to_pcm16(raw)
                sent = await self.send_outbound_audio(pcm8k, 8000)
            else:
                sent = await self.send_outbound_audio(raw, self.target_sample_rate)
            if not sent:
                raise RuntimeError("EDGE_TRANSPORT_AUDIO_SEND_FAILED")
            return
        if event in ("mark", "clear", "stop"):
            internal = {"msg_type": event}
            for key in ("mark", "name"):
                if data.get(key) is not None:
                    internal[key] = data[key]
            await self.client.send_control(json.dumps(internal))
            return
        # Direct-path acks/status frames: the edge originates carrier acks
        # itself in edge topology, so these are intentionally not forwarded.
        self.dropped_control_payloads += 1

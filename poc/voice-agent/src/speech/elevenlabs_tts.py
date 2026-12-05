"""ElevenLabs Flash/Turbo v2.5 streaming text-to-speech provider adapter."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from typing import AsyncIterator, Optional

import websockets
from livekit.plugins import elevenlabs as lk_elevenlabs

from src.speech.base import BaseTTS, TTSAudioChunk
from src.speech.deepgram_stt import MissingCredentialsError


class ElevenLabsTTS(BaseTTS):
    """ElevenLabs conversational streaming TTS adapter."""

    ELEVENLABS_WSS_BASE = "wss://api.elevenlabs.io/v1/text-to-speech"

    def __init__(
        self,
        model_id: str = "eleven_turbo_v2_5",
        voice_id: str = "21m00Tcm4TlvDq8ikWAM",
        sample_rate: int = 24000,
        api_key_env: str = "ELEVENLABS_API_KEY",
        api_key: Optional[str] = None,
    ):
        self.model_id = model_id
        self.voice_id = voice_id
        self.sample_rate = sample_rate
        self.api_key_env = api_key_env
        self._api_key = api_key or os.environ.get(api_key_env)
        self.is_connected = False
        self._interrupted = False
        self._ws: Optional[websockets.WebSocketClientProtocol] = None

    def get_connection_url(self) -> str:
        return f"{self.ELEVENLABS_WSS_BASE}/{self.voice_id}/stream-input?model_id={self.model_id}"

    def to_livekit_tts(self) -> lk_elevenlabs.TTS:
        """Creates an official LiveKit Agents ElevenLabs TTS plugin instance."""
        if not self._api_key:
            raise MissingCredentialsError(provider="elevenlabs", env_var=self.api_key_env)
        return lk_elevenlabs.TTS(
            model=self.model_id,
            voice_id=self.voice_id,
            api_key=self._api_key,
        )

    async def initialize(self) -> None:
        if not self._api_key:
            raise MissingCredentialsError(provider="elevenlabs", env_var=self.api_key_env)

        url = self.get_connection_url()
        headers = {"xi-api-key": self._api_key}

        try:
            self._ws = await websockets.connect(url, additional_headers=headers)
            self.is_connected = True
            self._interrupted = False

            # Send Beginning-of-Stream (BOS) packet per ElevenLabs protocol
            bos_packet = {
                "text": " ",
                "voice_settings": {"stability": 0.5, "similarity_boost": 0.8},
                "generation_config": {"chunk_length_schedule": [120, 160, 250, 290]},
            }
            await self._ws.send(json.dumps(bos_packet))
        except Exception as e:
            self.is_connected = False
            raise ConnectionError(f"Failed to connect to ElevenLabs streaming WebSocket: {e}") from e

    async def synthesize_stream(self, text: str) -> AsyncIterator[TTSAudioChunk]:
        if not self.is_connected or not self._ws:
            return

        self._interrupted = False
        try:
            # Send text chunk
            chunk_payload = {
                "text": text + " ",
                "try_trigger_generation": True,
            }
            await self._ws.send(json.dumps(chunk_payload))

            # Send End-of-Stream (EOS) packet
            eos_payload = {"text": ""}
            await self._ws.send(json.dumps(eos_payload))

            while not self._interrupted:
                msg = await self._ws.recv()
                if isinstance(msg, str):
                    data = json.loads(msg)
                    b64_audio = data.get("audio")
                    is_final = data.get("isFinal", False)

                    if b64_audio:
                        raw_pcm = base64.b64decode(b64_audio)
                        yield TTSAudioChunk(
                            audio_bytes=raw_pcm,
                            sample_rate=self.sample_rate,
                            is_final=is_final,
                            format="pcm_s16le",
                        )
                    if is_final:
                        break
        except (websockets.ConnectionClosed, asyncio.CancelledError):
            pass

    async def interrupt(self) -> None:
        """Interrupts playback immediately."""
        self._interrupted = True

    async def close(self) -> None:
        self.is_connected = False
        self._interrupted = True
        if self._ws:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None

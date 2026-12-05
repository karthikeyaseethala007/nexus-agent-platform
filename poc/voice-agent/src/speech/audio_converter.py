"""Audio format conversion, G.711 mu-law transcoding, and WebRTC AudioFrame bridging."""

from __future__ import annotations

import math
from typing import List, Optional, Tuple

from livekit import rtc


class AudioConverter:
    """Provides high-performance audio resampling and codec conversion for telephony and WebRTC."""

    # Standard G.711 mu-law to linear PCM lookup table (14-bit expanded to 16-bit signed)
    _MULAW_TO_LINEAR_TABLE: List[int] = []

    @classmethod
    def _init_mulaw_table(cls) -> None:
        if cls._MULAW_TO_LINEAR_TABLE:
            return
        table = []
        for b in range(256):
            inv = ~b & 0xFF
            sign = inv & 0x80
            exponent = (inv >> 4) & 0x07
            mantissa = inv & 0x0F
            # Dequantize G.711 mu-law
            linear = ((mantissa << 3) + 0x84) << exponent
            linear -= 0x84
            table.append(-linear if sign else linear)
        cls._MULAW_TO_LINEAR_TABLE = table

    @classmethod
    def mulaw_to_pcm16(cls, mulaw_bytes: bytes) -> bytes:
        """Converts G.711 mu-law (8kHz PCMU) bytes to 16-bit linear signed PCM (little endian)."""
        cls._init_mulaw_table()
        table = cls._MULAW_TO_LINEAR_TABLE
        pcm_out = bytearray(len(mulaw_bytes) * 2)
        idx = 0
        for byte_val in mulaw_bytes:
            sample = table[byte_val]
            # Clamp to 16-bit signed
            sample = max(-32768, min(32767, sample))
            pcm_out[idx] = sample & 0xFF
            pcm_out[idx + 1] = (sample >> 8) & 0xFF
            idx += 2
        return bytes(pcm_out)

    @classmethod
    def pcm16_to_mulaw(cls, pcm16_bytes: bytes) -> bytes:
        """Encodes 16-bit signed linear PCM bytes to G.711 mu-law (8kHz PCMU)."""
        num_samples = len(pcm16_bytes) // 2
        mulaw_out = bytearray(num_samples)

        clip = 32635
        bias = 0x84

        for i in range(num_samples):
            # Read 16-bit little-endian sample
            sample = int.from_bytes(pcm16_bytes[i * 2 : (i + 1) * 2], byteorder="little", signed=True)
            sign = 0x80 if sample < 0 else 0
            if sample < 0:
                sample = -sample
            if sample > clip:
                sample = clip

            sample += bias
            exponent = 7
            for exp in range(7):
                if sample <= (0x100 << exp) - 1:
                    exponent = exp
                    break

            mantissa = (sample >> (exponent + 3)) & 0x0F
            byte_val = ~(sign | (exponent << 4) | mantissa) & 0xFF
            mulaw_out[i] = byte_val

        return bytes(mulaw_out)

    @classmethod
    def resample_pcm16_linear(cls, pcm_bytes: bytes, input_rate: int, output_rate: int) -> bytes:
        """Resamples single-channel 16-bit linear PCM using linear interpolation."""
        if input_rate == output_rate or not pcm_bytes:
            return pcm_bytes

        num_input_samples = len(pcm_bytes) // 2
        ratio = output_rate / input_rate
        num_output_samples = int(num_input_samples * ratio)

        input_samples = [
            int.from_bytes(pcm_bytes[i * 2 : (i + 1) * 2], byteorder="little", signed=True)
            for i in range(num_input_samples)
        ]

        output_bytes = bytearray(num_output_samples * 2)
        idx = 0
        for i in range(num_output_samples):
            orig_idx = i / ratio
            idx0 = int(orig_idx)
            idx1 = min(idx0 + 1, num_input_samples - 1)
            frac = orig_idx - idx0

            sample = int((1.0 - frac) * input_samples[idx0] + frac * input_samples[idx1])
            sample = max(-32768, min(32767, sample))
            output_bytes[idx] = sample & 0xFF
            output_bytes[idx + 1] = (sample >> 8) & 0xFF
            idx += 2

        return bytes(output_bytes)

    @classmethod
    def bytes_to_audio_frame(
        cls, pcm_bytes: bytes, sample_rate: int = 16000, num_channels: int = 1
    ) -> rtc.AudioFrame:
        """Wraps raw 16-bit PCM bytes into a LiveKit rtc.AudioFrame."""
        samples_per_channel = len(pcm_bytes) // (2 * num_channels)
        frame = rtc.AudioFrame.create(
            sample_rate=sample_rate,
            num_channels=num_channels,
            samples_per_channel=samples_per_channel,
        )
        # Copy PCM bytes into frame buffer using memoryview byte cast
        frame.data.cast("B")[:] = pcm_bytes
        return frame

    @classmethod
    def audio_frame_to_bytes(cls, frame: rtc.AudioFrame) -> bytes:
        """Extracts raw bytes from a LiveKit rtc.AudioFrame."""
        return bytes(frame.data)

    @classmethod
    def resample_livekit_frame(
        cls, frame: rtc.AudioFrame, output_rate: int
    ) -> List[rtc.AudioFrame]:
        """Resamples an rtc.AudioFrame using LiveKit's native AudioResampler."""
        if frame.sample_rate == output_rate:
            return [frame]
        resampler = rtc.AudioResampler(
            input_rate=frame.sample_rate,
            output_rate=output_rate,
            quality=rtc.AudioResamplerQuality.QUICK,
        )
        frames = resampler.push(frame)
        flushed = resampler.flush()
        return list(frames) + list(flushed)

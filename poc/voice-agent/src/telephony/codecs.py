"""ITU-T G.711 mu-law audio codec and multi-rate audio resamplers (Linear and Band-Limited)."""

from __future__ import annotations

import math
import struct
from typing import List, Tuple

# Precomputed ITU-T G.711 mu-law expansion tables
_BIAS = 0x84
_CLIP = 32635


def _build_mulaw_to_pcm_table() -> List[int]:
    table = []
    for b in range(256):
        inverted = ~b & 0xFF
        sign = inverted & 0x80
        exponent = (inverted >> 4) & 0x07
        mantissa = inverted & 0x0F
        sample = ((mantissa << 3) + _BIAS) << exponent
        sample -= _BIAS
        table.append(-sample if sign else sample)
    return table


def _pcm_sample_to_mulaw_byte(sample: int) -> int:
    sign = 0
    if sample < 0:
        sample = -sample
        sign = 0x80
    if sample > _CLIP:
        sample = _CLIP
    sample += _BIAS

    exponent = 7
    for exp, mask in enumerate([0x4000, 0x2000, 0x1000, 0x0800, 0x0400, 0x0200, 0x0100, 0x0080]):
        if sample & mask:
            exponent = 7 - exp
            break
    else:
        exponent = 0

    mantissa = (sample >> (exponent + 3)) & 0x0F
    return ~(sign | (exponent << 4) | mantissa) & 0xFF


_MULAW_TO_PCM16_TABLE = _build_mulaw_to_pcm_table()
_PCM16_TO_MULAW_TABLE = [_pcm_sample_to_mulaw_byte(i - 32768) for i in range(65536)]


class MuLawCodec:
    """High-performance pure-Python ITU-T G.711 mu-law encoder and decoder."""

    @classmethod
    def mulaw_to_pcm16(cls, mulaw_bytes: bytes) -> bytes:
        """Decodes 8kHz 8-bit mu-law audio into 8kHz 16-bit signed little-endian PCM bytes."""
        if not mulaw_bytes:
            return b""
        samples = [_MULAW_TO_PCM16_TABLE[b] for b in mulaw_bytes]
        return struct.pack(f"<{len(samples)}h", *samples)

    @classmethod
    def pcm16_to_mulaw(cls, pcm_bytes: bytes) -> bytes:
        """Encodes 8kHz 16-bit signed little-endian PCM bytes into 8kHz 8-bit mu-law bytes.
        
        Strict validation: raises ValueError on odd-length input byte arrays.
        """
        if not pcm_bytes:
            return b""
        if len(pcm_bytes) % 2 != 0:
            raise ValueError(
                f"Invalid PCM16 byte array: length {len(pcm_bytes)} is odd. "
                "Each 16-bit linear PCM sample strictly requires exactly 2 bytes."
            )
        num_samples = len(pcm_bytes) // 2
        samples = struct.unpack(f"<{num_samples}h", pcm_bytes)
        return bytes(_PCM16_TO_MULAW_TABLE[s + 32768] for s in samples)


class LinearAudioResampler:
    """Linear interpolation resampler for low-CPU environments."""

    @classmethod
    def resample_pcm16(cls, pcm_bytes: bytes, in_rate: int, out_rate: int) -> bytes:
        if in_rate == out_rate or not pcm_bytes:
            return pcm_bytes

        if len(pcm_bytes) % 2 != 0:
            raise ValueError(f"Invalid PCM16 byte array: length {len(pcm_bytes)} is odd.")

        num_in = len(pcm_bytes) // 2
        if num_in < 2:
            return pcm_bytes

        in_samples = struct.unpack(f"<{num_in}h", pcm_bytes)
        ratio = out_rate / in_rate
        num_out = int(num_in * ratio)

        out_samples = []
        for i in range(num_out):
            src_pos = i / ratio
            idx0 = int(src_pos)
            idx1 = min(idx0 + 1, num_in - 1)
            frac = src_pos - idx0
            val = int(in_samples[idx0] * (1.0 - frac) + in_samples[idx1] * frac)
            val = max(-32768, min(32767, val))
            out_samples.append(val)

        return struct.pack(f"<{len(out_samples)}h", *out_samples)


class BandLimitedAudioResampler:
    """High-fidelity windowed-sinc band-limited resampler with anti-aliasing lowpass filtering."""

    @classmethod
    def _sinc(cls, x: float) -> float:
        if abs(x) < 1e-9:
            return 1.0
        px = math.pi * x
        return math.sin(px) / px

    @classmethod
    def _blackman_harris_window(cls, n: int, length: int) -> float:
        if length <= 1:
            return 1.0
        a0 = 0.35875
        a1 = 0.48829
        a2 = 0.14128
        a3 = 0.01168
        f = (2.0 * math.pi * n) / (length - 1)
        return a0 - a1 * math.cos(f) + a2 * math.cos(2 * f) - a3 * math.cos(3 * f)

    @classmethod
    def resample_pcm16(
        cls, pcm_bytes: bytes, in_rate: int, out_rate: int, filter_half_width: int = 8
    ) -> bytes:
        """Resamples PCM16 audio using a band-limited sinc interpolation with anti-aliasing filter."""
        if in_rate == out_rate or not pcm_bytes:
            return pcm_bytes

        if len(pcm_bytes) % 2 != 0:
            raise ValueError(f"Invalid PCM16 byte array: length {len(pcm_bytes)} is odd.")

        num_in = len(pcm_bytes) // 2
        if num_in < 2:
            return pcm_bytes

        in_samples = struct.unpack(f"<{num_in}h", pcm_bytes)
        ratio = out_rate / in_rate
        num_out = int(num_in * ratio)

        # Anti-aliasing cutoff frequency: min(1.0, ratio) to cut above Nyquist of target rate
        cutoff = min(1.0, ratio)
        filter_length = 2 * filter_half_width + 1

        out_samples = []
        for i in range(num_out):
            src_pos = i / ratio
            center_idx = int(src_pos)

            acc = 0.0
            weight_sum = 0.0

            for k in range(-filter_half_width, filter_half_width + 1):
                idx = center_idx + k
                if 0 <= idx < num_in:
                    dist = (src_pos - idx) * cutoff
                    sinc_val = cls._sinc(dist)
                    win_idx = k + filter_half_width
                    win_val = cls._blackman_harris_window(win_idx, filter_length)
                    weight = sinc_val * win_val
                    acc += in_samples[idx] * weight
                    weight_sum += weight

            if weight_sum > 1e-6:
                val = int(acc / weight_sum)
            else:
                val = 0

            val = max(-32768, min(32767, val))
            out_samples.append(val)

        return struct.pack(f"<{len(out_samples)}h", *out_samples)


# Default AudioResampler aliases to LinearAudioResampler (or BandLimitedAudioResampler based on policy)
AudioResampler = LinearAudioResampler

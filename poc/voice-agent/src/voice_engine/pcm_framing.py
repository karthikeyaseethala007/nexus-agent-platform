"""
PCM16 Incremental Framing Helper & Shared TTS Stream Helpers (Phase 3C.2).

Keeps real-time TTS adapters strictly incremental (no whole-utterance synthesis buffering):
frames are emitted immediately as each network chunk crosses `frame_duration_ms` boundaries.
"""

from __future__ import annotations

from typing import List


class PCM16FrameAccumulator:
    """Slices arbitrary incoming PCM16 mono byte chunks into fixed `frame_duration_ms` frames."""

    def __init__(self, *, sample_rate: int, frame_duration_ms: int = 20, max_buffer_bytes: int = 262144) -> None:
        self.sample_rate = sample_rate
        self.frame_duration_ms = frame_duration_ms
        self.frame_bytes = ((sample_rate * frame_duration_ms) // 1000) * 2
        self.max_buffer_bytes = max_buffer_bytes
        self._buf = bytearray()

    def push(self, pcm_bytes: bytes) -> List[bytes]:
        if not pcm_bytes:
            return []
        if len(pcm_bytes) % 2 != 0:
            raise ValueError(f"Unaligned PCM16 chunk byte length {len(pcm_bytes)}.")
        if len(self._buf) + len(pcm_bytes) > self.max_buffer_bytes:
            raise BufferError(
                f"PCM16 accumulator exceeded max_buffer_bytes={self.max_buffer_bytes}."
            )
        self._buf.extend(pcm_bytes)
        out: List[bytes] = []
        while len(self._buf) >= self.frame_bytes:
            out.append(bytes(self._buf[: self.frame_bytes]))
            del self._buf[: self.frame_bytes]
        return out

    def flush_final_padded(self) -> List[bytes]:
        """Pads remaining tail (< 1 frame) with silence ONLY on terminal chunk."""
        if not self._buf:
            return []
        pad_needed = self.frame_bytes - len(self._buf)
        if pad_needed > 0:
            self._buf.extend(b"\x00" * pad_needed)
        frame = bytes(self._buf[: self.frame_bytes])
        self._buf.clear()
        return [frame]

    def clear(self) -> None:
        self._buf.clear()

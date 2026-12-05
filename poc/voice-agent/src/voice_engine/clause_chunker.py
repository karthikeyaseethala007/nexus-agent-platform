"""
Bounded Incremental Clause & Sentence Chunker for Voice TTS Streaming (Phase 3C.4D Step 2A).

Converts incremental assistant text deltas into ordered, bounded spoken clauses
without over-fragmenting into per-token TTS calls and without unbounded buffering.
Never emits empty/whitespace chunks, preserves abbreviations and numeric decimals,
tracks explicit cancellation discards, and exposes deterministic clock hooks for testing.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Callable, List, Optional


_COMMON_ABBREVIATIONS = frozenset(
    {
        "mr",
        "mrs",
        "ms",
        "dr",
        "prof",
        "sr",
        "jr",
        "st",
        "ave",
        "blvd",
        "vs",
        "etc",
        "eg",
        "ie",
        "e.g",
        "i.e",
        "u.s",
        "u.k",
        "inc",
        "ltd",
        "co",
        "corp",
        "no",
        "vol",
        "fig",
        "approx",
        "est",
    }
)

_SOFT_PUNCTUATION = frozenset({",", ";", ":", "—"})
_STRONG_PUNCTUATION = frozenset({".", "!", "?", "\n"})
_CLOSING_WRAPPERS = frozenset({'"', "'", ")", "]", "”", "’"})


@dataclass(frozen=True)
class ClauseChunkerConfig:
    """
    Documented thresholds for clause emission vs latency trade-off:
    - `min_sentence_chars`: prevents emitting 1-char artifacts ("A.", "1.") while
      allowing crisp short spoken sentences ("Yes.", "Got it.") to start TTS promptly.
    - `min_clause_chars`: prevents soft punctuation (",", ";") from generating rapid
      sub-clause TTS turns; ensures clauses carry natural prosody (~24+ chars).
    - `max_chars_without_boundary`: hard upper bound before forcing a word-boundary split
      when streamed text lacks punctuation (caps TTFA latency cleanly).
    - `max_wait_ms`: time-based staleness bound for buffered text without punctuation
      if an upstream LLM stalls mid-sentence after emitting speakable words.
    - `max_buffer_chars`: safety cap against unbounded memory growth on hostile streams.
    """

    min_sentence_chars: int = 4
    min_clause_chars: int = 24
    max_chars_without_boundary: int = 120
    max_wait_ms: float = 450.0
    max_buffer_chars: int = 2048

    def __post_init__(self) -> None:
        if self.min_sentence_chars < 1:
            raise ValueError("min_sentence_chars must be >= 1.")
        if self.min_clause_chars < self.min_sentence_chars:
            raise ValueError("min_clause_chars must be >= min_sentence_chars.")
        if self.max_chars_without_boundary < self.min_clause_chars:
            raise ValueError("max_chars_without_boundary must be >= min_clause_chars.")
        if self.max_wait_ms <= 0:
            raise ValueError("max_wait_ms must be > 0.")
        if self.max_buffer_chars < self.max_chars_without_boundary:
            raise ValueError("max_buffer_chars must be >= max_chars_without_boundary.")


@dataclass(frozen=True)
class ClauseChunk:
    sequence: int
    text: str
    reason: str
    is_final: bool = False


@dataclass(frozen=True)
class ClauseChunkerStats:
    emitted_count: int
    emitted_chars: int
    discarded_chars: int
    discard_reason: Optional[str]
    cancelled: bool
    finished: bool
    forced_buffer_splits: int


def _word_before(text: str, dot_idx: int) -> str:
    start = dot_idx - 1
    while start >= 0 and (text[start].isalnum() or text[start] == "."):
        start -= 1
    return text[start + 1 : dot_idx].lower()


def _is_non_terminal_period(text: str, idx: int) -> bool:
    """Returns True if `.` at `idx` is part of an abbreviation, initial, decimal, or ellipsis."""
    if text[idx] != ".":
        return False
    prev_ch = text[idx - 1] if idx > 0 else ""
    next_ch = text[idx + 1] if idx + 1 < len(text) else ""

    # Ellipsis `...` mid-stream
    if next_ch == ".":
        return True
    if prev_ch == "." and (idx + 1 == len(text) or text[idx + 1].isspace()):
        return False if (idx + 1 < len(text) and text[idx + 1] == "\n") else True

    # Decimal or version number e.g. 3.14, $12.50, v2.1
    if prev_ch.isdigit() and (next_ch.isdigit() or next_ch == ""):
        return True
    # List numbering like "1. "
    if idx == 1 and prev_ch.isdigit():
        return True

    word = _word_before(text, idx)
    if word in _COMMON_ABBREVIATIONS:
        return True

    # Single-letter middle initial or dotted acronym like "J. K.", "U.S.A.", "a.m."
    if len(word) == 1 and word.isalpha():
        return True
    if "." in word and all(len(part) == 1 and part.isalpha() for part in word.split(".") if part):
        return True

    return False


class ClauseSpeechChunker:
    """
    Incremental clause and sentence buffer emitting `ClauseChunk` instances in
    strict monotonic sequence order.
    """

    def __init__(
        self,
        config: Optional[ClauseChunkerConfig] = None,
        *,
        clock_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        self.config = config or ClauseChunkerConfig()
        self._clock_ns = clock_ns
        self._buffer: str = ""
        self._buffer_started_ns: Optional[int] = None
        self._sequence: int = 0
        self._emitted_chars: int = 0
        self._discarded_chars: int = 0
        self._discard_reason: Optional[str] = None
        self._cancelled: bool = False
        self._finished: bool = False
        self._forced_buffer_splits: int = 0

    def buffered_text(self) -> str:
        return self._buffer

    def stats(self) -> ClauseChunkerStats:
        return ClauseChunkerStats(
            emitted_count=self._sequence,
            emitted_chars=self._emitted_chars,
            discarded_chars=self._discarded_chars,
            discard_reason=self._discard_reason,
            cancelled=self._cancelled,
            finished=self._finished,
            forced_buffer_splits=self._forced_buffer_splits,
        )

    def feed(self, delta_text: str) -> List[ClauseChunk]:
        if self._cancelled or self._finished:
            if delta_text:
                self._discarded_chars += len(delta_text)
                if self._discard_reason is None:
                    self._discard_reason = "POST_CANCEL_OR_FINISH"
            return []
        if not delta_text:
            return []

        if self._buffer == "" and delta_text.strip() == "":
            # Do not hold leading-only whitespace past boundary unless text follows
            self._buffer = delta_text
            return []

        if self._buffer_started_ns is None and delta_text.strip():
            self._buffer_started_ns = self._clock_ns()

        self._buffer += delta_text
        emitted = self._drain_ready_clauses()

        # Hard cap enforcement against pathological unpunctuated floods
        while len(self._buffer) > self.config.max_buffer_chars:
            chunk = self._force_split_buffer(limit=self.config.max_buffer_chars, reason="max_buffer_cap")
            if chunk is None:
                break
            emitted.append(chunk)

        return emitted

    def flush_if_stale(self) -> List[ClauseChunk]:
        if self._cancelled or self._finished or not self._buffer.strip():
            return []
        if self._buffer_started_ns is None:
            return []
        elapsed_ms = (self._clock_ns() - self._buffer_started_ns) / 1_000_000.0
        if elapsed_ms < self.config.max_wait_ms:
            return []
        chunk = self._force_split_buffer(
            limit=len(self._buffer),
            reason="max_wait_timeout",
            prefer_word_boundary=True,
        )
        return [chunk] if chunk is not None else []

    def finish(self) -> List[ClauseChunk]:
        if self._cancelled:
            return []
        if self._finished:
            return []
        self._finished = True
        emitted = self._drain_ready_clauses()
        rem = re.sub(r"[ \t]+", " ", self._buffer).strip()
        self._buffer = ""
        self._buffer_started_ns = None
        if rem:
            chunk = self._make_chunk(rem, reason="stream_end", is_final=True)
            emitted.append(chunk)
        elif emitted:
            last = emitted[-1]
            emitted[-1] = ClauseChunk(
                sequence=last.sequence,
                text=last.text,
                reason=last.reason,
                is_final=True,
            )
        return emitted

    def cancel(self, reason: str = "barge_in_or_cancel") -> int:
        if self._cancelled:
            return 0
        self._cancelled = True
        dropped = len(self._buffer.strip())
        if dropped > 0:
            self._discarded_chars += dropped
            self._discard_reason = reason
        self._buffer = ""
        self._buffer_started_ns = None
        return dropped

    def _make_chunk(self, text: str, *, reason: str, is_final: bool = False) -> ClauseChunk:
        chunk = ClauseChunk(
            sequence=self._sequence,
            text=text,
            reason=reason,
            is_final=is_final,
        )
        self._sequence += 1
        self._emitted_chars += len(text)
        return chunk

    def _drain_ready_clauses(self) -> List[ClauseChunk]:
        out: List[ClauseChunk] = []
        while self._buffer:
            split_info = self._find_next_boundary(self._buffer)
            if split_info is None:
                if len(self._buffer) >= self.config.max_chars_without_boundary:
                    forced = self._force_split_buffer(
                        limit=self.config.max_chars_without_boundary,
                        reason="max_chars_no_punctuation",
                        prefer_word_boundary=True,
                    )
                    if forced is not None:
                        out.append(forced)
                        continue
                break

            cut_idx, reason = split_info
            raw_piece = self._buffer[:cut_idx]
            self._buffer = self._buffer[cut_idx:].lstrip(" \t")
            cleaned = re.sub(r"[ \t]+", " ", raw_piece).strip()
            if cleaned:
                out.append(self._make_chunk(cleaned, reason=reason, is_final=False))
            self._buffer_started_ns = self._clock_ns() if self._buffer.strip() else None
        return out

    def _find_next_boundary(self, text: str) -> Optional[tuple[int, str]]:
        n = len(text)
        for idx, ch in enumerate(text):
            if ch in _STRONG_PUNCTUATION:
                if ch == "." and _is_non_terminal_period(text, idx):
                    continue
                if ch == "." and idx + 1 >= n:
                    # Wait for following space/char to distinguish abbreviation or closing quote cleanly,
                    # unless enough sentence chars already accumulated with clear end-of-word.
                    # To avoid mis-splitting `"Dr."`, wait one lookahead char when length < min_clause_chars
                    # except on `!`, `?`, `\n`.
                    if _word_before(text, idx) in _COMMON_ABBREVIATIONS or len(_word_before(text, idx)) <= 1:
                        continue
                end_idx = idx + 1
                while end_idx < n and text[end_idx] in _CLOSING_WRAPPERS:
                    end_idx += 1
                candidate = text[:end_idx].strip()
                if len(candidate) >= self.config.min_sentence_chars or ch == "\n":
                    if candidate:
                        return end_idx, ("newline" if ch == "\n" else "sentence_boundary")
            elif ch in _SOFT_PUNCTUATION:
                # For `:`, ignore `10:30` digits
                if ch == ":" and idx > 0 and text[idx - 1].isdigit() and idx + 1 < n and text[idx + 1].isdigit():
                    continue
                end_idx = idx + 1
                candidate = text[:end_idx].strip()
                if len(candidate) >= self.config.min_clause_chars:
                    return end_idx, "clause_punctuation"
        return None

    def _force_split_buffer(
        self,
        *,
        limit: int,
        reason: str,
        prefer_word_boundary: bool = True,
    ) -> Optional[ClauseChunk]:
        if not self._buffer.strip():
            self._buffer = ""
            self._buffer_started_ns = None
            return None
        slice_end = min(len(self._buffer), limit)
        cut_idx = slice_end
        if prefer_word_boundary and slice_end < len(self._buffer) and not self._buffer[slice_end].isspace():
            ws_pos = self._buffer.rfind(" ", 0, slice_end)
            if ws_pos >= max(self.config.min_sentence_chars, slice_end // 3):
                cut_idx = ws_pos + 1
        raw_piece = self._buffer[:cut_idx]
        self._buffer = self._buffer[cut_idx:].lstrip(" \t")
        self._buffer_started_ns = self._clock_ns() if self._buffer.strip() else None
        cleaned = re.sub(r"[ \t]+", " ", raw_piece).strip()
        if not cleaned:
            return None
        self._forced_buffer_splits += 1
        return self._make_chunk(cleaned, reason=reason, is_final=False)

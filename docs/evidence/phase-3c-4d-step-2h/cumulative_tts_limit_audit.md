# Phase 3C.4D Step 2H: Cumulative Streaming TTS Character Limit Audit

**Date:** `2026-11-28`  
**Audit Result:** **`BLOCKED`** *(Cumulative per-turn 4,096-char and per-session 81,920-char limits are NOT enforced across incremental clauses)*

---

## 1. Inspected Code Paths

1. `SpeechGenerationRequest.text` ([contracts.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/contracts.py#L212)): Validates `max_length=MAX_TTS_TEXT_CHARS` (`4096`) ONLY on the initial request object passed to `open_incremental_session(base_req, ...)` (`first_clause.text`) or single-shot `synthesize_stream`.
2. `ClauseSpeechChunker` ([clause_chunker.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/clause_chunker.py#L74,L165,L208)): Maintains `self._emitted_chars`, caps ONLY the internal waiting buffer (`max_buffer_chars = 2048` triggers forced splits), and NEVER halts or rejects cumulative emitted characters across clauses in a turn!
3. `_drain_clause_to_tts_session` ([livekit_worker_integration.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/livekit_worker_integration.py#L964-L977)): Feeds `first_clause.text` and every subsequent `nxt.text` into `tts_session.send_text(...)` without any cumulative character count check.
4. `CartesiaIncrementalTTSSession.send_text` ([cartesia_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/cartesia_adapter.py#L458-L479)):
   * Computes `clean = (text_chunk or "").strip()` and sends `clean + " "` with `"continue": True` directly over WebSocket.
   * Serializes concurrent calls on `self._send_lock`, creates a fresh `CartesiaIncrementalTTSSession` instance per turn (resetting instance state on a new turn).
   * **Defects Found:**
     1. **Zero per-turn cumulative counter:** Sending 10 clauses of `1,000` chars each (`10,000` total chars `> 4,096`) succeeds silently without blocking or failing closed.
     2. **Space-append & Unicode multi-byte variance:** `clean + " "` adds 1 trailing space per clause (`+K` characters for `K` clauses), and no explicit Unicode vs UTF-8 / grapheme credit policy is checked or bounded before send.
     3. **No session-wide `81,920`-char cap & retry accumulation guard:** Neither `LiveKitVoiceEngineWorkerSession` nor `CartesiaStreamingTTS` counts characters across turns or retries against `81,920`.

---

## 2. Exact Future Remediation Requirements Before Live Step 3

Before authorizing Stage B live testing with Cartesia:
1. Track `self._cumulative_chars_sent` (under `self._send_lock`) inside `CartesiaIncrementalTTSSession` (or shared `IncrementalTTSSession` policy), counting `len(clean + " ")` conservatively before `ws.send_text(...)` and failing closed (`SpeechValidationError` / `QualificationGuardrailError`) if `self._cumulative_chars_sent + clause_len > max_turn_tts_chars` (`4096`).
2. Enforce a session-level cumulative TTS character cap (`<= 81,920` across turns & retries) inside `LiveKitVoiceEngineWorkerSession` / `SandboxGuardrailController` before opening or sending incremental TTS clauses.
3. Add explicit offline unit tests covering multi-clause overflow (`>4096`), multi-byte Unicode text, concurrent `send_text` race under `_send_lock`, barge-in cancel reset, new-turn reset, and retry cumulative accounting.

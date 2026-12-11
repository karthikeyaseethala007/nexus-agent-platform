# Phase 3C.4D Step 2A: Clause & Sentence Chunker Design

**Date:** `2026-11-28`  
**Implementation:** [clause_chunker.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/clause_chunker.py) (`ClauseSpeechChunker`, `ClauseChunkerConfig`, `ClauseChunk`, `ClauseChunkerStats`).

---

## 1. Documented Thresholds & Latency / Prosody Trade-Offs

| Parameter | Default | Trade-Off & Purpose |
| :--- | :---: | :--- |
| `min_sentence_chars` | `4` | Allows crisp short sentences (`"Yes."`, `"Done."`) to start TTS immediately while holding 1–2 character fragments (`"A."`, `"1."`). |
| `min_clause_chars` | `24` | Prevents soft punctuation (`,`, `;`, `:`, `—`) from over-fragmenting rapid sub-clauses into tiny choppy speech bursts. |
| `max_chars_without_boundary` | `120` | Bounds unpunctuated streams by forcing a split at the nearest whitespace word boundary so TTFA never stalls on run-on text. |
| `max_wait_ms` | `450.0 ms` | Explicit staleness flush (`flush_if_stale()`) for slow/stalled unpunctuated tokens via worker polling ticker (`min(50ms, max_wait_ms/4)`). |
| `max_buffer_chars` | `2048` | Hard memory bound preventing pathological continuous non-whitespace input from growing unboundedly. |

---

## 2. Safeguards Implemented

- **Abbreviations, Initialisms, & Numbers:** Preserves `Mr.`, `Mrs.`, `Dr.`, `vs.`, `etc.`, `e.g.`, `i.e.`, dotted acronyms (`U.S.A.`, `J. K.`, `a.m.`), decimals (`$3.14`), and colon timestamps (`10:30`).
- **No Empty Chunks & Monotonic Sequence:** Whitespace-only buffers are normalized/suppressed; every `ClauseChunk` carries `sequence = 0, 1, 2, ...`.
- **Stream Completion & Explicit Cancellation Accounting:** `finish()` emits valid trailing unpunctuated text (`is_final=True`). `cancel(reason)` drops remaining buffered characters cleanly, blocks post-cancel feeds, and records exact `discarded_chars` & `discard_reason` in `ClauseChunkerStats` (zero silent drops).

# Phase 3C.4D Step 2A: Open Findings Register

**Date:** `2026-11-28`

---

| Finding ID | Severity | Status | Summary |
| :--- | :---: | :--- | :--- |
| `OF-3C4D-01` | Resolved for Phase 3C.3/3C.4 Worker | **Resolved (`LiveKitVoiceEngineWorkerSession`)** | `LiveKitVoiceEngineWorkerSession._execute_streaming_voice_turn` now streams guarded OpenRouter deltas through `ClauseSpeechChunker` and single-session `IncrementalTTSSession` into `LiveKitVoiceEngineBridge` cleanly before full LLM completion. |
| `OF-3C4D-05` | Architectural Note (Protected Phase 3B) | **Documented (`src/core/livekit_worker.py`, `src/core/session.py`)** | Protected legacy Phase 3B `VoiceSession` (`src/core/session.py:252`) still invokes `execute_chat_with_fallback`; untouched per §2 protected-file prohibition. |
| `OF-3C4D-06` | Live Provider Qualification Needed | **Unverified Against Real Cartesia/ElevenLabs Cloud** | `CartesiaIncrementalTTSSession` (`continue: true` / `cancel: true`) and `ElevenLabsIncrementalTTSSession` (`/stream-input`) are verified offline against injected `_FakeTTSWS`; real multi-clause cloud WebSocket conformance must be verified during authorized live qualification. |
| `OF-3C4D-02` | Pricing Completeness | **Open (`UNKNOWN` cache_write)** | `PricingCatalogue` OpenRouter records for `openai/gpt-4o-mini`, `openai/gpt-4o`, and `qwen/qwen3-235b-a22b` still lack verified `cache_write_usd_per_m` rates (`None` / `UNKNOWN`). |
| `OF-3C4B-03` & `OF-3C4B-02` | Live Blockers | **Unprovisioned / Disabled** | `CENTRAL` OpenRouter/STT/TTS keys remain unprovisioned, live execution flags remain off, and `openai/gpt-6.2-astra-pro` stays `is_voice_certified=False`. |

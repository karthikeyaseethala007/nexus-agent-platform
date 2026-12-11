# Phase 3C.4D Step 2E: Connection-Path Audit (`OF-2D-01`)

**Date:** `2026-11-28`  
**Scope:** Full reconnaissance of live network connection entry points across `poc/voice-agent/src/` and verification of Step 2E guardrail enforcement.

---

## 1. Phase 3C `src/voice_engine/*` Connection-Path Map (Guarded)

| Component / Path | Entry Point | Upstream Network Sink | Guard Enforced Before Connect? | Granularity & Settlement |
| :--- | :--- | :--- | :---: | :--- |
| **`default_websocket_connector`** ([provider_adapters.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/provider_adapters.py#L94-L147)) | Direct WS connector | `websockets.connect(...)` | **Yes** (Dual env locks + unconsumed controller `LiveConnectionPermit` + `allow_live_execution=True` + ceiling check) | Single-use consumed permit; marks `dispatched=True` pre-dial |
| **`DeepgramStreamingSTT`** ([deepgram_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/deepgram_adapter.py#L146-L195)) | `open_stream(...)` | `execute_guarded_ws_connect` -> WS connector | **Yes** (`operation="stt_session"`, tenant match, live locks, active reservation) | Session-level (`<=300s`, `$0.0077/min` = `$0.038501` cap); `CONFIRMED` on clean close / retained `TIMEOUT`/`AMBIGUOUS` on error |
| **`CartesiaStreamingTTS`** ([cartesia_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/cartesia_adapter.py#L160-L202,L388-L450)) | `synthesize_stream(...)` & `open_incremental_session(...)` | `execute_guarded_ws_connect` -> WS connector | **Yes** (`operation="tts_stream"` / `"tts_incremental_session"`) | Turn-level (`MAX_TTS_TEXT_CHARS=4096`); unknown price fails closed (`UNKNOWN_PROVIDER_PRICE`) |
| **`ElevenLabsStreamingTTS`** ([elevenlabs_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/elevenlabs_adapter.py#L132-L176,L335-L398)) | `synthesize_stream(...)` & `open_incremental_session(...)` | `execute_guarded_ws_connect` -> WS connector | **Yes** (`operation="tts_stream"` / `"tts_incremental_session"`) | Turn-level (`MAX_TTS_TEXT_CHARS=4096`); unknown price fails closed (`UNKNOWN_PROVIDER_PRICE`) |
| **`GuardedOpenRouterAdapter` & `GuardedOpenRouterRuntime`** ([openrouter_accounting.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/openrouter_accounting.py#L1172-L1225,L1463-L1690)) | `execute_chat(...)` & `execute_stream(...)` | `_guard_dispatch_boundary` -> `OpenRouterAdapter` (`httpx.AsyncClient`) | **Yes** (`operation="llm_chat"` / `"llm_stream"`, requires active permit when `LIVE` + `GuardedOpenRouterAdapter`) | Turn-level (`is_prompt=True`); pre-dispatch `FAILED_BEFORE_DISPATCH` releases; post-dispatch failures/unknowns retain in `_retained_ambiguous_usd` |
| **`LiveKitVoiceEngineWorkerSession`** ([livekit_worker_integration.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/livekit_worker_integration.py#L365-L600,L665-L1215)) | `start()`, `_invoke_llm()`, `_execute_voice_turn()`, `_execute_streaming_voice_turn()` | STT + LLM (`GuardedOpenRouterRuntime`) + TTS | **Yes** (session-level STT permit in `start()`, guarded `_invoke_llm`, turn-level TTS permit in `_issue_tts_turn_permit`) | Cleanup releases STT slot + settles permits cleanly; `require_live_only=True` blocks `MOCK`/`INJECTED` |
| **`run_tts_qualification_benchmark`** ([benchmark_runner.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/benchmark_runner.py#L157-L246)) | Per-prompt sweep | `issue_live_connection_permit` -> `engine.synthesize_stream(...)` | **Yes** (binds permit around `synthesize_stream`) | Per-prompt reservation & dispatch-aware settlement |
| **`NexusVoiceRuntime`** ([session_manager.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/session_manager.py#L312-L325)) | `start_session(...)` | `stt.open_stream(...)` | **Yes** (inherited from guarded `DeepgramStreamingSTT.open_stream`) | Fails closed with `0` dials without active `LiveConnectionPermit` |

---

## 2. Legacy / Protected Paths Excluded from Step 3 Live Qualification

| Legacy Protected Module (Untouched Phase 3B) | Network Sink | Disposition |
| :--- | :--- | :--- |
| `src/speech/deepgram_stt.py`, `src/speech/cartesia_tts.py`, `src/speech/elevenlabs_tts.py`, `src/core/livekit_agent.py`, `src/core/livekit_worker.py` | Direct `websockets.connect` | **Protected Phase 3B files** — explicitly excluded from Step 3 live qualification (`OF-2C-02`). Step 3 uses `src/voice_engine/*` exclusively. |
| `src/core/model_adapters.py` (`OpenRouterAdapter`), `src/core/model_manager.py` (`execute_chat_with_fallback`) | `httpx.AsyncClient` | **Protected Phase 3B files** — bypassed neither by `GuardedOpenRouterRuntime` nor by `LiveKitVoiceEngineWorkerSession` (which now rejects non-`GuardedOpenRouterAdapter` in `LIVE` and delegates `_invoke_llm` to `GuardedOpenRouterRuntime`). |
| `src/tools/n8n_bridge.py`, `src/core/auth.py` (OIDC JWKS), `src/telephony/carrier_edge.py` | `urllib.request`, `httpx` | Out-of-scope for Step 3 isolated voice qualification (Step 3 excludes telephony/PSTN and unrelated tools). |

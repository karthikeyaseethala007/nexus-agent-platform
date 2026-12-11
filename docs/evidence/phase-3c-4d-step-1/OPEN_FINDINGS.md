# Phase 3C.4D Step 1: Open Findings Register

**Date:** `2026-11-28`

---

| Finding ID | Severity | Status | Summary |
| :--- | :---: | :--- | :--- |
| `OF-3C4D-01` | **High (Live Prerequisite)** | **Open — Worker Not Yet Wired to Streaming** | `LiveKitVoiceEngineWorkerSession._invoke_llm` (`livekit_worker_integration.py:515`) and `VoiceSession` (`session.py:252`) still await non-streaming `ModelManager.execute_chat_with_fallback`, buffering 100% of LLM text before TTS synthesis starts. Also requires a clause/sentence chunker between `VoiceStreamingTurnAdapter` and `CartesiaStreamingTTS` / `ElevenLabsStreamingTTS`. |
| `OF-3C4D-02` | **Medium (Pricing Completeness)** | **Open (`UNKNOWN` cache_write)** | `PricingCatalogue` OpenRouter records for `openai/gpt-4o-mini`, `openai/gpt-4o`, `qwen/qwen3-235b-a22b`, `anthropic/claude-sonnet-4.5`, `anthropic/claude-opus-4.5`, and `moonshotai/kimi-k2` have `cache_write_usd_per_m=None` (`UNKNOWN`) and direct-provider entries lack verified OpenRouter model slugs. |
| `OF-3C4D-03` | **Blocker for Live Execution** | **Open (No Live Telemetry)** | `REAL_PROVIDER_BENCHMARKS_ENABLED` & `NEXUS_PHASE3C4B_LIVE_AUTHORIZED` unset and OpenRouter `CENTRAL` sandbox credential remains unprovisioned. Zero candidate models have live TTFT/ITL/barge-in measurements. |
| `OF-3C4D-04` | **Fixed During Step 1** | **Resolved (`openrouter_accounting.py`)** | `GuardedOpenRouterRuntime` previously called `_ACTIVE_CAPTURE.reset(token)` unconditionally across async generator task boundaries (`asyncio.create_task(stream_gen.__anext__())`), raising `ValueError: Token was created in a different Context` under cancellation loops; fixed by catching `ValueError` and restoring `prev_cap`. |
| `OF-3C4B-02` | **Intact By Policy** | **Blocked (`is_voice_certified=False`)** | `openai/gpt-6.2-astra-pro` remains non-voice-certified (`is_voice_certified=False`) and blocked for real-time voice routing. |

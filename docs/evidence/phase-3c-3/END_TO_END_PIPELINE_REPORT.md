# Nexus Agent Platform — Phase 3C.3: End-to-End Isolated Audio Pipeline Report

**Date:** `2026-11-27`  
**Pipeline Path Verified:**
`Inbound LiveKit Audio -> AudioStreamingPipeline -> DeepgramStreamingSTT -> Redacted Recognition Event -> ModelManager.execute_chat_with_fallback(ChatRequest(..., is_voice=True)) -> CartesiaStreamingTTS / ElevenLabsStreamingTTS -> LiveKitVoiceEngineBridge (MediaEgressGate) -> AudioSource Publication`

---

## 1. Verified Execution Stages (§3)

1. **Inbound Capture (`push_inbound_audio` / `_feed_stt_frames`):** Incoming audio frames pass generation fencing, sequence checks, `PCM_S16LE` normalization, and bounded `input_queue` before asynchronous forwarding to `DeepgramStreamingSTT.push_frame(...)`.
2. **STT Recognition & Redaction (`_consume_stt_results`):** Partial and final transcripts pass through `redact_transcript_for_telemetry()` (`alice@example.com` -> `[REDACTED_EMAIL]`) before entering session transcripts or downstream LLM prompts.
3. **Nexus LLM Invocation (`_invoke_llm`):** Calls real `ModelManager.execute_chat_with_fallback(ChatRequest(..., is_voice=True))` racing cleanly against `turn_cancel.wait_cancelled()`. Verified with `ExecutionMode.LIVE_ONLY` + injected `BaseProviderAdapter` (`InjectedVoiceLLMAdapter`).
4. **Incremental TTS Synthesis & Fenced Publication (`_execute_voice_turn`):** Verified with BOTH `CartesiaStreamingTTS` and `ElevenLabsStreamingTTS` (`output_format=pcm_24000`) slicing incremental `20 ms` PCM16 chunks through `AudioStreamingPipeline` and publishing strictly through `MediaEgressGate` onto `IsolatedAudioSource.captured`.

**Mock vs. Real Attribution:** Tested end-to-end with scripted WebSocket doubles, injected test `BaseProviderAdapter`, and `IsolatedAudioSource`; real Deepgram/Cartesia/ElevenLabs/OpenRouter network behavior remains **Not tested** pending explicit Phase 3C.4 authorization.

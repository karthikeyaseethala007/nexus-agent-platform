# Phase 3C.4D Step 1: Offline Synthetic Benchmark Results

**Date:** `2026-11-28`  
**CRITICAL ACCURACY NOTICE (§8):** Every timing and token number below was produced **strictly offline** using deterministic injected SSE fixtures (`TransportMode.MOCK`, `is_synthetic_offline=True`, `is_live_measurement=False`). They verify **benchmark harness mechanics and accounting wiring ONLY** and do **NOT** represent real provider latency, throughput, or quality.

---

## 1. Synthetic Harness Runs Executed in [test_phase3c4d_step1_voice_qualification.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c4d_step1_voice_qualification.py)

| Scenario | Candidate Under Fixture | Observed Synthetic Output | Gate Evaluator Outcome |
| :--- | :--- | :--- | :--- |
| **`test_02`: 5-Turn TTFT/ITL + Stage Attribution** | `openai/gpt-4o-mini` *(fixture)* | `completed=5/5`, `ttft_p50 >= 25 ms`, `15` inter-token samples, `eou_to_audio_p50 > ttft_p50 + 180 ms`, separated `stt=65 ms`, `tts=90 ms`, `livekit=35 ms`, `confirmed_cost_usd > $0.00`, `external_network_calls=0` | **`qualified=False`** (`SYNTHETIC_OR_OFFLINE_ONLY_NOT_LIVE_MEASUREMENT`) |
| **`test_03`: Pro Reasoning + Tool Leak Guard** | `openai/gpt-6.2-astra-pro` *(fixture)* | Spoken TTS text `"Checking your order."` — `reasoning_leaked_turns=0`, `tool_json_leaked_turns=0`, `tool_call_decision_latency_ms` captured, `reasoning_tokens=350`, `cache_write_tokens=200` settled idempotently (`SETTLED`) | Not a live run (`qualified=False`) |
| **`test_04`: Mid-Stream Cancel & Missing SSE Usage** | `openai/gpt-4o-mini` *(fixture)* | `cancelled_turns=1`, `cancellation_ack_ms < 150 ms`, missing usage before `[DONE]` (`incomplete_or_failed_turns=1`), `confirmed_cost_usd=0.0`, `retained_ambiguous_usd > 0.0` (never settled `$0.00`) | Fails closed cleanly (`UNKNOWN` retention) |
| **`test_05`: Ceiling, Isolation & Live Lock** | `openai/gpt-4o-mini` *(fixture)* | Unset `max_request_cost_usd` rejected (`0` dispatches); `tenant-voice-a` vs `tenant-voice-b` isolated `1` record each; `LIVE_ONLY` rejects mock; `TransportMode.LIVE` blocked (`LIVE_EXECUTION_DISABLED`) | Fail-closed invariants verified |

# Phase 3C.4D Step 2C: Proposed Step 3 Isolated Single-Session Qualification Plan

**Date:** `2026-11-28`  
**Execution Status:** **PROPOSED PLAN ONLY — NOT AUTHORIZED AND NOT EXECUTED IN STEP 2C**

---

## 1. Fixed Isolation Scope Boundaries

* **Credential Set:** Dedicated non-production `CENTRAL` sandbox keys (`openrouter`, `deepgram`, plus `cartesia` or `elevenlabs` once tier rates configured). Zero production secrets.
* **OpenRouter Model:** Single explicitly approved model **`openai/gpt-4o-mini`** (`allow_model_substitution=False`, `ExecutionMode.LIVE_ONLY`). Fallback `openai/gpt-4o` disabled unless separately approved.
* **Session Scale:** **1 isolated synthetic voice session** (non-production tenant ID e.g. `sandbox-central-qual`), zero real customers, zero PSTN/carrier dialing, zero social/unrelated MCP tools.
* **STT & TTS Bounds:** Short synthetic prerecorded/scripted PCM16 audio frames (`16kHz` mono), bounded STT duration (`<= 300s` cap), bounded `MAX_TTS_TEXT_CHARS=4096`, explicit clause caps, and atomic controller reservations across LLM + STT + TTS.
* **Spend & Audit:** Explicit operator-approved `max_request_cost_usd` + `<= USD 50.00` global cap + full audit logging routed through `scrub_sensitive_string` and `redact_transcript_for_telemetry` (no raw transcripts/PII/secrets/reasoning text).

---

## 2. Three-Stage Gated Plan

### Stage A: Preflight (Zero External Calls)
1. Validate `NEXUS_ENV` is non-production (`sandbox`/`local`).
2. Run `validate_credential_mode_preflight(credential_mode="CENTRAL", ...)` across target providers (`network_calls_attempted == 0`).
3. Verify `openai/gpt-4o-mini` in `ModelManager.catalog` (`LIVE_ONLY`, no mock adapter) and `control_model_configs` (`credential_mode='CENTRAL'`), and verify OpenRouter + Deepgram + selected TTS pricing status.
4. Confirm numeric `max_request_cost_usd`, `max_spend_usd <= 50.00`, `max_sessions = 1`, `max_concurrent_sessions = 1`, `max_duration_sec <= 300`, and confirm triple live locks remain **disabled** until Stage B authorization completes.

### Stage B: Explicit Operator Authorization Gate
Before changing any live lock (`allow_live_execution`, `REAL_PROVIDER_BENCHMARKS_ENABLED`, `NEXUS_PHASE3C4B_LIVE_AUTHORIZED`), obtain formal written operator sign-off meeting all fields in [AUTHORIZATION_REQUIREMENTS.md](file:///Users/karthikeya.s/Documents/agent/docs/evidence/phase-3c-4d-step-2c/AUTHORIZATION_REQUIREMENTS.md).

### Stage C: Proposed Single-Session Live Qualification Cases (Unexecuted)

| # | Test Area | Verification Objective |
| :---: | :--- | :--- |
| 1 | **Provider Connectivity & Auth** | Verify header-only WSS auth (`DeepgramStreamingSTT`, `CartesiaStreamingTTS` / `ElevenLabsStreamingTTS`) and HTTPS SSE auth (`GuardedOpenRouterAdapter`) in sandbox; fail closed on invalid auth without key leaks. |
| 2 | **OpenRouter Streaming & TTFT** | Measure live SSE `TTFT` over `VoiceStreamingTurnAdapter` (`GuardedOpenRouterRuntime`). |
| 3 | **Inter-Token Latency (ITL)** | Collect per-token ITL distribution (`p50`/`p95`) cleanly separated from TTS/LiveKit stages. |
| 4 | **EOU-to-First-Audio Latency** | Measure real end-of-utterance Deepgram final -> `ClauseSpeechChunker` -> first streamed PCM16 frame published to `LiveKitVoiceEngineBridge`. |
| 5 | **Incremental TTS Behavior** | Verify single-session `CartesiaIncrementalTTSSession` (`continue: true`) / `ElevenLabsIncrementalTTSSession` emits PCM16 audio before full LLM completion. |
| 6 | **Barge-In & Cancellation** | Inject simulated interruption mid-utterance; verify `LiveKitVoiceEngineWorkerSession.trigger_barge_in()` drains old queue, cancels upstream LLM + TTS session, and emits **zero** stale frames post-cutover. |
| 7 | **Audio Generation Fencing** | Simulate ownership/generation advance (`fencing_generation` bump); verify `MediaEgressGate` rejects stale frames. |
| 8 | **Tenant Isolation** | Confirm session enforces `sandbox-central-qual` tenant ID, rejects `tenant-default`, and `CENTRAL` never mixes/falls back to `TENANT` rows. |
| 9 | **Usage Reconciliation & Cost Reservation** | Verify actual upstream `prompt_tokens`, `completion_tokens`, `cached_tokens`, `reasoning_tokens` reconcile atomically against `SandboxGuardrailController` within ceiling & USD 50 cap. |
| 10 | **`UNKNOWN` Settlement Handling** | Run an intentional mid-stream barge-in / abort case and confirm `OpenRouterSettlementLedger` marks `UNKNOWN` (never `$0.00`) and retains reservation in `_retained_ambiguous_usd`. |
| 11 | **Secret & PII Redaction** | Audit captured logs, exceptions, Prometheus metrics, and `OpenRouterSettlementRecord.to_safe_audit_dict()` for zero keys/bearers/raw PII. |
| 12 | **Session Termination & Cleanup** | Confirm clean WS closure (`_open_sockets` empty), zero dangling asyncio tasks, bounded shutdown within `shutdown_timeout_sec`, and post-test sandbox key rotation notice. |

---

## 3. Proposed Acceptance Thresholds (Targets Only — NOT Measured Results)

From `VoiceQualificationGates` ([voice_model_qualification.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/voice_model_qualification.py#L187-L208)):
* LLM TTFT `p50 <= 250 ms`, `p95 <= 500 ms` *(target)*
* Inter-token latency (ITL) `p95 <= 100 ms` *(target)*
* EOU-to-first-audio `p50 <= 800 ms`, `p95 <= 1200 ms` *(target)*
* Zero stale audio frames after barge-in *(target)*
* Bounded cancellation latency within `shutdown_timeout_sec` / `tts_timeout_ms` *(target)*
* Zero `reasoning_details` or `tool_calls` JSON leakage into TTS spoken text *(target)*

> [!NOTE]
> **None of these thresholds have been measured or achieved against live providers (`0` live calls executed).**

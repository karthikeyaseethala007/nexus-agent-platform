# Offline Test Results: Phase 3C.4B Step 2A OpenRouter `openai/gpt-6.2-astra-pro` Remediation

**Date:** `2026-11-28`  
**Runtime:** `/Users/karthikeya.s/Documents/agent/poc/voice-agent/.venv/bin/python` (`Python 3.14.6`, `pytest 9.2.0`)

---

## 1. Unit, Integration & Guardrail Suites

Command:
```bash
poc/voice-agent/.venv/bin/pytest \
  tests/test_model_manager.py tests/test_provider_adapters.py \
  tests/test_phase3c1_voice_engine.py tests/test_phase3c2_voice_engine_adapters.py \
  tests/test_phase3c2_postgres_persistence.py tests/test_phase3c3_livekit_worker_e2e.py \
  tests/test_fallback_safety.py tests/test_phase3b29_1_inbound_edge_integration.py \
  tests/test_phase3c4b_step1_guardrails.py tests/test_phase3c4b_step2a_readiness.py \
  tests/test_phase3c4b_step2a_openrouter_astra_pro.py -v --tb=short
```

**Observed Summary:** **`95 passed in 2.80s`** (`0` failed, `0` skipped), including all `6/6` tests in [test_phase3c4b_step2a_openrouter_astra_pro.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c4b_step2a_openrouter_astra_pro.py):
- `test_01_exact_model_registration_and_non_voice_distinction` — PASSED
- `test_02_reasoning_request_reasoning_details_continuity_and_tool_calls` — PASSED
- `test_03_streaming_sse_normalization_with_injected_transport` — PASSED
- `test_04_model_specific_pricing_reasoning_cost_and_unbounded_fail_closed` — PASSED
- `test_05_bounded_ceiling_usd50_cap_and_concurrent_reservation` — PASSED
- `test_06_central_creds_live_only_and_triple_locks_required` — PASSED

---

## 2. Standalone Local SFU Qualification Suite Status (`test_phase3c4a_local_sfu_qualification.py`)

Command:
```bash
poc/voice-agent/.venv/bin/pytest tests/test_phase3c4a_local_sfu_qualification.py -v --tb=short
```
**Observed Summary:** `4 passed, 1 failed in 7.62s`:
- **Passed (4):** `test_3c4a_scenarios_ab_real_sfu_webrtc_audio_and_integrity`, `test_3c4a_scenarios_de_two_sessions_isolation_and_reconnect`, `test_3c4a_scenarios_fg_postgres_fencing_consent_and_sfu_faults`, `test_3c4a_sfu_disconnect_faults_audio_integrity_and_percentiles`.
- **Failed (1 — Timing-Sensitive WebRTC Drain Race on Barge-In):** `test_3c4a_scenario_c_client_observed_barge_in` (`AssertionError: assert old_after_new == []` where 2 leftover 450Hz WebRTC audio frames arrived after cutover). File `test_phase3c4a_local_sfu_qualification.py` remained unmodified per §1 baseline integrity rules (`SHA-256: 6d081796c05089bcb212f7fdaea9fb66b301b19c4547a25c722be11096f3d5f6`).

---

## 3. Static Bytecode Compilation Check

`poc/voice-agent/.venv/bin/python -m py_compile poc/voice-agent/src/voice_engine/*.py tests/test_phase3c4b_step2a_openrouter_astra_pro.py` — **Exit Code `0`**.

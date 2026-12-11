# Phase 3C.4D Step 2F: Offline Verification Test Report

**Date:** `2026-11-28`  
**Source Modifications in Step 2F:** Zero (`0` source or test edits)  
**External Calls:** `0` | **Confirmed Spend:** `USD 0.00`  
**Environmental Limitations:** Zero live provider credentials (`NO_MATCHING_ENV_VARS_SET`), zero database connections written/inspected, all 3 live execution locks disabled (`False`/unset). Live TTS/STT/OpenRouter network behavior remains untested.

---

## 1. Exact Offline Commands & Observed Results

```bash
PYTHONPATH=poc/voice-agent:. poc/voice-agent/.venv/bin/pytest -q \
  tests/test_phase3c4d_step2e_live_worker_guardrails.py \
  tests/test_phase3c1_voice_engine.py \
  tests/test_phase3c2_voice_engine_adapters.py \
  tests/test_phase3c3_livekit_worker_e2e.py \
  tests/test_phase3c4a_local_sfu_qualification.py \
  tests/test_phase3c4b_step1_guardrails.py \
  tests/test_phase3c4b_step2a_openrouter_astra_pro.py \
  tests/test_phase3c4b_step2a_readiness.py \
  tests/test_phase3c4c_openrouter_reasoning_accounting.py \
  tests/test_phase3c4d_step1_voice_qualification.py \
  tests/test_phase3c4d_step2a_streaming_worker.py \
  tests/test_phase3c4d_step2b_readiness.py \
  tests/test_phase3c4e_barge_in_race.py

poc/voice-agent/.venv/bin/python -m py_compile \
  poc/voice-agent/src/voice_engine/qualification_guardrails.py \
  poc/voice-agent/src/voice_engine/provider_adapters.py \
  poc/voice-agent/src/voice_engine/deepgram_adapter.py \
  poc/voice-agent/src/voice_engine/cartesia_adapter.py \
  poc/voice-agent/src/voice_engine/elevenlabs_adapter.py \
  poc/voice-agent/src/voice_engine/openrouter_accounting.py \
  poc/voice-agent/src/voice_engine/benchmark_runner.py \
  poc/voice-agent/src/voice_engine/livekit_worker_integration.py \
  tests/test_phase3c4d_step2e_live_worker_guardrails.py
```

* **`pytest` Result:** **`133 passed in 6.11s`**, **`0` failed**, **`0` skipped** (25 Step 2E guardrail tests + 108 Phase 3C.1–3C.4E baseline & regression tests).
* **`py_compile` Result:** `PY_COMPILE_OK` (exit code `0`).

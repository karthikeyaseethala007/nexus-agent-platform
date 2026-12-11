# Phase 3C.4D Step 2A: Test & Regression Verification Results

**Date:** `2026-11-28`  
**External Calls:** `0` | **Confirmed Spend:** `USD 0.00` | **Live Flags:** Unset / Disabled

---

## 1. Exact Test Commands Executed & Observed Outcomes

### Command 1 — `py_compile` + Phase 3C.1–3C.4E Offline & Local SFU Suites
```bash
poc/voice-agent/.venv/bin/python -m py_compile poc/voice-agent/src/voice_engine/clause_chunker.py poc/voice-agent/src/voice_engine/cartesia_adapter.py poc/voice-agent/src/voice_engine/elevenlabs_adapter.py poc/voice-agent/src/voice_engine/livekit_worker_integration.py poc/voice-agent/src/voice_engine/openrouter_accounting.py poc/voice-agent/src/voice_engine/voice_model_qualification.py poc/voice-agent/src/voice_engine/interfaces.py poc/voice-agent/src/voice_engine/__init__.py tests/test_phase3c4d_step2a_streaming_worker.py
PYTHONPATH=poc/voice-agent:. poc/voice-agent/.venv/bin/pytest -v tests/test_phase3c4d_step2a_streaming_worker.py tests/test_phase3c4d_step1_voice_qualification.py tests/test_phase3c4c_openrouter_reasoning_accounting.py tests/test_phase3c4b_step2a_openrouter_astra_pro.py tests/test_phase3c4b_step2a_readiness.py tests/test_phase3c4b_step1_guardrails.py tests/test_phase3c3_livekit_worker_e2e.py tests/test_phase3c4e_barge_in_race.py tests/test_phase3c4a_local_sfu_qualification.py
```
- **Result:** **`84 passed in 5.52s`**, **`0` failed**, **`0` skipped**:
  - `tests/test_phase3c4d_step2a_streaming_worker.py`: `10 / 10 passed` (incl. loopback SFU incremental stream & barge-in cutover)
  - `tests/test_phase3c4d_step1_voice_qualification.py`: `5 / 5 passed`
  - `tests/test_phase3c4c_openrouter_reasoning_accounting.py`: `20 / 20 passed`
  - `tests/test_phase3c4b_step2a_openrouter_astra_pro.py`: `6 / 6 passed`
  - `tests/test_phase3c4b_step2a_readiness.py`: `7 / 7 passed`
  - `tests/test_phase3c4b_step1_guardrails.py`: `20 / 20 passed`
  - `tests/test_phase3c3_livekit_worker_e2e.py`: `5 / 5 passed`
  - `tests/test_phase3c4e_barge_in_race.py`: `6 / 6 passed`
  - `tests/test_phase3c4a_local_sfu_qualification.py`: `5 / 5 passed`

### Command 2 — Phase 3C.1–3C.2 Core, Postgres RLS, & Phase 2A Runtime / Security Suites
```bash
PYTHONPATH=poc/voice-agent:. poc/voice-agent/.venv/bin/pytest -v tests/test_phase3c1_voice_engine.py tests/test_phase3c2_voice_engine_adapters.py tests/test_phase3c2_postgres_persistence.py poc/voice-agent/tests/test_phase2a_livekit_runtime.py poc/voice-agent/tests/test_security.py poc/voice-agent/tests/test_security_remediation.py poc/voice-agent/tests/test_audit_gaps.py
```
- **Result:** **`54 passed in 3.11s`**, **`0` failed**, **`0` skipped**:
  - `tests/test_phase3c1_voice_engine.py`: `10 / 10 passed`
  - `tests/test_phase3c2_voice_engine_adapters.py`: `9 / 9 passed`
  - `tests/test_phase3c2_postgres_persistence.py`: `2 / 2 passed`
  - `poc/voice-agent/tests/test_phase2a_livekit_runtime.py`: `12 / 12 passed`
  - `poc/voice-agent/tests/test_security.py`: `4 / 4 passed`
  - `poc/voice-agent/tests/test_security_remediation.py`: `13 / 13 passed`
  - `poc/voice-agent/tests/test_audit_gaps.py`: `4 / 4 passed`

**Combined Grand Total:** **`138 passed, 0 failed, 0 skipped`**.

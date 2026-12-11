# Phase 3C.4D Step 1: Test & Regression Verification Results

**Date:** `2026-11-28`  
**External Calls:** `0` (`_block_external_network` autouse fixture active).  
**Confirmed External Spend:** `USD 0.00` (`REAL_PROVIDER_BENCHMARKS_ENABLED` unset, `NEXUS_PHASE3C4B_LIVE_AUTHORIZED` unset).

---

## 1. Exact Test Commands Executed & Observed Counts

### Command 1 — Compile Check + Phase 3C Offline & Local SFU Suites
```bash
poc/voice-agent/.venv/bin/python -m py_compile poc/voice-agent/src/voice_engine/voice_model_qualification.py poc/voice-agent/src/voice_engine/openrouter_accounting.py poc/voice-agent/src/voice_engine/__init__.py tests/test_phase3c4d_step1_voice_qualification.py
PYTHONPATH=poc/voice-agent:. poc/voice-agent/.venv/bin/pytest -v tests/test_phase3c4d_step1_voice_qualification.py tests/test_phase3c4c_openrouter_reasoning_accounting.py tests/test_phase3c4b_step2a_openrouter_astra_pro.py tests/test_phase3c4b_step2a_readiness.py tests/test_phase3c4b_step1_guardrails.py tests/test_phase3c3_livekit_worker_e2e.py tests/test_phase3c4e_barge_in_race.py
```
- **Result:** **`69 passed in 2.75s`**, **`0 failed`**, **`0 skipped`**:
  - `tests/test_phase3c4d_step1_voice_qualification.py`: `5 / 5 passed`
  - `tests/test_phase3c4c_openrouter_reasoning_accounting.py`: `20 / 20 passed`
  - `tests/test_phase3c4b_step2a_openrouter_astra_pro.py`: `6 / 6 passed`
  - `tests/test_phase3c4b_step2a_readiness.py`: `7 / 7 passed`
  - `tests/test_phase3c4b_step1_guardrails.py`: `20 / 20 passed`
  - `tests/test_phase3c3_livekit_worker_e2e.py`: `5 / 5 passed`
  - `tests/test_phase3c4e_barge_in_race.py`: `6 / 6 passed` (ephemeral loopback SFU started cleanly inside `test_06`)

### Command 2 — Existing Core Runtime, Security, Tenant Isolation, & Fallback Tests
```bash
PYTHONPATH=poc/voice-agent:. poc/voice-agent/.venv/bin/pytest -v poc/voice-agent/tests/test_phase2a_livekit_runtime.py poc/voice-agent/tests/test_security.py poc/voice-agent/tests/test_security_remediation.py poc/voice-agent/tests/test_audit_gaps.py
```
- **Result:** **`33 passed in 2.46s`**, **`0 failed`**, **`0 skipped`**:
  - `poc/voice-agent/tests/test_phase2a_livekit_runtime.py`: `12 / 12 passed`
  - `poc/voice-agent/tests/test_security.py`: `4 / 4 passed`
  - `poc/voice-agent/tests/test_security_remediation.py`: `13 / 13 passed`
  - `poc/voice-agent/tests/test_audit_gaps.py`: `4 / 4 passed`

**Combined Total Across Verified Commands:** **`102 passed, 0 failed, 0 skipped`**.

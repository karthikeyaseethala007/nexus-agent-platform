# Phase 3C.4D Step 2D: Offline Test Report

**Date:** `2026-11-28`  
**External Calls:** `0` (`_block_external_network` / injected mock transports only) | **Confirmed Spend:** `USD 0.00`  
**Environmental Limitations:** No provider credentials configured (`NO_MATCHING_ENV_VARS_SET`), live WebSocket/HTTPS APIs intentionally uncontacted, and all 3 live locks disabled. Provider protocol compatibility for Cartesia and ElevenLabs over real network endpoints remains unverified (`injected` WebSocket tests only).

---

## 1. Exact Command & Counts

```bash
PYTHONPATH=poc/voice-agent:. poc/voice-agent/.venv/bin/pytest -v \
  tests/test_phase3c4d_step2b_readiness.py \
  tests/test_phase3c4d_step2a_streaming_worker.py \
  tests/test_phase3c4d_step1_voice_qualification.py \
  tests/test_phase3c4c_openrouter_reasoning_accounting.py \
  tests/test_phase3c4b_step2a_openrouter_astra_pro.py \
  tests/test_phase3c4b_step2a_readiness.py \
  tests/test_phase3c4b_step1_guardrails.py \
  tests/test_phase3c4e_barge_in_race.py
```

* **Observed Outcome:** **`79 passed in 2.73s`**, **`0` failed**, **`0` skipped**:
  - `tests/test_phase3c4d_step2b_readiness.py`: `5 / 5 passed`
  - `tests/test_phase3c4d_step2a_streaming_worker.py`: `10 / 10 passed`
  - `tests/test_phase3c4d_step1_voice_qualification.py`: `5 / 5 passed`
  - `tests/test_phase3c4c_openrouter_reasoning_accounting.py`: `20 / 20 passed`
  - `tests/test_phase3c4b_step2a_openrouter_astra_pro.py`: `6 / 6 passed`
  - `tests/test_phase3c4b_step2a_readiness.py`: `7 / 7 passed`
  - `tests/test_phase3c4b_step1_guardrails.py`: `20 / 20 passed`
  - `tests/test_phase3c4e_barge_in_race.py`: `6 / 6 passed`

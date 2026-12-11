# Phase 3C.4B Step 2A: Offline Preflight & Test Results

**Date:** `2026-11-28`  
**Runtime:** `/Users/karthikeya.s/Documents/agent/poc/voice-agent/.venv/bin/python` (`Python 3.14.6`, `pytest 9.2.0`)

---

## 1. Combined Pytest Execution Result

```bash
poc/voice-agent/.venv/bin/pytest \
  tests/test_phase3c1_voice_engine.py \
  tests/test_phase3c2_voice_engine_adapters.py \
  tests/test_phase3c2_postgres_persistence.py \
  tests/test_phase3c3_livekit_worker_e2e.py \
  tests/test_fallback_safety.py \
  tests/test_phase3b29_1_inbound_edge_integration.py \
  tests/test_phase3c4a_local_sfu_qualification.py \
  tests/test_phase3c4b_step1_guardrails.py \
  tests/test_phase3c4b_step2a_readiness.py \
  -v --tb=short
```

**Result:** **`64 passed in 5.32s`** (`0` failed, `0` skipped).

| Suite | Count | Result | Scope |
| :--- | :---: | :---: | :--- |
| `tests/test_phase3c1_voice_engine.py` | 10 | PASSED | Core voice engine contracts |
| `tests/test_phase3c2_voice_engine_adapters.py` | 9 | PASSED | Speech engine streaming adapters |
| `tests/test_phase3c2_postgres_persistence.py` | 2 | PASSED | PostgreSQL consent RLS & fencing |
| `tests/test_phase3c3_livekit_worker_e2e.py` | 5 | PASSED | Worker host & pipeline E2E |
| `tests/test_fallback_safety.py` | 2 | PASSED | Tool fallback & idempotence |
| `tests/test_phase3b29_1_inbound_edge_integration.py` | 4 | PASSED | Carrier inbound edge path |
| `tests/test_phase3c4a_local_sfu_qualification.py` | 5 | PASSED | Local SFU WebRTC qualification |
| `tests/test_phase3c4b_step1_guardrails.py` | 20 | PASSED | Step 1 transport & budget guardrails |
| `tests/test_phase3c4b_step2a_readiness.py` | 7 | PASSED | Step 2A readiness, pricing, OpenRouter config & network block |
| **Total** | **64** | **PASSED** | **Zero failures, zero skips** |

---

## 2. Static Compilation Check

```bash
poc/voice-agent/.venv/bin/python -m py_compile poc/voice-agent/src/voice_engine/*.py tests/test_phase3c4b_step1_guardrails.py tests/test_phase3c4b_step2a_readiness.py
```
- Exit status: `0` (`ruff` and `mypy` not installed in `.venv`).

---

## 3. Current Local Environment `evaluate_sandbox_readiness` Output (Observed)

- `overall_status`: `"BLOCKED"`
- `credential_status_by_provider`: `CREDENTIAL_SOURCE_UNCONFIGURED` for `deepgram`, `cartesia`, `elevenlabs`, `openrouter`
- `pricing_status_by_provider`: `deepgram` = `VERIFIED_MAX_$0.038501`; `cartesia`, `elevenlabs`, `openrouter` (unset model) = `UNKNOWN_PROVIDER_PRICE`
- `openrouter_model_status`: `MISSING_MODEL_CONFIG`
- `live_locks_state`: all 3 locks `False`

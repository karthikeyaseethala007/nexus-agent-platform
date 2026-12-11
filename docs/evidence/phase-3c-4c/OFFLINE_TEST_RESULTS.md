# Phase 3C.4C: Offline Verification Test Results

**Date:** `2026-11-28`  
**External Calls:** `0` (`_block_external_network` autouse fixture verified; `socket`, `websockets`, and external `httpx` blocked).  
**Spend:** `USD 0.00` (`REAL_PROVIDER_BENCHMARKS_ENABLED` unset, `NEXUS_PHASE3C4B_LIVE_AUTHORIZED` unset).

---

## 1. Combined Offline Accounting & Guardrails Run

Command executed after final edits:

```bash
poc/voice-agent/.venv/bin/python -m py_compile poc/voice-agent/src/voice_engine/openrouter_accounting.py poc/voice-agent/src/voice_engine/qualification_guardrails.py poc/voice-agent/src/voice_engine/__init__.py tests/test_phase3c4c_openrouter_reasoning_accounting.py
PYTHONPATH=poc/voice-agent:. poc/voice-agent/.venv/bin/pytest -v tests/test_phase3c4c_openrouter_reasoning_accounting.py tests/test_phase3c4b_step2a_openrouter_astra_pro.py tests/test_phase3c4b_step2a_readiness.py tests/test_phase3c4b_step1_guardrails.py
```

Result: **`53 passed in 0.36s`**, **`0 failed`**, **`0 skipped`**:

| Test Suite | Passed / Total | Coverage Verified |
| :--- | :---: | :--- |
| [test_phase3c4c_openrouter_reasoning_accounting.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c4c_openrouter_reasoning_accounting.py) | `20 / 20` | Reasoning included vs excluded disambiguation, cached read (`$0.40/1M`) + cache write (`$10.00/1M`), SSE terminal usage & usage-only chunk, split chunks & keepalives, missing/aborted/malformed/conflicting SSE -> `UNKNOWN` retention, absent/empty/0/negative/contradictory usage, absent `None` vs `0`, `>272k` fail-closed pre-dispatch, unset `max_request_cost_usd` fail-closed, exceeded ceiling fail-closed, bad `max_tokens`/`reasoning_max_tokens`/`reasoning_effort`, USD 50 concurrent atomic reservation, `(tenant_id, request_id)` idempotency & tenant isolation, `reasoning_details` & `tool_calls` preservation with zero log leak, `LIVE_ONLY` + no-substitution, and `is_voice_certified=False` + readiness separation. |
| [test_phase3c4b_step2a_openrouter_astra_pro.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c4b_step2a_openrouter_astra_pro.py) | `6 / 6` | Step 2A Astra Pro catalogue, pricing, and fail-closed default readiness regression. |
| [test_phase3c4b_step2a_readiness.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c4b_step2a_readiness.py) | `7 / 7` | Step 2A CENTRAL credential preflight, USD 50 caps, and triple-lock checks. |
| [test_phase3c4b_step1_guardrails.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c4b_step1_guardrails.py) | `20 / 20` | Step 1 transport attribution, session/request/prompt/spend guardrails. |

---

## 2. Prior Combined Invocation Scope Note (`test_phase3c4e_barge_in_race.py`)

In an earlier combined invocation that also included `tests/test_phase3c4e_barge_in_race.py`, the 5 mocked unit tests in `test_phase3c4e_barge_in_race.py` passed (`test_01`..`test_05`) while `test_06_client_observed_sfu_cutover_regression_repeated` failed with local LiveKit SFU `os error 61: Connection refused` (local ephemeral LiveKit SFU was not started during this offline OpenRouter accounting run). All barge-in worker and SFU files remain untouched since Phase 3C.4E.

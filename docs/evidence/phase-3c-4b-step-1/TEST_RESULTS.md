# Phase 3C.4B Step 1: Test & Validation Results

**Date:** `2026-11-27`  
**Python Runtime:** `/Users/karthikeya.s/Documents/agent/poc/voice-agent/.venv/bin/python` (`Python 3.14.6`, `pytest 9.2.0`)

---

## 1. Combined Pytest Execution Result

Command run after final edit:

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
  -v --tb=short
```

**Observed Summary:** `57 passed in 5.12s` (`0 failed`, `0 skipped`).

### Per-Suite Breakdown

| Test Suite | Passed | Failed | Skipped | Scope Covered |
| :--- | :---: | :---: | :---: | :--- |
| `tests/test_phase3c1_voice_engine.py` | 10 | 0 | 0 | Voice contracts, consent, cancellation, runtime |
| `tests/test_phase3c2_voice_engine_adapters.py` | 9 | 0 | 0 | Deepgram/Cartesia/ElevenLabs adapters, metrics, benchmark gate |
| `tests/test_phase3c2_postgres_persistence.py` | 2 | 0 | 0 | PostgreSQL consent RLS & session fencing |
| `tests/test_phase3c3_livekit_worker_e2e.py` | 5 | 0 | 0 | LiveKit worker host E2E & isolation |
| `tests/test_fallback_safety.py` | 2 | 0 | 0 | Tool execution idempotence/fallback safety |
| `tests/test_phase3b29_1_inbound_edge_integration.py` | 4 | 0 | 0 | Twilio/Exotel inbound-to-CarrierMediaEdge |
| `tests/test_phase3c4a_local_sfu_qualification.py` | 5 | 0 | 0 | Ephemeral local LiveKit SFU WebRTC qualification |
| `tests/test_phase3c4b_step1_guardrails.py` | 20 | 0 | 0 | Step 1 transport attribution, credential preflight, budget/request caps, concurrency, zero-network |
| **Total** | **57** | **0** | **0** | **All executed regression & Step 1 tests passed** |

---

## 2. Static Compilation Check

Command:
```bash
poc/voice-agent/.venv/bin/python -m py_compile poc/voice-agent/src/voice_engine/*.py tests/test_phase3c4b_step1_guardrails.py
```

- **Exit Code:** `0` (`ruff` and `mypy` are not installed in `.venv`).

---

## 3. Phase 3C.4B Step 1 Scenario Coverage (`20/20`)

1. `test_01_mock_transport_attribution_accuracy` — PASSED
2. `test_02_injected_transport_attribution_accuracy` — PASSED
3. `test_03_live_transport_attribution_accuracy` — PASSED
4. `test_04_no_false_live_attribution_for_injected_or_spoofed_connectors` — PASSED
5. `test_05_missing_and_invalid_credential_mode_rejected` — PASSED
6. `test_06_central_credential_preflight_pass_and_fail` — PASSED
7. `test_07_tenant_credential_preflight_pass_and_fail` — PASSED
8. `test_08_no_silent_fallback_between_central_and_tenant` — PASSED
9. `test_09_default_usd_50_cap_enforced` — PASSED
10. `test_10_lower_user_supplied_cap_enforced` — PASSED
11. `test_11_invalid_and_unsupported_budget_config_rejected` — PASSED
12. `test_12_max_requests_cap_enforced` — PASSED
13. `test_13_max_prompts_cap_enforced` — PASSED
14. `test_14_max_sessions_and_concurrent_session_caps_enforced` — PASSED
15. `test_15_atomic_pre_dispatch_reservation_concurrent_overspend_prevented` — PASSED
16. `test_16_budget_exhaustion_halts_benchmark_execution` — PASSED
17. `test_17_ambiguous_or_timed_out_request_retains_budget_conservatively` — PASSED
18. `test_18_unknown_provider_pricing_fails_closed` — PASSED
19. `test_19_live_provider_execution_disabled_by_default` — PASSED
20. `test_20_zero_outbound_network_and_injected_runner_attribution` — PASSED

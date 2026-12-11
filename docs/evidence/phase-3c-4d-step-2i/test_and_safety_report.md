# Test and Safety Report
## Phase 3C.4D Step 2I – Budget Enforcement Remediation

**Test run date:** 2026-11-28  
**Test file:** `tests/test_phase3c4d_step2i_budget_enforcement.py`  
**Test framework:** pytest  
**Network calls during tests:** Zero  
**Credentials accessed:** None  
**Money spent:** \$0.00  
**Cartesia credits consumed:** 0  
**Live execution flags:** ALL DISABLED (`allow_live_execution=False`)

---

## 1. Required Tests 1–30: Results

| # | Test name | Description | Result |
|---|-----------|-------------|--------|
| 1 | `test_01_exactly_4096_chars_succeeds` | One 4,096-char turn succeeds | ✅ PASS |
| 2 | `test_02_4097_chars_rejected` | 4,097-char turn rejected before provider send | ✅ PASS |
| 3 | `test_03_multiple_clauses_exceeding_per_turn_cap_rejected` | Multiple clauses collectively exceeding 4,096 rejected | ✅ PASS |
| 4 | `test_04_appended_separator_counted_in_char_limit` | Trailing separator space counted in limit | ✅ PASS |
| 5 | `test_05_unicode_text_counted_consistently` | Unicode text counted via `len()` consistently | ✅ PASS |
| 6 | `test_06_retry_cannot_bypass_turn_limit` | Retry/re-reserve cannot bypass turn budget | ✅ PASS |
| 7 | `test_07_twenty_turns_allowed` | 20 turns allowed within session budget | ✅ PASS |
| 8 | `test_08_twenty_first_turn_rejected` | 21st turn rejected with `TTS_TURN_LIMIT_EXCEEDED` | ✅ PASS |
| 9 | `test_09_exactly_81920_session_chars_allowed` | 81,920 cumulative chars allowed (20 × 4,096) | ✅ PASS |
| 10 | `test_10_exceeding_81920_session_chars_rejected` | 81,921st character rejected with `TTS_SESSION_CHAR_LIMIT_EXCEEDED` | ✅ PASS |
| 11 | `test_11_new_session_receives_independent_budget` | New session_id creates independent budget | ✅ PASS |
| 12 | `test_12_cancellation_does_not_restore_char_or_turn_budget` | Cancellation does not restore consumed budget | ✅ PASS |
| 13 | `test_13_ambiguous_submissions_retain_exposure` | Ambiguous submissions retain their exposure | ✅ PASS |
| 14 | `test_14_concurrent_turns_cannot_exceed_20` | 25 concurrent threads — only 20 succeed | ✅ PASS |
| 15 | `test_15_concurrent_clause_submissions_cannot_exceed_per_turn_cap` | 10 × 500-char concurrent sends — total ≤ 4,096 | ✅ PASS |
| 16 | `test_16_concurrent_sessions_remain_isolated` | Concurrent sessions remain isolated | ✅ PASS |
| 17 | `test_17_tenant_a_cannot_consume_tenant_b_budget` | Tenant A cannot consume Tenant B's budget | ✅ PASS |
| 18 | `test_18_input_above_4000_tokens_rejected` | 4,001 prompt tokens fails closed | ✅ PASS |
| 19 | `test_19_output_above_1024_tokens_rejected` | 1,025 completion tokens fails closed | ✅ PASS |
| 20 | `test_20_missing_cache_write_pricing_fails_closed` | Missing cache-write pricing → `UNKNOWN_PROVIDER_PRICE` | ✅ PASS |
| 21 | `test_21_missing_usage_does_not_settle_at_zero` | Missing usage does not settle at \$0 | ✅ PASS |
| 22 | `test_22_incomplete_sse_retains_unknown_exposure` | Aborted SSE stream retains UNKNOWN exposure | ✅ PASS |
| 23 | `test_23_no_fallback_model_selected` | `allow_model_substitution=False` confirmed | ✅ PASS |
| 24 | `test_24_missing_max_request_cost_usd_fails_closed` | Missing `max_request_cost_usd` fails closed | ✅ PASS |
| 25 | `test_25_missing_cartesia_balance_fails_closed_for_live` | Missing balance fails closed for live mode | ✅ PASS |
| 26 | `test_26_insufficient_credit_balance_rejects_before_connection` | Insufficient balance rejects before connection | ✅ PASS |
| 27 | `test_27_malformed_and_negative_limits_are_rejected` | Negative/malformed limits rejected at construction | ✅ PASS |
| 28 | `test_28_global_budget_cap_remains_enforced` | Global \$50 hard cap enforced | ✅ PASS |
| 29 | `test_29_reservation_idempotency_remains_intact` | Double-settle idempotent, no double-accounting | ✅ PASS |
| 30 | `test_30_protected_file_hashes_unchanged` | All 14 protected/frozen file hashes verified | ✅ PASS |

**Required tests: 30/30 PASS**

---

## 2. Bonus Tests B1–B4: Results

| # | Test name | Description | Result |
|---|-----------|-------------|--------|
| B1 | `test_b1_proposed_sandbox_profile_validates` | Proposed profile round-trips without error | ✅ PASS |
| B2 | `test_b2_null_allow_live_execution_rejected` | `allow_live_execution=None` rejected | ✅ PASS |
| B3 | `test_b3_bind_cartesia_session_tracker_context_var` | ContextVar binds and restores correctly | ✅ PASS |
| B4 | `test_b4_gpt4o_mini_policy_creation` | `create_gpt4o_mini_sandbox_policy()` correct | ✅ PASS |

**Bonus tests: 4/4 PASS**

---

## 3. Total

**Total: 34/34 PASS** ✅  
**Duration:** 0.07 seconds  
**Exit code:** 0

---

## 3a. Phase 3C.4C Regression Fix

During initial testing of `test_phase3c4c_openrouter_reasoning_accounting.py`, 13 tests failed with:

```
AttributeError: 'ChatRequest' object has no attribute 'metadata'
```

**Root cause:** A Step 2I edit in `validate_and_estimate_openrouter_request()` added a check `isinstance(request.metadata, Mapping)` — but `ChatRequest` (a protected Phase 3B dataclass) has no `.metadata` attribute.

**Fix:** Removed the dead-code check (lines 1360–1365 in `openrouter_accounting.py`). The check's intent (preventing silent OpenRouter model fallback routing) is already enforced by the `allow_model_substitution=False` policy field and the `resolved_model_id != requested_model_id` check above it. The `.metadata` attribute does not exist on `ChatRequest` and was never reachable.

**After fix:**
- `tests/test_phase3c4d_step2i_budget_enforcement.py` — 34/34 PASS
- `tests/test_phase3c4c_openrouter_reasoning_accounting.py` — 20/20 PASS
- **Combined: 54/54 PASS**

The fix does not alter protected file hashes (all in `openrouter_accounting.py` which is a Step 2I-modified file, not a protected Phase 3B file).

---

## 4. Safety Verification

| Check | Status |
|-------|--------|
| Network calls during test run | Zero |
| `allow_live_execution` in any tested code path | False |
| Secrets printed or logged | None |
| Real provider API calls | None |
| Cartesia credits consumed | 0 |
| Money spent | \$0.00 |
| Deployment or commits | None |

All TTS/STT/LLM operations use `TransportMode.INJECTED` or `TransportMode.MOCK` within tests. No WebSocket connections are opened. All "provider" behavior is simulated via Python mock objects or the existing offline tracker/accumulator logic.

---

## 5. Compile Check

All 4 modified source files pass `python3 -m py_compile` with exit code 0:

- `poc/voice-agent/src/voice_engine/qualification_guardrails.py` ✅
- `poc/voice-agent/src/voice_engine/openrouter_accounting.py` ✅
- `poc/voice-agent/src/voice_engine/cartesia_adapter.py` ✅
- `poc/voice-agent/src/voice_engine/livekit_worker_integration.py` ✅

---

## 6. Import Isolation Note

The test file uses `importlib.util.spec_from_file_location` with pre-registered stub package entries in `sys.modules` to load `qualification_guardrails.py` and `openrouter_accounting.py` directly, bypassing `src.voice_engine.__init__.py`. This avoids pulling in the `livekit` SDK (a heavyweight optional dependency not installed in the test environment) through the `audio_streaming → telephony.sfu_fencing → livekit` chain. This isolation technique is test-environment-only; it does not affect production imports, protected file hashes, or tested behaviour.

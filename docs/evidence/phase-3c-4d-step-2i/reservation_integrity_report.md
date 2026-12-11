# Reservation Integrity Report
## Phase 3C.4D Step 2I – Budget Enforcement Remediation

**Scope:** Audit of all reservation paths — STT, LLM, TTS — for correctness of pre-dispatch reservation, cancel/ambiguous accounting, single-use permits, idempotent settlement, and global cap enforcement.

---

## 1. STT Reservation Path (Deepgram)

**File:** `poc/voice-agent/src/voice_engine/qualification_guardrails.py`  
**Protected file:** `poc/voice-agent/src/speech/deepgram_stt.py` — UNCHANGED

The existing `SandboxGuardrailController.reserve_request(provider="deepgram", ...)` path is called before any STT WebSocket connection is opened. The STT session duration cap (300 seconds, enforced by `SandboxGuardrailConfig.deepgram_max_session_duration_sec`) is validated at reservation time.

**Step 2I changes:** None to the STT reservation path itself.  
**Step 2E (prior phase):** Enforced that `SandboxGuardrailController` reservation must succeed before any STT/TTS WebSocket is opened, via `SandboxGuardrailController.issue_live_connection_permit()`.

---

## 2. LLM Reservation Path (OpenRouter)

**File:** `poc/voice-agent/src/voice_engine/openrouter_accounting.py`

Pre-dispatch reservation is handled by `validate_and_estimate_openrouter_request()` which calls `controller.reserve_request()` atomically before any HTTP call to OpenRouter.

**Step 2I additions:**
- Pre-dispatch checks `pol.max_output_tokens` before reservation — rejects if request's `max_tokens` exceeds this ceiling.
- Post-response, `extract_openrouter_raw_usage()` validates `max_output_tokens` — rejects if billable output exceeds ceiling.
- Settlement via `settle_reservation()` is **idempotent** — keyed by `(tenant_id, request_id)`. Double-settling the same reservation ID returns the already-settled record without double-counting spend. Confirmed by `test_29_reservation_idempotency_remains_intact` (PASS).

**Single-use permits:** Each `reserve_request()` call returns a unique `reservation_id` (UUID). The controller rejects duplicate settlement attempts without double-counting.

**Cancelled/ambiguous settlement:** An aborted SSE stream marks the accumulator as `AMBIGUOUS` via `mark_stream_aborted()`. The reservation remains AMBIGUOUS — it is NOT refunded. The pre-dispatch worst-case cost stays consumed.

---

## 3. TTS Reservation Path (Cartesia)

**File:** `poc/voice-agent/src/voice_engine/cartesia_adapter.py` and `qualification_guardrails.py`

Two Cartesia code paths:

### 3a. `synthesize_stream()` (non-incremental)
1. Text length checked against `_effective_max_chars_per_turn()` BEFORE `ws.connect()`.
2. `tracker.reserve_turn(initial_chars=len(text))` called BEFORE `ws.connect()`.
3. On network error or exception: `tracker.finalize_turn(CANCELLED)` or `tracker.finalize_turn(AMBIGUOUS)` — budget NOT restored.
4. Permit validated via `get_active_live_permit()` guard (Step 2E requirement).

### 3b. `open_incremental_session()` → `send_text()`
1. `tracker.reserve_turn(initial_chars=0)` called BEFORE `ws.connect()`.
2. Each `send_text()` call: `tracker.consume_chars(char_count=len(clean + " "))` BEFORE `ws.send_text()`.
3. Per-turn cap checked atomically first, then session cap — both under the tracker lock.
4. Turn finalized on session close.

**Cancel/ambiguous invariants:**
- Budget is NEVER restored on CANCELLED or AMBIGUOUS outcome (chars remain permanently consumed).
- This prevents retry-based budget bypass.
- Confirmed by `test_12_cancellation_does_not_restore_char_or_turn_budget` and `test_13_ambiguous_submissions_retain_exposure` (both PASS).

**Single-use permits:** Each `reserve_turn()` returns a unique `turn_id`. The reservation is single-directional — no mechanism to unconsume chars once committed.

---

## 4. Global USD Cap

The `SandboxGuardrailConfig.max_spend_usd` ceiling is `DEFAULT_SANDBOX_MAX_SPEND_USD = 50.0 USD`. Any config attempting to set `max_spend_usd > 50.0` is rejected at construction. This is enforced by `SandboxBudgetProfile` as well:

```python
if self.global_hard_cap_usd > DEFAULT_SANDBOX_MAX_SPEND_USD:
    raise ValueError(...)
```

Confirmed by `test_28_global_budget_cap_remains_enforced` (PASS).

---

## 5. Concurrency Safety

All `SandboxGuardrailController` state mutations use `threading.Lock`. All `CartesiaSessionCreditTracker` mutations also use `threading.Lock`.

Concurrent `reserve_turn()` calls from 25 threads cannot collectively exceed 20 turns — excess threads receive `TTS_TURN_LIMIT_EXCEEDED`. Confirmed by `test_14_concurrent_turns_cannot_exceed_20` (PASS).

Concurrent `consume_chars()` calls from 10 threads (each attempting 500 chars = 5000 total) cannot collectively exceed 4096 — the atomic check prevents over-commitment. Confirmed by `test_15_concurrent_clause_submissions_cannot_exceed_per_turn_cap` (PASS).

---

## 6. Conclusion

**Reservation integrity: PASS ✅**  
All reservation paths reserve before connecting, never refund on cancel/ambiguous, enforce single-use turns, settle idempotently, and respect the global $50 USD hard cap.

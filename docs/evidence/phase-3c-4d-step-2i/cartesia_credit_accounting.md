# Cartesia Credit Accounting
## Phase 3C.4D Step 2I – Budget Enforcement Remediation

**File modified:** `poc/voice-agent/src/voice_engine/qualification_guardrails.py`  
**Transport mode:** Offline / INJECTED only (all live locks disabled)

---

## 1. Constants Added

| Constant | Value | Purpose |
|----------|-------|---------|
| `CARTESIA_STARTUP_PLAN_NAME` | `"STARTUP"` | Operator-confirmed plan identifier |
| `CARTESIA_STARTUP_MONTHLY_SUBSCRIPTION_USD` | `45.0` | Startup plan monthly fee (modeling baseline) |
| `CARTESIA_STARTUP_INCLUDED_CREDITS` | `1_000_000` | Credits included per month |
| `CARTESIA_PUBLISHED_OVERAGE_USD_PER_M_CREDITS` | `45.0` | Published per-M overage rate |
| `CARTESIA_CREDITS_PER_CHAR` | `1` | 1 Cartesia credit per character |
| `CARTESIA_DEFAULT_MAX_CHARS_PER_TURN` | `4096` | Operator-defined per-turn ceiling |
| `CARTESIA_DEFAULT_MAX_CHARS_PER_SESSION` | `81920` | 20 × 4096 session ceiling |
| `CARTESIA_DEFAULT_MAX_TURNS_PER_SESSION` | `20` | Maximum TTS turns per session |

> [!NOTE] Credit accounting (Cartesia Startup plan credits) is intentionally separate from USD spend accounting. The `$45/M` rate is a modeled equivalent only. Overages are reported as DISABLED by the operator (not independently verified).

---

## 2. Error Codes Added

| Code | Trigger condition |
|------|------------------|
| `UNKNOWN_CREDIT_BALANCE` | LIVE mode and `require_verified_balance_for_live=True` and no verified balance provided |
| `INSUFFICIENT_CREDITS` | Verified balance present but < chars requested (live mode) |
| `TTS_TURN_CHAR_LIMIT_EXCEEDED` | Cumulative chars for a single turn exceed `max_chars_per_turn` |
| `TTS_SESSION_CHAR_LIMIT_EXCEEDED` | Cumulative chars across the session exceed `max_chars_per_session` |
| `TTS_TURN_LIMIT_EXCEEDED` | Turn count for the session exceeds `max_turns_per_session` |

---

## 3. Classes Added

### `CartesiaCreditBudgetConfig` (Pydantic, `extra="forbid"`, frozen)

Fields:
- `max_chars_per_turn: int` — positive, must not exceed `max_chars_per_session`
- `max_chars_per_session: int` — positive
- `max_turns_per_session: int` — positive
- `plan_name: str` — defaults to `CARTESIA_STARTUP_PLAN_NAME`
- `overages_disabled: bool` — operator-confirmed; must be `True`
- `credits_per_char: int` — always 1
- `verified_remaining_credits: Optional[int]` — None = balance unknown
- `require_verified_balance_for_live: bool` — defaults `True`

Validation rejects: negative values, zero turns, `max_chars_per_turn > max_chars_per_session`, `overages_disabled=False`.

### `CartesiaTurnReservation` (dataclass)

Fields: `turn_id` (UUID str), `chars_committed`, `credits_committed`, `outcome`, `created_at`.

### `CartesiaSessionCreditTracker`

Thread-safe per-(tenant_id, session_id) credit tracker. Uses `threading.Lock` for atomic operations.

**Methods:**
- `reserve_turn(transport_mode, initial_chars)` → `CartesiaTurnReservation`  
  Atomically checks turn limit, per-turn char cap, session char cap, and credit balance before confirming the reservation. Raises specific `GuardrailErrorCode` on each violation.
- `consume_chars(turn_id, char_count, transport_mode)` → `(turn_chars, session_chars)`  
  Atomically checks per-turn cap then session cap. Raises before mutating state.
- `finalize_turn(turn_id, outcome)` → `CartesiaTurnReservation`  
  Records CONFIRMED/CANCELLED/AMBIGUOUS. Does NOT restore budget on CANCELLED or AMBIGUOUS — chars and turns are permanently consumed.
- `snapshot()` → `dict` — returns `turns_used`, `chars_used`, `credits_used` read-only view.

**Invariants enforced:**
- Budget is never restored on cancellation or retry.
- `UNKNOWN_CREDIT_BALANCE` applies only when `transport_mode == LIVE and require_verified_balance_for_live=True and verified_remaining_credits is None`.
- `INSUFFICIENT_CREDITS` applies when `verified_remaining_credits is not None` and balance is insufficient.
- Checks run BEFORE any network connection is opened.
- Thread-safety: all state mutations are under a single `threading.Lock`.

### Context Variable Support

- `_ACTIVE_CARTESIA_TRACKER: ContextVar[Optional[CartesiaSessionCreditTracker]]`
- `get_active_cartesia_tracker()` — reads the ContextVar
- `bind_cartesia_session_tracker(tracker)` — context manager that sets and restores the ContextVar

---

## 4. Controller Methods Added

`SandboxGuardrailController.configure_cartesia_session_budget(tenant_id, session_id, config)` → registers a new `CartesiaSessionCreditTracker` keyed by `(tenant_id, session_id)`.

`SandboxGuardrailController.get_cartesia_session_budget(tenant_id, session_id)` → retrieves the registered tracker or `None`.

---

## 5. Enforcement Points

| Enforcement point | File | What is checked |
|------------------|------|----------------|
| `CartesiaStreamingTTS.synthesize_stream()` | `cartesia_adapter.py` | Text length vs. `_effective_max_chars_per_turn()` BEFORE WS connect; `tracker.reserve_turn()` BEFORE WS connect; `tracker.finalize_turn(CANCELLED/AMBIGUOUS)` on exception |
| `CartesiaStreamingTTS.open_incremental_session()` | `cartesia_adapter.py` | `tracker.reserve_turn(initial_chars=0)` BEFORE WS connect |
| `CartesiaIncrementalTTSSession.send_text()` | `cartesia_adapter.py` | `tracker.consume_chars()` BEFORE `ws.send_text()` — atomically enforces per-turn AND per-session caps |
| `LiveKitVoiceEngineWorkerSession._execute_voice_turn()` | `livekit_worker_integration.py` | `bind_cartesia_session_tracker(self._cartesia_credit_tracker)` around `synthesize_stream()` |
| `LiveKitVoiceEngineWorkerSession._execute_streaming_voice_turn()` | `livekit_worker_integration.py` | `bind_cartesia_session_tracker(self._cartesia_credit_tracker)` around `open_incremental_session()` |

# Budget Enforcement Report
## Phase 3C.4D Step 2I – Budget Enforcement Remediation

**Status: PASS_OFFLINE_ENFORCEMENT**  
**Live execution:** NOT enabled (all locks disabled)  
**Credentials accessed:** None  
**Money spent:** \$0.00  
**Cartesia credits consumed:** 0

---

## 1. Cartesia TTS Budget Controls

| Control | Limit | Enforcement mechanism | Enforcement point |
|---------|-------|-----------------------|-------------------|
| Characters per turn | 4,096 | `CartesiaSessionCreditTracker.reserve_turn()` and `consume_chars()` under lock | BEFORE WS connect / BEFORE `ws.send_text()` |
| Characters per session | 81,920 | `CartesiaSessionCreditTracker.consume_chars()` — session cap checked after turn cap | BEFORE `ws.send_text()` |
| Turns per session | 20 | `CartesiaSessionCreditTracker.reserve_turn()` — atomically increments turn counter | BEFORE WS connect |
| Credit balance (live) | Verified remaining ≥ chars requested | `_assert_credit_balance_before_reserve_locked()` | BEFORE WS connect |
| Unknown credit balance (live) | Fail-closed | Returns `UNKNOWN_CREDIT_BALANCE` when `transport_mode == LIVE` and balance unknown | BEFORE WS connect |
| Cancel/ambiguous | No budget restoration | `finalize_turn(CANCELLED/AMBIGUOUS)` retains consumed chars | At turn close |
| Concurrency | Atomic enforcement | `threading.Lock` on all mutations | At every access |

---

## 2. OpenRouter LLM Budget Controls

| Control | Limit | Enforcement mechanism | Enforcement point |
|---------|-------|-----------------------|-------------------|
| Input tokens | 4,000 | `validate_and_estimate_openrouter_request()` and `extract_openrouter_raw_usage()` | Pre-dispatch and post-response |
| Output tokens | 1,024 | `OpenRouterBudgetPolicy.max_output_tokens`; validated pre-dispatch and post-response | Pre-dispatch and post-response |
| Model substitution | Disabled | `allow_model_substitution=False` | Pre-dispatch |
| Explicit output cap required | Yes | `require_explicit_output_cap=True` | Pre-dispatch |
| Cache-write pricing | Fail-closed (`UNKNOWN_PROVIDER_PRICE`) | Catalogue has `cache_write_usd_per_m=None` for gpt-4o-mini | At reconciliation |
| Incomplete SSE | Retain AMBIGUOUS | `mark_stream_aborted()` → `is_valid=False` | At stream close |
| Missing usage | Fail-closed | `extract_openrouter_raw_usage({})` → `is_valid=False` | Post-response |

---

## 3. Session-Level Budget Controls (SandboxGuardrailController)

| Control | Limit | Enforcement mechanism |
|---------|-------|-----------------------|
| Per-request cost ceiling | \$0.21 USD | `max_request_cost_usd` validated at reservation |
| Session spend ceiling | \$4.13 USD | `max_spend_usd` validated at reservation |
| Global hard cap | \$50.00 USD | `DEFAULT_SANDBOX_MAX_SPEND_USD`; construction-time validation |
| Missing `max_request_cost_usd` | Fail-closed | `None` = `INVALID_BUDGET_CONFIG` for live mode |
| Deepgram max session | 300 seconds | `SandboxBudgetProfile.deepgram_max_session_duration_sec` |

---

## 4. `SandboxBudgetProfile` Integrity

The `SandboxBudgetProfile` Pydantic model (frozen, `extra="forbid"`) consolidates all operator-defined limits in one validated structure:

- `max_request_cost_usd = 0.21`
- `max_spend_usd = 4.13`
- `global_hard_cap_usd = 50.0`
- `cartesia_max_chars_per_turn = 4096`
- `cartesia_max_chars_per_session = 81920`
- `cartesia_max_turns_per_session = 20`
- `openrouter_max_input_tokens = 4000`
- `openrouter_max_output_tokens = 1024`
- `deepgram_max_session_duration_sec = 300.0`
- `allow_live_execution = False`

Validation rejects: negative values, `max_spend_usd > global_hard_cap_usd`, `global_hard_cap_usd > 50.0`, `allow_live_execution = None`.

Confirmed by `test_b1_proposed_sandbox_profile_validates` and `test_27_malformed_and_negative_limits_are_rejected` (both PASS).

---

## 5. What This Phase Does NOT Cover

- Actual live provider credential provisioning — NOT authorized, NOT done.
- Independently verified Cartesia account credit balance — relies on operator-provided configuration.
- ElevenLabs accounting — ElevenLabs retained as alternative; not selected for sandbox.
- Deepgram character accounting — Deepgram billing is duration-based; character counting is out of scope for this provider.

---

## 6. Enforcement Boundary Diagram

```
LLM Request:
  pre-dispatch: input_tokens ≤ 4000, output_cap ≤ 1024, reserve cost ≤ $0.21
      → OpenRouter HTTP (offline: mock)
  post-response: validate usage, fail-closed on cache-write, ambiguous on abort

TTS Request (Cartesia):
  pre-connection: reserve_turn() checks turns ≤ 20, turn_chars ≤ 4096, session_chars ≤ 81920, credit balance
      → Cartesia WebSocket (offline: mock)
  per-send: consume_chars() checks turn cap then session cap (atomic)
  turn-close: finalize_turn() — no budget restoration on cancel/ambiguous

Global:
  SandboxGuardrailController: session spend ≤ $4.13, global cap ≤ $50
```

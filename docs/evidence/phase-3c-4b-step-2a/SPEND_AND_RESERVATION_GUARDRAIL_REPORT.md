# Phase 3C.4B Step 2A: Spend & Reservation Guardrail Report

**Date:** `2026-11-28`

---

## 1. Preserved Sandbox Limits (§7)

Verified intact on `SandboxGuardrailConfig` in [qualification_guardrails.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/qualification_guardrails.py) (`test_step2a_spend_cap_concurrent_atomicity_ambiguous_retention_and_limits`):

| Limit | Maximum Allowed | Config Default Verified |
| :--- | :---: | :---: |
| Total sandbox budget | `USD 50.00` | `50.0` (`DEFAULT_SANDBOX_MAX_SPEND_USD`) |
| Currency | `USD` | `"USD"` (non-USD fails closed) |
| Provider requests | `100` | `100` |
| Prompts | `50` | `50` |
| Sessions | `10` | `10` |
| Concurrent sessions | `2` | `2` |
| Run duration | `300 seconds` | `300.0` |
| Live execution toggle | `False` | `False` |

---

## 2. Reservation & Settlement Guarantees

1. **Pre-Dispatch Atomic Check:** Under `self._lock`, `reserve_request` enforces duration, request cap, prompt cap, pricing presence (`UNKNOWN_PROVIDER_PRICE`), and `confirmed_provider_spend_usd + estimated_reserved_usd + retained_ambiguous_usd + est_cost <= max_spend_usd`.
2. **Thread Safety:** Verified under 8-worker `ThreadPoolExecutor` racing 10 concurrent reservations (`max_spend_usd=0.06`, `est_cost=0.025`): exactly `2` reservations admitted (`$0.050 <= $0.06`), `8` rejected with `BUDGET_CAP_EXCEEDED`.
3. **Conservative Ambiguous Retention:** `TIMEOUT`, `CANCELLED`, `FAILED_NETWORK`, and `AMBIGUOUS` outcomes shift reserved funds into `retained_ambiguous_usd` so uncertain calls reduce remaining headroom until manually reconciled.
4. **Actual Spend Incurred in Step 2A:** **`$0.00 USD`**.

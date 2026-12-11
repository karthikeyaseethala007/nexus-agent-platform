# Phase 3C.4D Step 2G: Per-Request & Single-Session Budget Model

**Date:** `2026-11-28`  
**Decision Guard:** `max_request_cost_usd` remains **`None` (UNSET)**. No numeric ceiling is invented or configured in code/env/DB here.

---

## 1. Cost Decomposition Model (By Provider & Granularity)

Per Step 2E architecture (`SandboxGuardrailController` + `GuardedOpenRouterRuntime`):

1. **STT Session Exposure (Deepgram `nova-3` EN PAYG — Session-Level Permit):**
   $$\text{STT}_{\max} = \text{round}\!\left(\frac{\min(D_{\text{stt}},\ 300.0)}{60.0} \times 0.0077 + 10^{-6},\ 6\right)$$
   * Verified PAYG source: `qualification_guardrails.py:469` (`$0.0077/min`).
   * At $D_{\text{stt}} = 300.0\text{s}$: **`$0.038501 USD`** (max per 5-min session, assuming operator confirms PAYG billing and zero paid add-ons).

2. **LLM Turn Exposure (OpenRouter `openai/gpt-4o-mini` — Turn-Level Prompt Permit):**
   $$\text{LLM}_{\max} = \text{round}\!\left(\frac{P_{\max}}{1{,}000{,}000} \times 0.15 + \frac{O_{\max}}{1{,}000{,}000} \times 0.60 + 10^{-6},\ 6\right)$$
   * Verified source: `PricingCatalogue` (`pricing_catalogue.py:346`) & Step 2B public doc audit (`2026-11-28`).
   * Cache reads (`$0.075/1M`) never exceed standard input (`$0.15/1M`).
   * Cache write rate is `None` (`NOT_PUBLISHED`): worst-case pre-dispatch uses `standard_input_usd_per_m` (`$0.15`), and any non-zero runtime `cache_write_tokens > 0` fails closed to `SettlementStatus.UNKNOWN` retaining the reservation.
   * Reasoning tokens: `openai/gpt-4o-mini` has `supports_reasoning_effort=False`; if unexpected `reasoning_tokens` appear in usage, actual settlement bills at output rate (`$0.60/1M`) once.
   * **Operator Limit Choice Needed:** Explicit `P_max` (`standard_input_token_limit <= 128000` for `gpt-4o-mini`) and `O_max` (`max_tokens`, default `WorkerSessionSpec.llm_max_tokens=1024`).
   * *Verified Example at $P_{\max} = 4{,}000$, $O_{\max} = 1{,}024$:* `(4000/1e6)*0.15 + (1024/1e6)*0.60 + 1e-6 = $0.001215 USD` *(not a selected ceiling — illustrative only)*.

3. **TTS Turn Exposure (Cartesia `sonic-3` — Turn-Level Permit):**
   $$\text{TTS}_{\max} = \text{round}\!\left(\left(\text{Chars}_{\max} \times 1\ \text{credit/char}\right) \times R_{\text{cartesia\_usd\_per\_credit}} + 10^{-6},\ 6\right)$$
   * Credit unit (`1 credit/char` for `sonic-3`, `MAX_TTS_TEXT_CHARS = 4096`) inspected in repo (`qualification_guardrails.py:671`, `contracts.py:23`).
   * **MISSING ACCOUNT-SPECIFIC RATE:** $R_{\text{cartesia\_usd\_per\_credit}}$ (`USD/credit` or effective tier rate including/excluding plan allowance & overages) is **MISSING / UNVERIFIED**.
   * **Missing Usage Limit Note:** While single-request text is capped at `4,096` chars, incremental streaming across clauses (`CartesiaIncrementalTTSSession.send_text`) also depends on bounding cumulative spoken characters per turn (via `llm_max_tokens` and/or cumulative clause char guard).

4. **Additional Billable Operations (Telemetry / Retries / Ambiguous Retain):**
   * Consumed single-use permits cannot be reused by retries/reconnects; retries create fresh reservations guarded against `max_spend_usd = $50.00`.
   * Post-dispatch aborts, barge-ins, timeouts, and `UNKNOWN` usage permanently consume `_retained_ambiguous_usd` (never treated as `$0.00`).
   * Single session (`max_sessions=1`, `max_concurrent_sessions=1`), so aggregate single-session cap = `STT_max + N_turns * (LLM_max + TTS_max) <= max_spend_usd <= $50.00`.

---

## 2. Fail-Closed Verification With Missing Inputs

Because **`R_cartesia_usd_per_credit` is MISSING** and operator request caps (`max_request_cost_usd`, `P_max`, `O_max`, `Chars_max`) are unset:
1. **`max_request_cost_usd` stays `None`** (zero invented ceiling).
2. **`SandboxGuardrailController.reserve_request(..., LIVE)`** and **`issue_live_connection_permit(..., LIVE)`** fail closed immediately with **`INVALID_BUDGET_CONFIG`** (`max_request_cost_usd` unset).
3. Even if `max_request_cost_usd` were populated without a Cartesia rate, Cartesia `build_verified_sandbox_pricing` and `issue_live_connection_permit` fail closed with **`UNKNOWN_PROVIDER_PRICE`**.
4. **Combined Fail-Closed Confirmed:** Zero live provider connections can open until verified Cartesia pricing and explicit numeric ceilings are supplied (`test_06`, `test_07` verified).

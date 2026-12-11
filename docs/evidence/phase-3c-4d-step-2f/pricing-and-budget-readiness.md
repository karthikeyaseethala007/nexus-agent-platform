# Phase 3C.4D Step 2F: Pricing & Budget Readiness Report

**Date:** `2026-11-28`

---

## 1. Pricing Verification Inventory

| Component / Model | Rate Source | Verified / Current Value | Cache / Exposure Handling | Readiness Status |
| :--- | :--- | :--- | :--- | :---: |
| **`openai/gpt-4o-mini`** | Step 2B docs (`2026-11-28`) + [pricing_catalogue.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/pricing_catalogue.py#L346) | Input `$0.15 / 1M`, Output `$0.60 / 1M`, Cache Read `$0.075 / 1M` (`VERIFIED`); `128k` ctx, `16,384` max out | Cache Write: `None` (`NOT_PUBLISHED` separate fee). `reconcile_openrouter_cost` fails closed (`UNKNOWN_PROVIDER_PRICE` -> `UNKNOWN` + retained reservation) if `cache_write_tokens > 0` | **Verified** *(live latency untested)* |
| **`openai/gpt-4o`** *(withheld fallback)* | Step 2B + `pricing_catalogue.py:345` | Input `$2.50 / 1M`, Output `$10.00 / 1M`, Cache Read `$1.25 / 1M` | Same fail-closed cache-write guard; disabled unless separate approval | Withheld by Scope |
| **`Deepgram nova-3` (EN PAYG)** | [qualification_guardrails.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/qualification_guardrails.py#L469-L523) | `$0.0077 / minute` (`$0.038501 USD` worst-case bound at `300.0s` `stt_max_duration_sec`) | Session-level permit bounded to `<= 300s`; non-EN/add-ons fail closed (`UNKNOWN_PROVIDER_PRICE`) | **Verified** *(live WS untested)* |
| **Selected TTS (`Cartesia` or `ElevenLabs`)** | `qualification_guardrails.py:670-696` | **`UNKNOWN_PROVIDER_PRICE`** (Cartesia `sonic-3` `1 credit/char` or ElevenLabs `eleven_turbo_v2_5` `0.5 credits/char`; USD workspace-tier rate missing) | Fails closed before TTS WS connection (`test_07` verified); max `4,096` chars/request (`MAX_TTS_TEXT_CHARS=4096`) | **`BLOCKED / PENDING`** |
| **Global & Per-Request Caps** | `SandboxGuardrailConfig` | `max_spend_usd = $50.00` (USD), `max_duration_sec = 300.0s`, `max_requests = 100`, `max_prompts = 50`, `max_sessions = 1` (Step 3 target), `max_concurrent_sessions = 1`, **`max_request_cost_usd = None`** | Unset `max_request_cost_usd` fails closed pre-dispatch (`INVALID_BUDGET_CONFIG`); retries/ambiguous/cancelled post-dispatch retain reservation in `_retained_ambiguous_usd` | **`PENDING`** (`MAX_REQUEST_COST_USD=PENDING`) |

---

## 2. Worst-Case Exposure Components Covered by Guardrails

All exposure buckets are enforced fail-closed without treating `UNKNOWN` as `$0.00`:
1. **OpenRouter input, output, reasoning, & cache reads/writes:** `validate_and_estimate_openrouter_request` reserves conservative worst-case prompt + output/reasoning + cache rate before HTTP dispatch and fails closed on missing/conflicting/`0-0-0`/unknown cache-write usage (`reconcile_openrouter_cost`).
2. **Deepgram duration:** Bounded by `min(stt_max_duration_sec, max_duration_sec) <= 300s` (`$0.038501 USD` cap) under session permit.
3. **TTS characters:** Bounded by `MAX_TTS_TEXT_CHARS=4096`; cannot execute live until operator verified workspace-tier USD rate is registered.
4. **Retries, ambiguous dispatch, & concurrency:** Consumed single-use permits cannot be reused by retries/reconnects; post-dispatch failures/timeouts/cancellations retain reservation against USD `50.00` cap; session/concurrency slots enforce atomic locking.

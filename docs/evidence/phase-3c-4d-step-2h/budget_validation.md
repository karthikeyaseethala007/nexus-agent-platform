# Phase 3C.4D Step 2H: Budget Validation & Credit Model Distinction

**Date:** `2026-11-28`  
**Status:** Arithmetic validated **as a provisional overage-equivalent model only**; code enforcement (`cumulative TTS char cap <= 4,096`, `<= 81,920` session chars, `20`-turn cap, `4,000`-token default limit) and included-credit verification remain **`BLOCKED`**. No code, `max_request_cost_usd` (`None`), or `max_spend_usd` (`$50.00` cap) was changed.

---

## 1. Exact Budget Mathematics & Guardrail Rounding Reconciliation

Rounding convention directly observed in [qualification_guardrails.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/qualification_guardrails.py#L523,L596) and [openrouter_accounting.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/openrouter_accounting.py#L1305-L1308): `round(raw_cost + 1e-6, 6)` (adds a conservative `$0.000001` micro-dollar epsilon before rounding to 6 decimals, preventing silent downward truncation).

| Component | Basis & Source | Exact Raw Cost (USD) | Code `+1e-6` Rounded Estimate (USD) | Proposed Session Qty | Raw Total (USD) | Guardrail-Rounded Total (USD) |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| **Cartesia (`sonic-3`)** *(Provisional Startup Overage-Equivalent)* | Operator provisional `$45 / 1,000,000 credits`, `1 credit/char`, `4096 chars/turn` | `$0.184320` | `$0.184321` *(per turn)* | `20` turns (`81,920` chars) | **`$3.686400`** | `$3.686420` *(sum of 20 per-turn `+1e-6`)* / `$3.686400` *(batch)* |
| **Deepgram (`nova-3`, EN PAYG)** | `$0.0077 / 60s` (`qualification_guardrails.py:469`), `300s` max session | **`$0.038500`** | **`$0.038501`** | `1` session | `$0.038500` | **`$0.038501`** |
| **OpenRouter (`openai/gpt-4o-mini`)** | `4000 * $0.15/1M` (`$0.000600`) + `1024 * $0.60/1M` (`$0.0006144`), Step 2B + `pricing_catalogue.py:346` | **`$0.0012144`** | **`$0.001215`** *(reconciles Step 2G)* | `20` turns | `$0.024288` | **`$0.024300`** (`20 × $0.001215`) |
| **Total Session Base Exposure** | `1 STT + 20 LLM + 20 TTS` (`41` requests) | — | — | `41` reqs | **`$3.749188`** | **`$3.749221`** *(or `$3.749201`)* |
| **With 10% Margin (`× 1.10`)** | Conservative ceiling calculation (no downward rounding) | — | — | Session ceiling | `$4.124107` -> **`$4.13`** | `$4.124143` -> **`$4.13`** |

### Per-Request & Session Ceiling Assessment
1. **Proposed `max_request_cost_usd = USD 0.21`:** **Mathematically Sufficient** for every individual reservation (`$0.184321` single TTS turn <= `$0.21`; `$0.038501` STT session <= `$0.21`; `$0.001215` LLM turn <= `$0.21`; even combined LLM+TTS `$0.185536 <= $0.21`).
2. **Proposed `max_spend_usd = USD 4.13`:** **Mathematically Sufficient** (`$3.749221` worst-case + `$0.380779` headroom = `10.16%` margin, safely under existing `$50.00` global ceiling).
3. **Critical Enforcement Caveat:** Neither `$0.21` nor `$4.13` is currently configured in code (`max_request_cost_usd` remains `None`), and `$4.13` alone allows up to 22 TTS turns (~`90,112` chars) if retries occur — see `reservation_enforcement_audit.md` and `cumulative_tts_limit_audit.md`.

---

## 2. Included Credits vs Overage Representation (Task 2)

| Capability | Represented in Repo? | Observed Evidence |
| :--- | :---: | :--- |
| **Startup included monthly credit balance** | **No** | `PricingCatalogue` & `SandboxGuardrailController` track USD only; zero Cartesia entries or credit counters exist. |
| **Remaining available monthly credits (`>= 81,920`)** | **No** | Cannot be queried or verified offline without secrets/network calls -> **Unresolved Operator Verification Requirement**. |
| **Credit consumption for `81,920`-char session** | **USD Proxy Only** | `$45 / 1M` models conservative overage-equivalent USD exposure (`$3.6864`), NOT actual cash spend if absorbed by Startup included credits. |
| **Overage-disabled state (`overages = DISABLED`)** | **No** | No field/guard in `CartesiaStreamingTTS` or `SandboxGuardrailConfig`; cannot assume provider-side hard stop behaves identically to bounded pre-dispatch cancellation mid-session. |
| **Insufficient-credit runtime failure handling** | **Partial / Unverified** | Upstream WS `"error"` JSON raises `SpeechProviderFailureError` -> post-dispatch reservation retains conservatively in `_retained_ambiguous_usd`, but exact Cartesia insufficient-credit WS payload is **untested live**. |

# Phase 3C.4D Step 2F: Operator Input Status

**Date:** `2026-11-28`  
**Verification Basis:** Direct inspection of `docs/evidence/phase-3c-4d-step-2d/operator-decision-sheet.md`, `.env.example`, `poc/voice-agent/config.example.json`, `poc/voice-agent/src/config.py`, `poc/voice-agent/src/core/pricing_catalogue.py`, and key-name-only env scan (`NO_MATCHING_ENV_VARS_SET`). No secrets accessed.

---

## 1. Decision A — TTS Provider Selection & Tier Rate Metadata

**`TTS_PROVIDER_DECISION=PENDING`**

Neither `Cartesia` nor `ElevenLabs` has an approved operator selection record in any non-secret configuration source. *(Note: `poc/voice-agent/config.example.json` is an example template listing legacy defaults `"tts_provider": "mock"`, `Cartesia sonic-3.6` with `"CARTESIA_API_KEY"`, and `ElevenLabs eleven_flash_v2_5` with `"ELEVENLABS_API_KEY"` — none constitute an operator Step 3 qualification selection or Phase 3C verified workspace tier rate.)*

| Required Field (§4) | Expected Value / Constraint | Current Status | Provenance Classification |
| :--- | :--- | :--- | :--- |
| **`tts_provider`** | Exactly `Cartesia` (`CartesiaStreamingTTS`) OR `ElevenLabs` (`ElevenLabsStreamingTTS`) | **`PENDING`** | Missing Information (Blocker) |
| **`voice_id`** | Sandbox voice UUID / ID matching selected provider (`voice_id` exists only as placeholder defaults in PoC template `config.example.json`) | **`PENDING`** | Missing Information (Blocker) |
| **`model_id`** | `sonic-3` (Cartesia) OR `eleven_turbo_v2_5` (ElevenLabs) | Adapter defaults present (`cartesia_adapter.py:61`, `elevenlabs_adapter.py:62`); operator selection **`PENDING`** | Directly Inspected Code Defaults / Pending Selection |
| **`workspace_tier`** | Actual operator sandbox subscription tier name | **`PENDING`** | Missing Information (Blocker) |
| **`verified_usd_rate`** | Verified effective USD per character / 1k chars for the sandbox tier (cannot infer advertised rates) | **`PENDING`** (`UNKNOWN_PROVIDER_PRICE` in `qualification_guardrails.py:670-696`) | Missing Information (Blocker) |
| **`pricing_unit`** | Credits per character converted via `verified_usd_rate` (max `4,096` chars/request) | Code notes `1 credit/char` (`sonic-3`) / `0.5 credits/char` (`eleven_turbo_v2_5`); USD mapping **`PENDING`** | Directly Inspected + Pending Operator Mapping |
| **`pricing_source`** | Official billing/invoice/plan source URL or operator billing export | **`PENDING`** | Missing Information |
| **`pricing_verification_date`** | Verification date matching operator plan review | **`PENDING`** | Missing Information |
| **API-Key Env Name** | `NEXUS_SANDBOX_CARTESIA_API_KEY` or `NEXUS_SANDBOX_ELEVENLABS_API_KEY` | Env key check: **UNSET** (`NO_MATCHING_ENV_VARS_SET`) | Static Key-Name-Only Inspection |

---

## 2. Decision B — Maximum Per-Request Cost Ceiling

**`MAX_REQUEST_COST_USD=PENDING`**

| Required Field (§4) | Current Value in Code & Config | Constraints Verified | Status |
| :--- | :---: | :--- | :--- |
| **`max_request_cost_usd`** | **`None`** (`SandboxGuardrailConfig.max_request_cost_usd` & `OpenRouterBudgetPolicy.max_request_cost_usd`) | Must be explicit positive finite USD amount `<= $50.00` covering worst-case STT, TTS, and OpenRouter exposure; never inferred from global cap | **`PENDING`** (Blocker; fails closed via `INVALID_BUDGET_CONFIG`) |

---

## 3. Initial Model Scope (Directly Verified Fixed)

- **`openai/gpt-4o-mini`:** Primary initial candidate (`OPENROUTER_PRICING_VERIFICATION.md` + `pricing_catalogue.py:346`).
- **`openai/gpt-4o`:** Disabled fallback (requires separate approval).
- **`qwen/qwen3-235b-a22b` & `openai/gpt-6.2-astra-pro`:** Excluded (`OF-2B-02`, `is_voice_certified=False`).

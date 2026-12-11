# Phase 3C.4B Step 2A: Open Findings Register

**Date:** `2026-11-28`

---

## Blockers Remaining Before Step 2B Live Qualification Can Begin

| ID | Severity | Area | Status | Description & Exact Next Prerequisite |
| :--- | :---: | :--- | :--- | :--- |
| `OF-3C4B-S2A-01` | **Critical (Blocker)** | `CENTRAL` Credentials | Missing / Blocked | Dedicated non-production keys for `deepgram`, `cartesia`, `elevenlabs`, and `openrouter` are NOT provisioned in environment variables or `__nexus_central__`. Operator must provision them out-of-band without exposing values in conversation. |
| `OF-3C4B-S2A-02` | **High (Blocker)** | Cartesia & ElevenLabs Unit Pricing | Missing / Blocked | Cartesia `sonic-3` (`Pro` `$0.065/1k` overage vs `Scale` `$0.038/1k` overage) and ElevenLabs `eleven_turbo_v2_5` (`0.5 credits/char` plan-dependent USD conversion) remain explicitly blocked (`UNKNOWN_PROVIDER_PRICE`) because CENTRAL workspace plan tiers and overage settings are unverified. Confirm exact tier pricing and supply verified unit rates before enabling those legs. |
| `OF-3C4B-S2A-03` | **Medium (Blocker)** | OpenRouter Control-Plane Model Selection | Missing / Blocked | `OPENROUTER_MODEL` / `OPENROUTER_DEFAULT_MODEL` env vars are unset and PostgreSQL `control_model_configs` has `0` rows; `.env.example` lists `meta-llama/llama-3.3-70b-instruct` (absent from `ModelManager.catalog` and `PricingCatalogue`). Operator must explicitly choose an approved catalogued model (`openai/gpt-4o-mini` for voice turns or `anthropic/claude-sonnet-4.5` for non-voice reasoning) and seed `control_model_configs` before Step 2B. |
| `OF-3C4B-S2A-04` | **Gate** | Live Execution Triple Lock | Not Authorized | `REAL_PROVIDER_BENCHMARKS_ENABLED`, `NEXUS_PHASE3C4B_LIVE_AUTHORIZED`, and `SandboxGuardrailConfig.allow_live_execution` remain intentionally disabled until explicit separate Step 2B authorization. |

*(Non-blocking note: `deepgram` `nova-3` EN PAYG streaming pricing (`$0.0077/min` -> `$0.038501` at 300s max duration) and OpenRouter catalogued pricing (`openai/gpt-4o-mini` -> `$0.019815` at default `ChatRequest` / `$0.029031` at full `16384` out) are implemented & locally tested offline, though not yet externally verified against a sandbox invoice.)*

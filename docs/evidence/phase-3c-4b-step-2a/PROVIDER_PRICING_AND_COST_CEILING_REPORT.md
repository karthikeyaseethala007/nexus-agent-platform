# Phase 3C.4B Step 2A: Provider Pricing & Cost Ceiling Report

**Date:** `2026-11-28`  
**Zero-Inference Rule Enforced:** Unverified or subscription-tier-dependent pricing remains strictly blocked with `UNKNOWN_PROVIDER_PRICE`.

---

## 1. Per-Provider Pricing & Bounded Request Ceiling Audit

| Provider & Model | Adapter Billing Dimension | Authoritative Source & Retrieval Date | Unit Rate | Hard Request Bound | Max Cost / Request (USD) | Status |
| :--- | :--- | :--- | :--- | :--- | :---: | :---: |
| **Deepgram STT** (`deepgram-nova3`, `model="nova-3"`, `language="en-US"`) | Audio stream duration (seconds, per-sec PAYG billing, no paid add-ons enabled in [deepgram_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/deepgram_adapter.py)) | `https://deepgram.com/pricing` (repo [cost-model.md](file:///Users/karthikeya.s/Documents/agent/docs/architecture/cost-model.md) `2026-11-22`; web check `2026-11-28`) | `$0.0077 / minute` (`$0.0001283333 / sec`) | `max_stream_duration_sec=300.0` (`SandboxGuardrailConfig.max_duration_sec`) *(or `60.0s` = `$0.007701`)* | **`$0.038501`** (at 300s cap) | **VERIFIED & BOUNDED** *(Configured offline; not externally verified on sandbox invoice)* |
| **OpenRouter LLM** (`openai/gpt-4o-mini` verified candidate; requires explicit `model_id` config) | Prompt + cached + completion tokens ([OpenRouterAdapter](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_adapters.py), `stream_options={"include_usage": true}`) | [pricing_catalogue.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/pricing_catalogue.py) & `https://openrouter.ai/api/v1/models` (`2026-11-22`; web check `2026-11-28`) | `$0.15 / 1M` input tokens; `$0.60 / 1M` output tokens | `max_prompt_tokens=128000`, `max_output_tokens=1024` (default `ChatRequest`) *(full `16384` out = `$0.029031`)* | **`$0.019815`** (`$0.029031` at full 16k out) | **VERIFIED ONLY WHEN EXPLICIT MODEL CONFIGURED** *(Currently `UNKNOWN_PROVIDER_PRICE` in live readiness because active model is unset)* |
| **Cartesia TTS** (`cartesia-sonic3`, `model_id="sonic-3"`) | Input transcript characters ([contracts.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/contracts.py): `MAX_TTS_TEXT_CHARS=4096`) | `https://cartesia.ai/pricing` (`2026-11-28`) vs repo `sonic-3.6` note (`2026-11-22`) | **1 credit/char**; USD varies by subscription tier & overage (`Pro` `$0.065/1k` overage, `Startup` `$0.045/1k`, `Scale` `$0.038/1k`) | `4096` chars/request (unpriced until account tier known) | **UNSET** | **BLOCKED (`UNKNOWN_PROVIDER_PRICE`)** |
| **ElevenLabs TTS** (`elevenlabs-turbo-v2_5`, `model_id="eleven_turbo_v2_5"`) | Input transcript characters (`MAX_TTS_TEXT_CHARS=4096`) | `https://elevenlabs.io/pricing` (`2026-11-28`); absent from [pricing_catalogue.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/pricing_catalogue.py) | **0.5 credits/char** (`500 credits/1k chars`); USD varies by unprovisioned API plan/overage tier | `4096` chars/request (unpriced until account tier known) | **UNSET** | **BLOCKED (`UNKNOWN_PROVIDER_PRICE`)** |

---

## 2. Fail-Closed Mechanics Verified Locally

- `compute_deepgram_max_request_cost_usd` rejects non-`nova-3` models, multilingual (`language="multi"`), paid add-ons, or durations outside `(0, 300.0]` (`UNKNOWN_PROVIDER_PRICE` / `INVALID_BUDGET_CONFIG`).
- `compute_openrouter_max_request_cost_usd` rejects unset, uncatalogued (`meta-llama/llama-3.3-70b-instruct`), or `UNVERIFIED_ESTIMATE` models (`UNKNOWN_PROVIDER_PRICE`).
- `SandboxGuardrailController` rejects `cartesia`, `elevenlabs`, unconfigured `openrouter`, and unknown providers (`UNKNOWN_PROVIDER_PRICE`) — never coercing unknown prices to `$0.00`.
- Aggregate limits (`100 * $0.038501 = $3.85`, `100 * $0.029031 = $2.90`) fit safely within the USD `50.00` ceiling.

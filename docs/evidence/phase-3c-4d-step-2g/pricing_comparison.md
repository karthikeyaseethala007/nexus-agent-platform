# Phase 3C.4D Step 2G: Provider Pricing Comparison & Verification Inventory

**Date:** `2026-11-28`  
**Scope:** Strictly read-only inspection of `Cartesia` (provisional TTS candidate), `Deepgram` (STT), and `OpenRouter` (`openai/gpt-4o-mini` candidate). `ElevenLabs` retained only as unselected alternative. Zero external calls executed; zero unverified prices promoted to confirmed.

---

## 1. Cartesia (Provisional TTS Candidate)

* **Phase 3C Adapter & Protocol ([cartesia_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/cartesia_adapter.py)):**
  * Engine ID: `"cartesia-sonic3"` | Model ID: **`"sonic-3"`** (`api_version="2024-06-10"`, WS URL `wss://api.cartesia.ai/tts/websocket?cartesia_version=2024-06-10`, auth headers `X-API-Key`, `Cartesia-Version: 2024-06-10`, output `pcm_s16le` mono `24000 Hz`, supported `8000/16000/24000/48000`).
  * Incremental streaming: `CartesiaIncrementalTTSSession` (`context_id` + `"continue": true` / `false` + upstream `{"context_id": ..., "cancel": true}`).
* **Voice ID:** Not configured on `CartesiaStreamingTTS.__init__`; supplied per request via `SpeechGenerationRequest.voice_id` / `WorkerSessionSpec.tts_voice_id`. Legacy PoC `config.py:37` / `config.example.json:23` contain placeholder `"a0e99841-438c-4a64-b679-ae501e7d6091"`, NOT verified against the sandbox workspace.
* **Max Characters Per TTS Turn:** `MAX_TTS_TEXT_CHARS = 4096` ([contracts.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/contracts.py#L23)); bounded at `SpeechGenerationRequest.text` (`max_length=4096`).
* **Model & Version Support Check:** `"sonic-3"` matches `src/voice_engine/cartesia_adapter.py`, `src/speech/cartesia_tts.py`, and `src/speech/factory.py` (while legacy `poc/voice-agent/src/config.py:36` & `config.example.json:22` list `"sonic-3.6"`). Acceptance of `"sonic-3"` + `cartesia_version="2024-06-10"` by live Cartesia servers is **UNVERIFIED** (`0` live calls; injected offline tests only).
* **Account Tier, Credit Model, & Subscription Separation (`qualification_guardrails.py:670-682`):**
  * Assumed metering: `1 credit / input character`.
  * Missing: Verified sandbox account tier (`Pro` / `Scale` / etc.), verified effective USD/credit & overage USD/1k-credit rate, and separation of included monthly credits vs overage vs base subscription fee. Currently **`PricingCatalogue` has NO Cartesia entry** -> fails closed with **`UNKNOWN_PROVIDER_PRICE`**. Public overage figures (`$0.065/1k` vs `$0.038/1k` cited in guardrail docstrings as rationale for refusing inference) are **NOT** treated as the account's confirmed effective rate.

---

## 2. Deepgram (STT)

* **Configured Model & Language ([deepgram_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/deepgram_adapter.py)):** `model = "nova-3"`, `language = "en-US"`, `encoding = "linear16"`, `channels = 1`, `sample_rate = 16000` (legacy `src/config.py:28` uses `"en"`).
* **Maximum STT Session Duration:** `300.0` seconds (`SandboxGuardrailConfig.max_duration_sec=300.0`, `WorkerSessionSpec.stt_max_duration_sec=300.0`).
* **Enabled Add-Ons:** `compute_deepgram_max_request_cost_usd` enforces `addons_enabled=False` (paid add-ons fail closed with `UNKNOWN_PROVIDER_PRICE`). WS URL enables core features `punctuate=true`, `interim_results=true`, `endpointing=300`, `vad_events=true` (optional `utterance_end_ms=None`). No paid add-on flags (`diarize`, `redact`, `smart_format`, `keyterm`) enabled.
* **Configured Rate & Max Cost (`qualification_guardrails.py:469-523`):**
  * Rate: `DEEPGRAM_NOVA3_MONOLINGUAL_PAYG_USD_PER_MIN = 0.0077` (`verified 2026-11-28`, `https://deepgram.com/pricing`).
  * Max 300s session cost: `round((300.0 / 60.0) * 0.0077 + 1e-6, 6) = $0.038501 USD`.
* **Account Mismatch Risk:** Assumes PAYG monolingual EN billing (`$0.0077/min`); does not verify whether the operator's sandbox account is on a different committed tier, rounding increment, or has account-level add-ons enabled, and Deepgram is stored as a guardrail constant rather than in `PricingCatalogue`.

---

## 3. OpenRouter (`openai/gpt-4o-mini`)

* **Configured Candidate Model ([pricing_catalogue.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/pricing_catalogue.py#L346), `model_manager.py:656`):** `openai/gpt-4o-mini` (`openai/gpt-4o` fallback disabled; `qwen/qwen3-235b-a22b` & `openai/gpt-6.2-astra-pro` excluded).
* **Verified Rates (`2026-11-28` Step 2B docs + `PricingCatalogue`):**
  * Input: **`$0.15 / 1M` tokens** (`VERIFIED`)
  * Output: **`$0.60 / 1M` tokens** (`VERIFIED`)
  * Cache Read: **`$0.075 / 1M` tokens** (`VERIFIED`, prefixes `> 1,024` tokens)
  * Cache Write: **`None` (`NOT_PUBLISHED` separate fee)** -> fails closed (`UNKNOWN_PROVIDER_PRICE` -> `SettlementStatus.UNKNOWN` + retained reservation) whenever `(cache_write_tokens or 0) > 0`.
* **Reasoning & Token Limits:**
  * `supports_reasoning_effort = False` (passing `reasoning_effort` rejected pre-dispatch). If any upstream response includes `reasoning_tokens` or `total_tokens > prompt + completion`, `extract_openrouter_raw_usage` + `compute_openrouter_actual_cost_with_reasoning` disambiguates without double/under-counting.
  * Context window: `128,000` tokens (`model_manager.py:660`) | Max output tokens: `16,384` (`model_manager.py:661`; `WorkerSessionSpec.llm_max_tokens = 1024`; `require_explicit_output_cap = True`).
  * Missing/0-0-0/malformed/aborted SSE usage settles strictly as `UNKNOWN` and retains reservation (`fail_closed`).

---

## 4. Consolidated Comparison Table

| Provider / Model | Unit Price(s) | Status | Bounded Max in Code | Missing / Assumption |
| :--- | :--- | :---: | :--- | :--- |
| **Deepgram (`nova-3`, EN)** | `$0.0077 / min` | **Verified PAYG Rate** *(account plan unconfirmed)* | `300.0s` -> `$0.038501 USD` | Confirm account matches PAYG EN rate & billing rounding |
| **OpenRouter (`openai/gpt-4o-mini`)** | `$0.15` in / `$0.60` out / `$0.075` cache-read per 1M; cache-write `None` | **Verified** *(cache-write intentionally fail-closed)* | `128k` ctx (`policy default 272k`), `llm_max_tokens=1024` | Tighten `OpenRouterBudgetPolicy.standard_input_token_limit <= 128000` |
| **Cartesia (`sonic-3`)** | `1 credit/char`; **USD/credit UNKNOWN** | **`PENDING_VERIFIED_PRICING`** | `MAX_TTS_TEXT_CHARS=4096` per request | Account tier, included vs overage USD/credit rate, `voice_id` missing |

# Phase 3C.4D Step 2G: Operator Inputs Required (Manual Dashboard Checklist)

**Date:** `2026-11-28`  
**Security Rule:** Record ONLY non-secret account, tier, model, voice, and numeric limit metadata below. **NEVER paste API keys, tokens, passwords, or private credentials into prompts or documents.**

---

## 1. Cartesia (Provisional TTS Candidate)
- [ ] **Account Plan / Tier Name:** Verified sandbox tier (e.g., Free, Starter, Pro, Scale, Custom Enterprise).
- [ ] **Credit Allowance vs Overage Structure:** Monthly included credits, whether qualification runs consume included credits or billed overage, and effective **USD per 1,000 credits (or USD per character)** rate + dashboard pricing URL/date.
- [ ] **Base Subscription Fee Treatment:** Confirm base subscription fee exclusion vs amortized cost policy.
- [ ] **Confirmed Model ID & WS Version:** Confirm target sandbox model (`sonic-3`) and WebSocket `Cartesia-Version` (`2024-06-10` vs newer supported version on workspace).
- [ ] **Selected Voice ID:** Valid non-cloned stock sandbox `voice_id` enabled in the sandbox workspace (`is_cloned_voice=False`).

## 2. Deepgram (STT)
- [ ] **Account Plan & Effective Rate:** Confirm sandbox account plan (`Pay As You Go` vs Growth/Custom), actual **USD per minute** (or per second) rate for **`nova-3`** monolingual `en-US`, and minimum billing increment.
- [ ] **Add-Ons Audit:** Confirm no paid add-ons (diarization, redaction, smart_format, keyterm boosting, multilingual) are billed or enabled by project defaults (`addons_enabled=False`).

## 3. OpenRouter (`CENTRAL` Mode)
- [ ] **Model & Config Binding:** Confirm sandbox PostgreSQL control-plane row for `openai/gpt-4o-mini` (`credential_mode='CENTRAL'`, fallback models empty/disabled, `ExecutionMode.LIVE_ONLY`) and out-of-band sandbox key seeded under `__nexus_central__`.
- [ ] **Routing Preferences:** Confirm zero custom provider overrides/fallbacks altering `openai/gpt-4o-mini` listed rate (`$0.15/$0.60/$0.075`) and confirm dashboard hard spend cap on the sandbox OpenRouter key.

## 4. Per-Request & Session Usage Bounds (Step 3 Single Session)
- [ ] **Max STT Duration (`stt_max_duration_sec`):** Confirm integer/float seconds `<= 300.0s`.
- [ ] **Max LLM Input Tokens (`standard_input_token_limit`):** Confirm cap `<= 128,000` (recommended small single-session bound).
- [ ] **Max LLM Output Tokens (`llm_max_tokens`):** Confirm explicit cap `<= 16,384` (e.g., `512` or `1024`).
- [ ] **Max TTS Characters Per Turn & Session:** Confirm bounded char cap `<= 4,096` chars/request (and max turns per session).
- [ ] **Max Requests (`max_requests`) & Max Prompts (`max_prompts`):** Confirm tight single-session counts (`<= 100` / `<= 50`).
- [ ] **Numeric `max_request_cost_usd` & `max_spend_usd`:** Explicitly choose finite positive **`max_request_cost_usd`** `<= max_spend_usd <= 50.00 USD`.

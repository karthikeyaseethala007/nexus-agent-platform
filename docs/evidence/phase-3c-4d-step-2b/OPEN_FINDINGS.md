# Phase 3C.4D Step 2B: Open Findings Register

**Date:** `2026-11-28`

---

| Finding ID | Severity | Area | Status | Details |
| :--- | :---: | :--- | :--- | :--- |
| `OF-2B-01` | **Blocker (Live Exec)** | `CENTRAL` Credentials Unconfigured | **Open** | All 4 provider `CENTRAL` sandbox credentials (`openrouter`, `deepgram`, `cartesia`, `elevenlabs`) remain unprovisioned (`CREDENTIAL_SOURCE_UNCONFIGURED`). |
| `OF-2B-02` | **Blocker (`qwen/qwen3-235b-a22b`)** | Pricing Ambiguity | **Open (`AMBIGUOUS`)** | Repo lists `$0.20/$0.60/$0.05` while live OpenRouter multi-provider routes span variable pricing (`~$0.09–$0.455` in, `~$0.55–$3.50` out) and `cache_write` is `NOT_PUBLISHED`. Requires exact provider pinning before live test. |
| `OF-2B-03` | **Informational / Safety** | Candidate `cache_write_usd_per_m` | **Kept `None` (`UNKNOWN`)** | OpenRouter pre-GPT-5.6 OpenAI prompt caching docs state zero separate cache-write fee for `gpt-4o-mini` & `gpt-4o`, while repo `cache_write_usd_per_m` stays `None`; `reconcile_openrouter_cost` now fails closed (`UNKNOWN`) if any non-zero `cache_write_tokens` arrives. |
| `OF-2B-04` | **Architectural Gap** | Speech Provider `TENANT` Vault Separation | **Partial** | `DeepgramStreamingSTT`, `CartesiaStreamingTTS`, and `ElevenLabsStreamingTTS` support `CENTRAL` sandbox env/arg isolation cleanly, **but** unlike OpenRouter KMS DB rows (`__nexus_central__` vs `tenant_id`), lack encrypted per-tenant DB credential rows for future multi-tenant BYOK `TENANT` STT/TTS isolation. |
| `OF-2B-05` | **Fixed in Step 2B** | Unknown Cache-Write Billing + Live Transport Attribution | **Resolved** | `reconcile_openrouter_cost` fails closed (`UNKNOWN_PROVIDER_PRICE`) when `cache_write_tokens > 0` hits `cache_write_usd_per_m=None`; `resolve_llm_transport_mode` handles live vs injected `GuardedOpenRouterAdapter`. |
| `OF-3C4B-02` | **Policy Intact** | Astra Pro Non-Voice Status | **Blocked (`is_voice_certified=False`)** | `openai/gpt-6.2-astra-pro` stays non-voice-certified and excluded from voice candidate routing. |

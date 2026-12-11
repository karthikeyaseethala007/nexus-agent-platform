# Phase 3C.4D Step 2B: CENTRAL Credential Configuration Readiness

**Date:** `2026-11-28`  
**Security Rule:** Zero actual secret values read, copied, printed, or provisioned (`NO_PROVIDER_ENV_VARS_SET` verified safely by key name only).

---

## 1. Per-Provider `CENTRAL` Readiness Table

| Provider | Expected Mechanism & Reference | Config Field Exists? | Missing Fails Closed? | Excluded from Logs & Errors? | `CENTRAL` vs `TENANT` Isolated? | Non-Prod Sandbox Without Prod Secrets Possible? | Current Status |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **OpenRouter** | Runtime: `PostgresModelRepository.get_central_openrouter_credential` (encrypted KMS vault tenant `__nexus_central__`) or `central_openrouter_key_resolver`. Preflight: `NEXUS_SANDBOX_OPENROUTER_API_KEY` / `OPENROUTER_API_KEY` / `central_vault_presence` ([model_persistence.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_persistence.py#L2176-L2191), [qualification_guardrails.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/qualification_guardrails.py#L161-L195)). | **Yes** | **Yes** (`CredentialModeError` / `CREDENTIAL_SOURCE_UNCONFIGURED`) | **Yes** (`scrub_sensitive_string`, safe `CredentialPreflightResult`) | **Yes** (`CENTRAL` checks `__nexus_central__` + `tenant_quotas_usd`; `TENANT` checks tenant row only; zero fallback) | **Yes** (isolated sandbox env/vault key; `"prod"/"production"/"personal"` rejected) | **UNCONFIGURED (Blocker)** |
| **Deepgram** | Runtime: `DeepgramStreamingSTT(api_key_env="DEEPGRAM_API_KEY")` -> `resolve_provider_api_key` ([provider_adapters.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/provider_adapters.py#L167-L180), [config_schema.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/config_schema.py#L226)). Preflight: `NEXUS_SANDBOX_DEEPGRAM_API_KEY` / `DEEPGRAM_API_KEY`. | **Yes** | **Yes** (`SpeechUnauthorizedError` / `ConfigurationError` / `CREDENTIAL_SOURCE_UNCONFIGURED`) | **Yes** (no secret in exception or `preflight.model_dump()`) | **Partial** (Preflight separates `CENTRAL` vs `TENANT`; runtime adapter reads single-process env/explicit arg — no DB `TENANT` vault for Deepgram yet) | **Yes** (dedicated non-prod sandbox env key; production env blocked) | **UNCONFIGURED (Blocker)** |
| **Cartesia** | Runtime: `CartesiaStreamingTTS(api_key_env="CARTESIA_API_KEY")` -> `resolve_provider_api_key`, [config_schema.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/config_schema.py#L228). Preflight: `NEXUS_SANDBOX_CARTESIA_API_KEY` / `CARTESIA_API_KEY`. | **Yes** | **Yes** (`SpeechUnauthorizedError` / `CREDENTIAL_SOURCE_UNCONFIGURED`) | **Yes** | **Partial** (Preflight isolates modes; runtime adapter uses env/explicit arg without per-tenant DB vault) | **Yes** (dedicated non-prod sandbox env key; `"prod"` marker rejected) | **UNCONFIGURED (Blocker)** |
| **ElevenLabs** | Runtime: `ElevenLabsStreamingTTS(api_key_env="ELEVENLABS_API_KEY")` -> `resolve_provider_api_key`, [config_schema.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/config_schema.py#L230). Preflight: `NEXUS_SANDBOX_ELEVENLABS_API_KEY` / `ELEVENLABS_API_KEY`. | **Yes** | **Yes** (`SpeechUnauthorizedError` / `CREDENTIAL_SOURCE_UNCONFIGURED`) | **Yes** | **Partial** (Preflight isolates modes; runtime adapter uses env/explicit arg without per-tenant DB vault) | **Yes** (dedicated non-prod sandbox env key; `"prod"` marker rejected) | **UNCONFIGURED (Blocker)** |

---

## 2. Preflight Verdict Across All 4 Providers

Running `validate_credential_mode_preflight(credential_mode="CENTRAL", providers=("openrouter", "deepgram", "cartesia", "elevenlabs"), env_mapping={})` fails closed deterministically with **`CREDENTIAL_SOURCE_UNCONFIGURED`** and **`network_calls_attempted=0`**.

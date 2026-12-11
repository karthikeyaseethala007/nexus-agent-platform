# Phase 3C.4D Step 2F: Non-Secret Credential Readiness Report

**Date:** `2026-11-28`  
**Security Rule:** Environment inspection was strictly key-name-only (`env | cut -d= -f1`). Database/KMS secret payloads were NOT accessed or queried. Zero `getenv()` secret reads occurred.

---

## 1. Per-Provider Non-Secret Configuration Audit

| Provider | Expected Runtime Mechanism & Adapter | Expected Env / Vault Reference | Observed Host / Env State (Key-Name Only) | Non-Secret Structure Valid? | Blockers & Limitations |
| :--- | :--- | :--- | :--- | :---: | :--- |
| **OpenRouter** | `GuardedOpenRouterRuntime` + `GuardedOpenRouterAdapter` + `ModelManager.resolve_credential_with_mode` (`CENTRAL`, no `TENANT` fallback) | Central vault: `tenant_credentials(tenant_id='__nexus_central__', provider='openrouter')` OR `_central_openrouter_key_resolver`; Metadata tables: `control_agents` & `control_model_configs` (`model_id='openai/gpt-4o-mini'`, `credential_mode='CENTRAL'`, fallback disabled) | `NO_MATCHING_ENV_VARS_SET` (`OPENROUTER_API_KEY`, `NEXUS_SANDBOX_OPENROUTER_API_KEY`, `NEXUS_BOOTSTRAP_OPENROUTER_CENTRAL_API_KEY`, `NEXUS_DB_RUNTIME_URL`, `NEXUS_KMS_BACKEND` all unset on shell) | **Yes (Code/Schema)** | **`OF-2B-01`, `OF-2C-01`:** Live DB/KMS instance not attached/inspected in Step 2F (boundary preserves DB untouched); `OPENROUTER_API_KEY` alone does NOT satisfy runtime `ModelManager` resolution without `__nexus_central__` DB row or `central_openrouter_key_resolver`. |
| **Deepgram** | Phase 3C `DeepgramStreamingSTT` (`model="nova-3"`, `language="en-US"`, `sample_rate=16000`, PCM16) | Explicit `api_key_env="NEXUS_SANDBOX_DEEPGRAM_API_KEY"` passed to adapter constructor | `NEXUS_SANDBOX_DEEPGRAM_API_KEY`: **NOT SET** (`NO_MATCHING_ENV_VARS_SET`) | **Yes (Code)** | **`OF-2B-01`, `OF-2C-01`:** Sandbox env var unconfigured; harness must pass `api_key_env="NEXUS_SANDBOX_DEEPGRAM_API_KEY"` explicitly (adapter defaults to `DEEPGRAM_API_KEY`). |
| **Cartesia** | Phase 3C `CartesiaStreamingTTS` (`model_id="sonic-3"`, incremental WS) | Explicit `api_key_env="NEXUS_SANDBOX_CARTESIA_API_KEY"` passed to adapter constructor | `NEXUS_SANDBOX_CARTESIA_API_KEY`: **NOT SET** | **Conditional** | **`TTS_PROVIDER_DECISION=PENDING`**, `voice_id` & workspace tier rate **`PENDING`**, key **`NOT SET`**. |
| **ElevenLabs** | Phase 3C `ElevenLabsStreamingTTS` (`model_id="eleven_turbo_v2_5"`, incremental WS `output_format=pcm_<rate>`) | Explicit `api_key_env="NEXUS_SANDBOX_ELEVENLABS_API_KEY"` passed to adapter constructor | `NEXUS_SANDBOX_ELEVENLABS_API_KEY`: **NOT SET** | **Conditional** | **`TTS_PROVIDER_DECISION=PENDING`**, `voice_id` & workspace plan rate **`PENDING`**, key **`NOT SET`**. |

---

## 2. Explicit Scope Distinctions

- **Inspection Limitation (§2):** Because no sandbox database (`NEXUS_DB_RUNTIME_URL`) or KMS store is attached to this read-only local offline workspace, database row presence under `__nexus_central__` / `control_agents` / `control_model_configs` cannot be queried live and remains **unconfigured / unverified in this workspace** (`NO_MATCHING_ENV_VARS_SET`).
- **Legacy Adapters Excluded (`OF-2C-02`):** Protected Phase 3B `src/speech/deepgram_stt.py`, `cartesia_tts.py`, and `elevenlabs_tts.py` remain excluded; future Stage A/Step 3 must instantiate Phase 3C `src/voice_engine/*` adapters exclusively.
- **Safety Architecture (`OF-2B-04`):** Per-tenant DB vault isolation for STT/TTS `TENANT` BYOK remains a future multi-tenant blocker, not a blocker for single-tenant `CENTRAL` sandbox once credentials are supplied.

# Phase 3C.4B Step 2: Open Findings Register

**Date:** `2026-11-27`

---

## Blocking Findings Preventing Step 2 Live Execution

| ID | Severity | Area | Description & Resolution Required |
| :--- | :---: | :--- | :--- |
| `OF-3C4B-S2-01` | **Critical (Blocker)** | `CENTRAL` Sandbox Credentials | `DEEPGRAM_API_KEY`, `CARTESIA_API_KEY`, `ELEVENLABS_API_KEY`, and `OPENROUTER_API_KEY` (and `NEXUS_SANDBOX_*_API_KEY` / PostgreSQL `__nexus_central__` secret rows) are not provisioned in any approved local secret manager, `.env` file, Keychain item, or environment variable. Provision dedicated non-production CENTRAL credentials out-of-band before retrying Step 2. |
| `OF-3C4B-S2-02` | **High (Blocker)** | Provider Pricing & Request Ceiling Mapping | [pricing_catalogue.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/pricing_catalogue.py) lacks speech pricing records for `deepgram`, `cartesia`, and `elevenlabs`, and no `pricing_usd_per_request` schedule is configured for `SandboxGuardrailController`. All 4 providers fail closed with `UNKNOWN_PROVIDER_PRICE`. Define conservative worst-case per-request USD ceilings cleanly for Deepgram, Cartesia, ElevenLabs, and the selected OpenRouter model before dispatch. |
| `OF-3C4B-S2-03` | **Medium (Blocker)** | Sandbox Model Selection & Live Triple-Lock | `OPENROUTER_MODEL` / `OPENROUTER_DEFAULT_MODEL` env vars and PostgreSQL `control_model_configs` (`0` rows) leave the approved sandbox LLM model unspecified, and the environment flags `REAL_PROVIDER_BENCHMARKS_ENABLED` / `NEXUS_PHASE3C4B_LIVE_AUTHORIZED` remain unset (`LIVE_EXECUTION_DISABLED`). Set these explicitly for the isolated qualification window only after blockers `01` and `02` are resolved. |

## Non-Blocking Notes

- `57/57` local offline/SFU baseline tests pass unchanged, confirming Phase 3C.4A SFU transport and Phase 3C.4B Step 1 guardrails work properly and fail closed as designed.

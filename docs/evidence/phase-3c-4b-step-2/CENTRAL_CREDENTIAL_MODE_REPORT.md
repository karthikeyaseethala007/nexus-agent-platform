# Phase 3C.4B Step 2: CENTRAL Credential Mode Report

**Date:** `2026-11-27`  
**Requested Mode:** `CENTRAL` (explicit, non-fallback)  
**Secret Exposure Status:** Zero credential values read, logged, printed, or requested in chat

---

## 1. Approved Secret Sources Checked (Metadata & Presence Only)

| Source Inspected | Scope Checked | Result |
| :--- | :--- | :--- |
| Process environment (`os.environ`) | `DEEPGRAM_API_KEY`, `CARTESIA_API_KEY`, `ELEVENLABS_API_KEY`, `OPENROUTER_API_KEY`, `NEXUS_SANDBOX_*_API_KEY`, `NEXUS_MASTER_KEY`, `OPENROUTER_MODEL`, `OPENROUTER_DEFAULT_MODEL` | All `present=False` / `set=False` |
| Local `.env*` files | `.env`, `poc/voice-agent/.env`, `.env.sandbox`, `poc/voice-agent/.env.sandbox`, `.env.local` | All `exists=False` (only `.env.example` template exists) |
| macOS Keychain (`security find-generic-password -s <svc>`, without `-w`) | `nexus`, `nexus-sandbox`, `deepgram`, `cartesia`, `elevenlabs`, `openrouter`, and exact env key names | All `NOT_FOUND` |
| PostgreSQL (`nexus_telephony` @ `127.0.0.1:5433`) | `control_model_configs`, `model_tenant_credentials`, `telephony_tenant_credentials` (non-secret metadata only) | `control_model_configs`: `0` rows; `telephony_tenant_credentials`: `0` rows; `model_tenant_credentials`: `2` test rows (`tenant_alpha_corp`/`openai`, `tenant_beta_inc`/`openai`), **`0` `__nexus_central__` rows** |

---

## 2. Guardrail Behavior Verified

- Invoking `validate_credential_mode_preflight(credential_mode="CENTRAL", providers=(prov,))` in [qualification_guardrails.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/qualification_guardrails.py) failed closed for all 4 providers with `CREDENTIAL_SOURCE_UNCONFIGURED` (`Missing CENTRAL sandbox credential source for provider '<prov>' (no TENANT fallback allowed).`).
- Did **not** fall back to `TENANT` mode (`tenant_alpha_corp` / `tenant_beta_inc` ignored).
- Did **not** ask the user to paste secret values into the conversation (§3 compliance).

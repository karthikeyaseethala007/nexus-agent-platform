# Phase 3C.4D Step 2C: Secure Operator Credential Handoff Procedure

**Date:** `2026-11-28`  
**Status:** Design & Operational Handoff Only *(Zero credentials handled, created, read, or modified in Step 2C)*

---

## 1. Mandatory Hygiene Rules

1. **Dedicated Sandbox Scope Only:** Every credential supplied for Step 3 must belong to an isolated non-production sandbox account/key with hard provider-side spend limits. Production or personal developer keys are strictly prohibited.
2. **Zero Prompt / Repo / Git Exposure:** Never paste API keys into Antigravity chat prompts, markdown files, source code, test fixtures, environment dumps, Git commits, or issue trackers.
3. **Never Echo or Print Secrets:** Even during troubleshooting or Step 3 verification, operators and harnesses may record ONLY boolean presence, source label (`central_encrypted_vault:__nexus_central__` or `env:NEXUS_SANDBOX_DEEPGRAM_API_KEY`), or masked status — never key prefixes or raw tokens.
4. **Isolation Check:** Ensure `NEXUS_ENV` is set to an isolated non-strict sandbox identifier (e.g., `local` / `sandbox`, never `production` / `prod` / `staging` when running sandbox preflight) and confirm `_FORBIDDEN_SOURCE_MARKERS` (`prod`, `production`, `personal`, `developer_default`) are absent.

---

## 2. Two Distinct CENTRAL Configuration Paths

### A. OpenRouter (`CENTRAL` Encrypted Database Vault — `DEC-009`)
* **Mechanism:** KMS-encrypted PostgreSQL row stored under dedicated central tenant namespace `PLATFORM_CENTRAL_TENANT_ID = "__nexus_central__"` ([model_persistence.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_persistence.py#L2127-L2203)).
* **Out-of-Band Provisioning Path (Executed Later by Operator):**
  1. Supply the dedicated sandbox OpenRouter key in an ephemeral bootstrap shell using `NEXUS_BOOTSTRAP_OPENROUTER_CENTRAL_API_KEY` (against the sandbox PostgreSQL + KMS instance, never production DB/KMS), OR wire an isolated read-only memory/secret-manager resolver into `ModelManager(..., central_openrouter_key_resolver=...)`.
  2. Invoke `PostgresModelRepository.bootstrap_central_openrouter_credential_from_env()` out-of-band, verify audit log row written under `__nexus_central__`, and **immediately unset** `NEXUS_BOOTSTRAP_OPENROUTER_CENTRAL_API_KEY` from the shell.
  3. Ensure `control_model_configs` for the sandbox tenant (e.g. `sandbox-central-qual`) explicitly configures `openai/gpt-4o-mini` with `credential_mode="CENTRAL"` and `enabled=True`.

### B. Deepgram, Cartesia, & ElevenLabs (`CENTRAL` Env / Argument Config)
* **Current Mechanism:** Phase 3C speech adapters ([deepgram_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/deepgram_adapter.py#L62-L82), [cartesia_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/cartesia_adapter.py#L64-L77), [elevenlabs_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/elevenlabs_adapter.py#L64-L76)) resolve keys at runtime via `resolve_provider_api_key(explicit_key=..., env_var=..., provider_name=...)`.
* **Out-of-Band Provisioning Path (Executed Later by Operator):**
  1. Inject dedicated sandbox keys via secret-manager env injection in an isolated single-tenant sandbox shell/container using **`NEXUS_SANDBOX_DEEPGRAM_API_KEY`**, **`NEXUS_SANDBOX_CARTESIA_API_KEY`**, and **`NEXUS_SANDBOX_ELEVENLABS_API_KEY`** (or isolated `DEEPGRAM_API_KEY` / `CARTESIA_API_KEY` / `ELEVENLABS_API_KEY` when adapter defaults are used).
  2. Pass `api_key_env="NEXUS_SANDBOX_<PROVIDER>_API_KEY"` explicitly when instantiating the adapters for Step 3 so preflight and runtime inspect the exact same sandbox variable.
* **Carried Architectural Finding (`OF-2B-04`):** Unlike OpenRouter's PostgreSQL KMS vault separation (`__nexus_central__` vs tenant rows), **per-tenant encrypted database credential vault isolation for Deepgram, Cartesia, and ElevenLabs `TENANT` BYOK remains incomplete.** This does **not** block the isolated single-tenant `CENTRAL` sandbox test (provided single-tenant runtime env/argument isolation is maintained), **but remains a mandatory architectural prerequisite before multi-tenant SaaS BYOK `TENANT` STT/TTS isolation.**

---

## 3. Zero-Secret Verification Procedure

Operators verify presence **without printing secret values**:
1. Shell boolean check (example pattern — operator runs locally outside prompts): verify `[ -n "${NEXUS_SANDBOX_DEEPGRAM_API_KEY:-}" ] && echo "CONFIGURED"` (never `echo "$VAR"` or `env`).
2. Python zero-network preflight check: execute `validate_credential_mode_preflight(credential_mode="CENTRAL", providers=("openrouter", "deepgram", "cartesia", "elevenlabs"), central_vault_presence={"openrouter": <bool>})` and inspect `CredentialPreflightResult` (`passed`, `verified_providers`, `provider_sources`, `network_calls_attempted == 0`), which guarantees zero secrets appear in return values or exceptions.

---

## 4. Credential Rotation & Revocation

1. **Pre-Step 3 Hygiene:** Tag sandbox provider keys with descriptive labels (e.g., `nexus-sandbox-3c4d-step3`) and provider dashboard spend caps.
2. **Immediate Post-Step 3 Teardown:** Immediately after Step 3 completion (or upon any suspected leak/abort), revoke/rotate the sandbox keys in each provider dashboard, delete/purge the temporary sandbox env bindings, and rotate/delete the `__nexus_central__` sandbox row if temporary.
3. **Incident Protocol:** Any accidental emission of bearer headers or key prefixes into test logs triggers immediate key revocation and incident logging (`OPEN_FINDINGS`).

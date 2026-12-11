# Phase 3C.4B Step 2A: CENTRAL Credential Readiness Report

**Date:** `2026-11-28`  
**Selected Mode:** `CENTRAL` (zero fallback to `TENANT` allowed)

---

## 1. Current Presence Status (Metadata Only — Zero Secret Values Read or Exposed)

| Provider | Expected Approved Secret Sources | Presence Status | Classification |
| :--- | :--- | :---: | :--- |
| **Deepgram STT** | `NEXUS_SANDBOX_DEEPGRAM_API_KEY` / non-prod `DEEPGRAM_API_KEY` | **MISSING** (`CREDENTIAL_SOURCE_UNCONFIGURED`) | Missing or blocked |
| **Cartesia TTS** | `NEXUS_SANDBOX_CARTESIA_API_KEY` / non-prod `CARTESIA_API_KEY` | **MISSING** (`CREDENTIAL_SOURCE_UNCONFIGURED`) | Missing or blocked |
| **ElevenLabs TTS** | `NEXUS_SANDBOX_ELEVENLABS_API_KEY` / non-prod `ELEVENLABS_API_KEY` | **MISSING** (`CREDENTIAL_SOURCE_UNCONFIGURED`) | Missing or blocked |
| **OpenRouter LLM** | `NEXUS_SANDBOX_OPENROUTER_API_KEY` / non-prod `OPENROUTER_API_KEY` / PostgreSQL `__nexus_central__` (`0` rows) | **MISSING** (`CREDENTIAL_SOURCE_UNCONFIGURED`) | Missing or blocked |

---

## 2. Isolation Verification Against Synthetic Tenant Test Data

- PostgreSQL table `model_tenant_credentials` contains two synthetic test rows (`tenant_alpha_corp`/`openai`, `tenant_beta_inc`/`openai`) and **zero** rows for `PLATFORM_CENTRAL_TENANT_ID = "__nexus_central__"`.
- Verified in `test_step2a_tenant_credentials_and_postgres_synthetic_rows_cannot_satisfy_central` ([test_phase3c4b_step2a_readiness.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c4b_step2a_readiness.py)) that neither synthetic DB tenant rows nor `tenant_sources` can satisfy `CENTRAL` mode.
- Also confirmed `NEXUS_ENV`/`ENVIRONMENT` values matching `production`, `prod`, or `staging`, and key markers containing `prod`, `production`, `personal`, or `developer_default` are rejected (`FORBIDDEN_CREDENTIAL_SOURCE`).

---

## 3. Manual Provisioning Checklist (For Operator Outside Conversation)

Do **not** paste secrets into chat or commit `.env` files to Git. Provision dedicated non-production sandbox keys out-of-band before requesting Step 2B:

1. **Deepgram STT:** Issue a dedicated non-production sandbox key with Pay-As-You-Go billing on Nova-3 EN streaming; store out-of-band in `NEXUS_SANDBOX_DEEPGRAM_API_KEY` (or local non-prod `DEEPGRAM_API_KEY` env / local `.env` ignored by Git).
2. **Cartesia TTS:** Issue a dedicated non-production key and note exact workspace subscription tier + overage configuration; store out-of-band in `NEXUS_SANDBOX_CARTESIA_API_KEY` (or non-prod `CARTESIA_API_KEY`).
3. **ElevenLabs TTS:** Issue a dedicated non-production key and note exact API plan tier + credit conversion / overage configuration; store out-of-band in `NEXUS_SANDBOX_ELEVENLABS_API_KEY` (or non-prod `ELEVENLABS_API_KEY`).
4. **OpenRouter LLM:** Issue a dedicated non-production key with sandbox credit cap <= USD 50 and provision via `NEXUS_SANDBOX_OPENROUTER_API_KEY` / non-prod `OPENROUTER_API_KEY` or `PostgresModelRepository.store_central_openrouter_credential(...)` under `__nexus_central__` (encrypted with `NEXUS_MASTER_KEY`).

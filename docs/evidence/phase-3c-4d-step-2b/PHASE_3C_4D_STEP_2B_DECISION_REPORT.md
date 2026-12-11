# Phase 3C.4D Step 2B Decision Report: Pre-Live Candidate Pricing & CENTRAL Readiness

**Project:** Nexus Agent Platform  
**Phase:** `3C.4D Step 2B` — Pre-Live OpenRouter Candidate Pricing Verification & CENTRAL Sandbox Readiness  
**Date:** `2026-11-28`

---

## 1. Overall Decision

**Overall Decision: `PASS`** *(Step 2B Pre-Live Assessment & Safety Verification Complete; Downstream Live Sandbox Execution Remains `BLOCKED` Pending Credentials & Explicit Step 3 Authorization)*

---

## 2. Explicit Epistemic Separation Matrix (§8)

| Category | Exact Verified Scope |
| :--- | :--- |
| **Directly Inspected in Repo** | `PricingCatalogue` (`pricing_catalogue.py:343-366`), `openrouter_accounting.py`, `provider_adapters.py`, `qualification_guardrails.py`, `model_persistence.py` (`__nexus_central__`), `livekit_worker.py`, `config_schema.py`, all Phase 3B & frozen 3C hashes, plus `NO_PROVIDER_ENV_VARS_SET` env key audit (zero secret values accessed). |
| **Verified Against Public Docs (`2026-11-28`)** | `openai/gpt-4o-mini` (`$0.15/$0.60/$0.075`) & `openai/gpt-4o` (`$2.50/$10.00/$1.25`) confirmed matching OpenRouter docs with zero separate cache-write fee for pre-GPT-5.6 OpenAI models (`https://openrouter.ai/docs/features/prompt-caching`). `qwen/qwen3-235b-a22b` confirmed `AMBIGUOUS` across OpenRouter multi-provider routes and `NOT_PUBLISHED` cache-write rate. |
| **Passed Offline Tests** | `73 / 73` offline tests passed (`tests/test_phase3c4d_step2b_readiness.py` `5/5` + Steps 2A/1/3C.4C/3C.4B `68/68`), zero external calls, `$0.00` spend. |
| **Remains Unverified** | Live OpenRouter/Deepgram/Cartesia/ElevenLabs API latency, real TTS multi-clause cloud streaming (`CartesiaIncrementalTTSSession` / `ElevenLabsIncrementalTTSSession`), runtime per-route pricing for `qwen/qwen3-235b-a22b`, and Cartesia/ElevenLabs per-request tier USD costs. |
| **Requires Explicit Approval Before Proceeding** | Provisioning dedicated non-production `CENTRAL` sandbox keys (`OPENROUTER`, `DEEPGRAM`, `CARTESIA`, `ELEVENLABS`), explicit per-request `max_request_cost_usd` configuration, route pinning if `qwen/qwen3-235b-a22b` is tested live, and operator sign-off to enable live sandbox locks for Step 3. |

---

## 3. Recommended Next Phase & Stop Notice

- **Recommended Next Phase:** **Operator Provisioning Review -> Gated Phase 3C.4D Step 3 (Isolated Sandbox `CENTRAL` Live Voice Candidate & Single-Session TTS Qualification)** starting strictly with verified-price `openai/gpt-4o-mini` / `openai/gpt-4o` under USD 50 sandbox caps once non-production `CENTRAL` keys and live approval are granted.
- **Stop Notice:** Execution stopped cleanly after Step 2B readiness assessment and evidence generation. Zero provider calls or credential changes occurred.

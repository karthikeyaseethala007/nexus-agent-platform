# Phase 3C.4D Step 2C Decision Report: Operator Provisioning & Step 3 Readiness

**Project:** Nexus Agent Platform  
**Phase:** `3C.4D Step 2C` — Operator Provisioning Review & Step 3 Authorization Readiness  
**Date:** `2026-11-28`

---

## 1. Overall Decisions

1. **Step 2C Review Deliverable Verdict:** **`PASS`** *(all 4 `CENTRAL` provider paths, secure credential handoff, Step 3 model/route scope, fail-closed USD worksheet, Stage A/B/C single-session plan, authorization criteria, findings, protected hashes, and 79/79 offline tests audited completely without touching credentials, source code, live locks, or external APIs)*.
2. **Project Readiness for Immediate Live Step 3 Dispatch:** **NOT READY UNTIL OPERATOR PROVISIONS PREREQUISITES** -> **Ready for Operator Provisioning & Separate Step 3 Stage B Authorization Decision** once outstanding operator items below are completed.

---

## 2. Outstanding Operator Decisions Required Before Step 3

| # | Decision / Prerequisite | Current State | Blocking Reference |
| :---: | :--- | :--- | :--- |
| 1 | Provision isolated non-production `CENTRAL` sandbox credentials (`openrouter`, `deepgram`, plus selected TTS `cartesia` / `elevenlabs`) out-of-band | Unconfigured (`NO_MATCHING_ENV_VARS_SET`) | `OF-2B-01`, `OF-2C-01` |
| 2 | Confirm workspace-tier USD pricing rate for selected TTS engine (`cartesia` `sonic-3` or `elevenlabs` `eleven_turbo_v2_5`) | Blocked (`UNKNOWN_PROVIDER_PRICE`) | `OF-2C-03` |
| 3 | Choose explicit numeric per-request ceiling (`max_request_cost_usd`) and confirm single-session caps (`max_sessions=1`, `max_concurrent_sessions=1`, `max_spend_usd <= 50.00`, `max_duration_sec <= 300.0`) | `max_request_cost_usd=None` (fails closed) | `OF-2C-03` |
| 4 | Confirm initial live candidate **`openai/gpt-4o-mini`** (and keep `openai/gpt-4o` withheld unless separately approved; keep `qwen/qwen3-235b-a22b` & `openai/gpt-6.2-astra-pro` excluded) | Approved in Step 2C proposal only | `OF-2B-02`, `OF-3C4B-02` |
| 5 | Grant formal Stage B written authorization (env, providers, model, session=1, spend caps, duration, purpose, operator identity, timestamp) to temporarily enable the 3 live-execution locks | All 3 live locks disabled | Stage B Gate |

---

## 3. Epistemic Boundaries

- **Observed Directly in Repo / Env Check:** All configuration schemas, KMS vault & env credential paths, guardrail reservations, error scrubbers, SHA-256 hashes, zero env provider keys (`NO_MATCHING_ENV_VARS_SET`), and live locks (`False`/unset).
- **Carried from Step 2B:** OpenRouter public pricing checks (`openai/gpt-4o-mini` `$0.15/$0.60/$0.075`, `openai/gpt-4o` `$2.50/$10.00/$1.25`, Qwen `AMBIGUOUS`).
- **Verified Offline:** `79 / 79` offline tests passed (`USD 0.00` spend, `0` external calls).
- **Untested Live:** Real provider connectivity, latency percentiles (`TTFT`/`ITL`/`EOU`), streaming TTS behavior, and live billing settlement remain untested.

---

## 4. Clean Stop Statement

Step 2C stopped after generating the complete 11-document evidence package under `docs/evidence/phase-3c-4d-step-2c/`. No credentials were accessed, printed, or provisioned; no code or protected files were modified; no cost configuration changed; all live locks remain disabled; and Step 3 has **not** begun.

# Phase 3C.4D Step 2H: Remaining OpenRouter, Deepgram & Cartesia Operator Inputs

**Date:** `2026-11-28`

---

## 1. OpenRouter (`openai/gpt-4o-mini`) & Deepgram Verification Status (§6)

| Item | Directly Inspected State | Operator / Pre-Stage-A Action Needed |
| :--- | :--- | :--- |
| **OpenRouter `<= 128,000` Context Constraint** | `ModelManager.catalog["openai/gpt-4o-mini"].context_window = 128,000`; however `OpenRouterBudgetPolicy.standard_input_token_limit` defaults to `272,000` unless explicitly set lower. | Explicitly instantiate `OpenRouterBudgetPolicy(standard_input_token_limit=4000, max_request_cost_usd=0.21)` for the Step 3 sandbox. |
| **Proposed `4,000` Input / `1,024` Output Limit Enforcement** | `OpenRouterBudgetPolicy.standard_input_token_limit=4000` enforces `est_prompt <= 4000` pre-dispatch (`UNKNOWN_PROVIDER_PRICE` above limit); `WorkerSessionSpec.llm_max_tokens=1024` + `require_explicit_output_cap=True` enforces `max_tokens <= 1024`. | Confirm operator selection of `(4000, 1024)` in sandbox runtime config; do not change code defaults in Step 2H. |
| **Cache-Write Fail-Closed** | `reconcile_openrouter_cost` raises `UNKNOWN_PROVIDER_PRICE` -> `SettlementStatus.UNKNOWN` retaining reservation whenever `cache_write_tokens > 0` (`cache_write_usd_per_m=None`). | Verified & active. |
| **`CENTRAL` Credential Metadata** | Unconfigured (`NO_MATCHING_ENV_KEYS`, local DB/KMS not attached, zero secrets accessed). | Seed non-prod sandbox key in PostgreSQL `__nexus_central__` + bind `openai/gpt-4o-mini` in `control_agents` & `control_model_configs` (`credential_mode='CENTRAL'`). |
| **Deepgram Account Rate & Add-Ons** | Hardcoded PAYG rate `$0.0077/min`, `addons_enabled=False`, `max_stream_duration_sec=300.0s` (`$0.038501`). | Operator must confirm sandbox account bills at `$0.0077/min` PAYG EN without paid add-ons enabled at project level. |
| **Deepgram Language Configuration Difference** | Legacy `src/speech/deepgram_stt.py:35` & `src/config.py:28` default `language="en"`; Phase 3C `DeepgramStreamingSTT` (`deepgram_adapter.py:57`) defaults `language="en-US"`. Both are monolingual English (`en*`). | Confirm `language="en-US"` on Phase 3C `DeepgramStreamingSTT` matches desired transcription target and PAYG monolingual EN billing. |

## 2. Cartesia Inputs Still Pending Operator Verification
1. Verify **`>= 81,920` included monthly credits** remain unused in the Startup Cartesia workspace and confirm Startup overage-disabled stop behavior.
2. Select one non-cloned stock **`voice_id`** (`VOICE_SELECTION_PENDING`) and verify `"sonic-3"` / `api_version="2024-06-10"` acceptance in the Startup workspace.
3. Supply `NEXUS_SANDBOX_DEEPGRAM_API_KEY`, `NEXUS_SANDBOX_CARTESIA_API_KEY`, and OpenRouter `__nexus_central__` secret out-of-band during provisioning (never into prompts).
4. Authorize future remediation phase to add cumulative `4,096`/turn and `81,920`/session TTS char enforcement and tighten `OpenRouterBudgetPolicy` / `SandboxGuardrailConfig` sandbox presets.

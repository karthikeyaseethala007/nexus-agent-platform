# Open Findings Register: Phase 3C.4B Step 2A OpenRouter Remediation

**Date:** `2026-11-28`

---

| ID | Severity | Area | Status | Description & Resolution Prerequisite |
| :--- | :---: | :--- | :--- | :--- |
| `OF-OR-01` | **High (Blocker)** | Protected Phase 3B Reasoning Cost Contract | Blocked (`UNBOUNDED_REASONING_COST`) | Unmodified [model_adapters.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_adapters.py) & [model_manager.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_manager.py) drop `usage.completion_tokens_details.reasoning_tokens`, omit `cache_write_tokens` (`$10/1M`), and lack both `prompt_tokens <= 272_000` clamping and a `reasoning.max_tokens` cap. Requires an authorized wrapper or Phase 3B amendment before live Pro-reasoning settlement. |
| `OF-OR-02` | **High (Blocker)** | Voice Pipeline Certification | Blocked (`is_voice_certified=False`) | `openai/gpt-6.2-astra-pro` is NOT certified for real-time voice pipelines (`INVALID_MODEL_CONFIG` when `require_voice_certified=True`; requires dedicated empirical latency qualification or a fast-tier voice model). |
| `OF-OR-03` | **Critical (Blocker)** | `CENTRAL` Credentials | Missing (`CREDENTIAL_SOURCE_UNCONFIGURED`) | `OPENROUTER_API_KEY` / `NEXUS_SANDBOX_OPENROUTER_API_KEY` and `__nexus_central__` remain unprovisioned. |
| `OF-OR-04` | **Medium** | SFU Barge-In Overlap Timing Race | Observed in Standalone Run | `test_3c4a_scenario_c_client_observed_barge_in` failed `1` of `5` in `test_phase3c4a_local_sfu_qualification.py` due to 2 lingering 450Hz frames during WebRTC teardown (`old_after_new != []`). Separate pre-existing 3C.4A SFU timing issue. |
| `OF-OR-05` | **Gate** | Live Execution Triple Lock | Disabled | All 3 live execution controls remain disabled pending separate Step 2B authorization. |

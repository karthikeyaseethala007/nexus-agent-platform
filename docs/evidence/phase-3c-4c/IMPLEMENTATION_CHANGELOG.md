# Phase 3C.4C: Implementation Changelog

**Date:** `2026-11-28`

---

## Files Added / Modified

| File | Change Type | Summary |
| :--- | :--- | :--- |
| [openrouter_accounting.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/openrouter_accounting.py) | **Created** | Additive Phase 3C.4C module implementing `OpenRouterBudgetPolicy`, `OpenRouterRawUsage`, `extract_openrouter_raw_usage`, `reconcile_openrouter_cost`, `OpenRouterSSEUsageAccumulator`, `OpenRouterSettlementLedger`, `OpenRouterSettlementRecord`, `SettlementStatus`, `GuardedOpenRouterAdapter`, `validate_and_estimate_openrouter_request`, and `GuardedOpenRouterRuntime`. |
| [qualification_guardrails.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/qualification_guardrails.py) | **Modified** | Added optional explicit `SandboxGuardrailConfig.max_request_cost_usd: Optional[float] = None` (no invented default ceiling; validated `> 0`, finite, `<= max_spend_usd` when set), `allow_bounded_pro_reasoning: bool = False` on `build_verified_sandbox_pricing`, and `guarded_openrouter_accounting: bool = False` awareness on `evaluate_sandbox_readiness` while preserving default fail-closed behavior for unmodified adapters. |
| [\_\_init\_\_.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/__init__.py) | **Modified** | Exported the public Phase 3C.4C guarded accounting types and functions in `src.voice_engine.__all__`. |
| [test_phase3c4c_openrouter_reasoning_accounting.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c4c_openrouter_reasoning_accounting.py) | **Created** | Added 20 offline tests verifying all Phase 3C.4C §5 accounting, ceiling, SSE streaming, idempotency, security, non-substitution, and non-voice isolation requirements under an `autouse` external network blocker. |

## Protected Files Changed

**None.** Zero protected Phase 3B files under `poc/voice-agent/src/core/`, `src/speech/`, `src/telephony/`, or `src/web/` were modified.

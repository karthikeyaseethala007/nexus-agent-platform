# Phase 3C.4D Step 2B: Model Shortlist Readiness Matrix

**Date:** `2026-11-28`  
**Policy Rule (§5):** Catalog metadata, pricing checks, or synthetic offline harness runs NEVER certify a model for live voice routing. Every model below has **zero empirical live measurements** and remains **NOT VOICE-QUALIFIED**.

---

## 1. Shortlist Separation Matrix

| Exact Model ID | Catalogued | Repo + Docs Pricing Status | Configuration Ready | Offline Harness Passed | Live Benchmark Passed | Voice Certified | Notes |
| :--- | :---: | :--- | :---: | :---: | :---: | :---: | :--- |
| `openai/gpt-4o-mini` | `Yes` | `VERIFIED` (In/Out/CacheRead); `NOT_PUBLISHED` separate CacheWrite (`None`) | **Blocked** (`CENTRAL` OpenRouter key missing) | `Yes` *(synthetic SSE/SFU only)* | **`No`** *(0 live calls)* | **`No` *(static flag only; NOT live-certified)*** | Strongest low-cost OpenRouter voice candidate once `CENTRAL` key + live TTFT/ITL pass. |
| `openai/gpt-4o` | `Yes` | `VERIFIED` (In/Out/CacheRead); `NOT_PUBLISHED` separate CacheWrite (`None`) | **Blocked** (`CENTRAL` OpenRouter key missing) | Compat verified offline | **`No`** *(0 live calls)* | **`No` *(static flag only; NOT live-certified)*** | Higher-cost fallback candidate (`$2.50/$10.00`); no live measurements yet. |
| `qwen/qwen3-235b-a22b` | `Yes` | **`AMBIGUOUS`** (In/Out/CacheRead multi-provider range); **`NOT_PUBLISHED`** CacheWrite | **Blocked** (Key missing + route pricing ambiguous) | Compat verified offline | **`No`** *(0 live calls)* | **`No` *(static flag only; NOT live-certified)*** | Blocked from unpinned live routing until OpenRouter provider route/cost is verified. |
| `openai/gpt-6.2-astra-pro` | `Yes` | `VERIFIED` `<=272k` (`$8/$40/$0.40/$10`); `>272k` blocked | **Blocked** (`CENTRAL` OpenRouter key missing + `is_voice_certified=False`) | `Yes` *(reasoning/accounting)* | **`No`** *(0 live calls)* | **`False`** (`BLOCKED_NON_VOICE_CERTIFIED`) | Preserved general-purpose Pro reasoning model; excluded from voice routing. |

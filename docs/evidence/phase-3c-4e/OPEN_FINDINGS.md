# Phase 3C.4E: Open Findings Register

**Date:** `2026-11-28`

---

## Remaining Scope Boundaries & Non-3C.4E Open Items

| ID | Severity | Description | Status |
| :--- | :---: | :--- | :--- |
| `OF-3C4E-01` | Info | Client-side WebRTC jitter/Opus receive buffer packets transmitted across RTP prior to `audio_source.clear_queue()` cannot be retroactively retracted after leaving the worker publisher. | Documented physical WebRTC boundary in `LOCAL_SFU_CUTOVER_REPORT.md`. |
| `OF-3C4B-*` | Deferred (Separate Phase) | Unmodified `OpenRouterAdapter` `reasoning_tokens` / `>272k` bounding (`UNBOUNDED_REASONING_COST`), `openai/gpt-6.2-astra-pro` non-voice certification (`is_voice_certified=False`), and missing `CENTRAL` credentials remain outside Phase 3C.4E scope. | Preserved untouched; awaiting separate authorization. |

Zero unresolved worker-side or SFU Scenario C barge-in defects remain open in Phase 3C.4E.

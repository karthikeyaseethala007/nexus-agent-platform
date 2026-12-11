# Phase 3C.4B Step 1: Open Findings Register

**Date:** `2026-11-27`

---

## Open Items for Future Separately Authorized Phases (Steps 2–4)

| ID | Severity | Description | Status / Blocking Posture |
| :--- | :--- | :--- | :--- |
| `OF-3C4B-01` | Info / Gate | Real cloud provider qualification (Deepgram STT, Cartesia TTS, ElevenLabs TTS, OpenRouter) has NOT run; Step 1 is zero-network by authorization design. | Expected; blocked until Step 2+ authorization & non-production credentials provisioned. |
| `OF-3C4B-02` | Info | Confirmed real provider spend reconciliation (`confirmed_provider_spend_usd`) uses exact settled cost when provided or conservative estimate fallback when billing header/usage is unavailable; live OpenRouter/STT/TTS billing hooks will require empirical calibration during Step 2. | Documented in `benchmark_runner.py` and `qualification_guardrails.py`. |
| `OF-3C4B-03` | Low | `ruff` and `mypy` static linters are absent from `poc/voice-agent/.venv`; only `py_compile` + full pytest runs were available in this local offline environment. | Does not block Step 1 logic; schedule CI lint/typecheck if image includes `ruff`/`mypy`. |
| `OF-3C4B-04` | Info | Step 1 test runner (`benchmark_runner.py`) exercises TTS qualification sweeps; end-to-end STT + LLM + TTS multi-session live qualification harness orchestration will require extension once Step 2–4 live runs are authorized. | Out of Step 1 scope; runtime & worker already carry full `TransportMode` attribution. |

No critical or high security/correctness defects remain open within Step 1 scope.

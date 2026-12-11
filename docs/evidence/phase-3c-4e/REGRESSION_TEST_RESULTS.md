# Phase 3C.4E: Regression & Unit Test Results

**Date:** `2026-11-28`  
**Runtime:** `/Users/karthikeya.s/Documents/agent/poc/voice-agent/.venv/bin/python` (`Python 3.14.6`, `pytest 9.2.0`)

---

## 1. Phase 3C.4E Barge-In Race & Cutover Suite (`tests/test_phase3c4e_barge_in_race.py`)

Command: `poc/voice-agent/.venv/bin/pytest tests/test_phase3c4e_barge_in_race.py -s -v --tb=short`

- **Result:** **`6 passed in 1.42s`** (`0` failed, `0` skipped)

| Test | Type | Outcome | Verification Summary |
| :--- | :---: | :---: | :--- |
| `test_01_in_flight_publication_race_fences_paused_old_frame` | Mocked/Unit | PASSED | Paused old-gen frame at `MediaEgressGate._dispatch_lock` returned `rejected_before_dispatch=True, reason='STALE_UTTERANCE_EPOCH'`; zero old audio captured after barge-in + new turn start. |
| `test_02_queue_cleanup_ordering_drains_old_flight_before_final_clear` | Mocked/Unit | PASSED | Verified `clear_queue` ran strictly after unblocked in-flight capture finished; captured buffer left empty. |
| `test_03_new_generation_audio_preserved_against_old_cleanup` | Mocked/Unit | PASSED | New utterance (`utt-2`, 3 frames) preserved intact even when stale `utt-1` publication attempted after cutover. |
| `test_04_repeated_and_concurrent_barge_in_requests_safe` | Mocked/Unit | PASSED | 3 simultaneous `trigger_barge_in` calls serialized without deadlock; Turn 2 completed cleanly (`2` frames). |
| `test_05_hung_publication_bounded_teardown_and_no_deadlock` | Mocked/Unit | PASSED | Hung 30s `capture_frame` completed `trigger_barge_in` and `shutdown` cleanly in `< 0.75s`. |
| `test_06_client_observed_sfu_cutover_regression_repeated` | Real Local SFU | PASSED | 3/3 WebRTC loopback trials clean (`old_after_new == []`). |

---

## 2. Phase 3C.1–3C.4B Regression Suites (Mocked / DB / Zero-Network Guardrails)

Command:
```bash
poc/voice-agent/.venv/bin/pytest \
  tests/test_phase3c1_voice_engine.py tests/test_phase3c2_voice_engine_adapters.py \
  tests/test_phase3c2_postgres_persistence.py tests/test_phase3c3_livekit_worker_e2e.py \
  tests/test_phase3c4b_step1_guardrails.py tests/test_phase3c4b_step2a_readiness.py \
  tests/test_phase3c4b_step2a_openrouter_astra_pro.py -v --tb=short
```
- **Result:** **`59 passed in 1.44s`** (`0` failed, `0` skipped).

---

## 3. Phase 3C.4A Real Local SFU Suite (8 Consecutive Runs)

- Executed `tests/test_phase3c4a_local_sfu_qualification.py` **8 consecutive times** (`8 x 5 = 40 test executions`):
  - **Result:** **`40 / 40 PASSED` (`5/5` on every repeat `1..8`, ~`2.4s` per run, `0` failures).**

---

## 4. Bytecode Compilation Verification

- `poc/voice-agent/.venv/bin/python -m py_compile poc/voice-agent/src/voice_engine/*.py tests/test_phase3c4e_barge_in_race.py tests/test_phase3c4a_local_sfu_qualification.py` — **Exit Code `0`**.

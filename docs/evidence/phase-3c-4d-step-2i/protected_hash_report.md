# Protected File Hash Report
## Phase 3C.4D Step 2I – Budget Enforcement Remediation

**Generated:** 2026-11-28  
**Method:** `shasum -a 256` on each file from repository root  
**Purpose:** Confirm that all Phase 3B and frozen Phase 3C protected files are unmodified by Phase 3C.4D Step 2I changes.

---

## Results

| File | Expected SHA-256 | Actual SHA-256 | Status |
|------|-----------------|----------------|--------|
| `poc/voice-agent/src/core/model_adapters.py` | `5c1357f515c9e7f117d3e33ea20401eb71606bfe9cc0897a528df6c1767bc891` | `5c1357f515c9e7f117d3e33ea20401eb71606bfe9cc0897a528df6c1767bc891` | ✅ MATCH |
| `poc/voice-agent/src/core/model_manager.py` | `63ea1fbf47d22252438f8409e04148fdb35801736abe8e3da3110e231e80e439` | `63ea1fbf47d22252438f8409e04148fdb35801736abe8e3da3110e231e80e439` | ✅ MATCH |
| `poc/voice-agent/src/core/pricing_catalogue.py` | `7a2cc3e2b95067bb0ed14e162423a66d34ad970441ebf879f77e0c6f3c028540` | `7a2cc3e2b95067bb0ed14e162423a66d34ad970441ebf879f77e0c6f3c028540` | ✅ MATCH |
| `poc/voice-agent/src/core/model_persistence.py` | `50ff255e892f221a223535fa47bf98ce3dc26851d01885b4a0bc386af057af07` | `50ff255e892f221a223535fa47bf98ce3dc26851d01885b4a0bc386af057af07` | ✅ MATCH |
| `poc/voice-agent/src/core/livekit_worker.py` | `607e80d6bafd411bfb3dcbf501c943ec463c3437493f9841e7c3294e257218a5` | `607e80d6bafd411bfb3dcbf501c943ec463c3437493f9841e7c3294e257218a5` | ✅ MATCH |
| `poc/voice-agent/src/core/livekit_agent.py` | `5a49380ec9bebac305cdc1a2d12af7ffe65ca532a894dace9ae50a2a770cde82` | `5a49380ec9bebac305cdc1a2d12af7ffe65ca532a894dace9ae50a2a770cde82` | ✅ MATCH |
| `poc/voice-agent/src/core/egress_gate.py` | `67a0acf46a45f6f458e21e3e2f34cfeb49dbaca67c45c9d6c41f7a58010d9f56` | `67a0acf46a45f6f458e21e3e2f34cfeb49dbaca67c45c9d6c41f7a58010d9f56` | ✅ MATCH |
| `poc/voice-agent/src/core/session.py` | `989b5c93f2971f9e47d1f524cac9030d601f7a650b2362a959f75815ce7289f7` | `989b5c93f2971f9e47d1f524cac9030d601f7a650b2362a959f75815ce7289f7` | ✅ MATCH |
| `poc/voice-agent/src/speech/deepgram_stt.py` | `9e3a4bdc16628a8756759d940de458ae7cfe70a1a82d76e6a6901d2af1d230e8` | `9e3a4bdc16628a8756759d940de458ae7cfe70a1a82d76e6a6901d2af1d230e8` | ✅ MATCH |
| `poc/voice-agent/src/speech/cartesia_tts.py` | `6bab1e61544d6ee886cd120829844df85493d55f61c616ebe0b0d4da320e55f5` | `6bab1e61544d6ee886cd120829844df85493d55f61c616ebe0b0d4da320e55f5` | ✅ MATCH |
| `poc/voice-agent/src/speech/elevenlabs_tts.py` | `e225f44a1517642c4480fbd8ad14abad714e3fac82a5d220696d7c94cd9a0584` | `e225f44a1517642c4480fbd8ad14abad714e3fac82a5d220696d7c94cd9a0584` | ✅ MATCH |
| `poc/voice-agent/src/voice_engine/livekit_bridge.py` | `9efea583754a2a0275d606fc280105bf7f9842cdb1e092ec7534ed3424fb1fd2` | `9efea583754a2a0275d606fc280105bf7f9842cdb1e092ec7534ed3424fb1fd2` | ✅ MATCH |
| `tests/test_phase3c4a_local_sfu_qualification.py` | `3b666101e02b58a704e70c5d0c19604f90dbc200fbe1a806d2a7521dfc3686c4` | `3b666101e02b58a704e70c5d0c19604f90dbc200fbe1a806d2a7521dfc3686c4` | ✅ MATCH |
| `tests/test_phase3c4e_barge_in_race.py` | `9af0df5de4c44cbd3c8df4fc88e5d41639be2e8581101c335e28411457188af6` | `9af0df5de4c44cbd3c8df4fc88e5d41639be2e8581101c335e28411457188af6` | ✅ MATCH |

---

## Summary

**Total files checked:** 14  
**Matches:** 14  
**Mismatches:** 0  
**Missing files:** 0

**Hash verification: PASS ✅**

All Phase 3B protected files (`src/core/*`, `src/speech/*`) and frozen Phase 3C.4E files (`livekit_bridge.py`, `test_phase3c4a_*.py`, `test_phase3c4e_*.py`) are intact. No protected file was modified by Phase 3C.4D Step 2I changes.

This result is additionally confirmed by `test_30_protected_file_hashes_unchanged` which passed in the automated test suite (see `test_and_safety_report.md`).

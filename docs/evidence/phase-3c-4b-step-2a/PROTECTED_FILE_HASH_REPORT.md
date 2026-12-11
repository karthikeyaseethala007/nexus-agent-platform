# Phase 3C.4B Step 2A: Protected File Hash Verification Report

**Date:** `2026-11-28`  
**Baseline Reference:** [INITIAL_STATE_AND_PROTECTED_HASHES.md](file:///Users/karthikeya.s/Documents/agent/docs/evidence/phase-3c-4b-step-1/INITIAL_STATE_AND_PROTECTED_HASHES.md)

---

## 1. Protected SHA-256 Digest Comparison (`shasum -a 256`)

All 30 protected Phase 3B / Phase 3C.4A files verified unchanged:

| Protected File | Current SHA-256 Matches Baseline? |
| :--- | :---: |
| `poc/voice-agent/src/core/livekit_worker.py` (`607e80d6bafd411bfb3dcbf501c943ec463c3437493f9841e7c3294e257218a5`) | **MATCH** |
| `poc/voice-agent/src/core/livekit_agent.py` (`5a49380ec9bebac305cdc1a2d12af7ffe65ca532a894dace9ae50a2a770cde82`) | **MATCH** |
| `poc/voice-agent/src/core/egress_gate.py` (`67a0acf46a45f6f458e21e3e2f34cfeb49dbaca67c45c9d6c41f7a58010d9f56`) | **MATCH** |
| `poc/voice-agent/src/speech/__init__.py` .. `mock_speech.py` (`8` files) | **ALL 8 MATCH** |
| `poc/voice-agent/src/telephony/__init__.py` .. `twilio_validator.py` (`15` files) | **ALL 15 MATCH** |
| `poc/voice-agent/src/web/__init__.py` .. `server.py` (`3` files) | **ALL 3 MATCH** |
| `tests/test_phase3c4a_local_sfu_qualification.py` (`6d081796c05089bcb212f7fdaea9fb66b301b19c4547a25c722be11096f3d5f6`) | **MATCH** |

Additional `poc/voice-agent/src/core/*.py` files (`model_adapters.py`, `model_manager.py`, `pricing_catalogue.py`, etc.) also remained untouched (`0` edits outside `src/voice_engine/` and `tests/test_phase3c4b_step2a_readiness.py`).

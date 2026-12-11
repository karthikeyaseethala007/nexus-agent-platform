# Phase 3C.4D Step 1: Protected File Hash Verification Report

**Date:** `2026-11-28`

---

## 1. Protected Phase 3B & Frozen Phase 3C Files (`shasum -a 256`)

All protected Phase 3B files plus the Phase 3C.4A SFU test and Phase 3C.4E barge-in files remained **byte-for-byte unchanged**:

| File | Verified SHA-256 Digest | Baseline Match |
| :--- | :--- | :---: |
| `poc/voice-agent/src/core/model_adapters.py` | `5c1357f515c9e7f117d3e33ea20401eb71606bfe9cc0897a528df6c1767bc891` | **MATCH** |
| `poc/voice-agent/src/core/model_manager.py` | `63ea1fbf47d22252438f8409e04148fdb35801736abe8e3da3110e231e80e439` | **MATCH** |
| `poc/voice-agent/src/core/pricing_catalogue.py` | `7a2cc3e2b95067bb0ed14e162423a66d34ad970441ebf879f77e0c6f3c028540` | **MATCH** |
| `poc/voice-agent/src/core/model_persistence.py` | `50ff255e892f221a223535fa47bf98ce3dc26851d01885b4a0bc386af057af07` | **MATCH** |
| `poc/voice-agent/src/core/livekit_worker.py` | `607e80d6bafd411bfb3dcbf501c943ec463c3437493f9841e7c3294e257218a5` | **MATCH** |
| `poc/voice-agent/src/core/livekit_agent.py` | `5a49380ec9bebac305cdc1a2d12af7ffe65ca532a894dace9ae50a2a770cde82` | **MATCH** |
| `poc/voice-agent/src/core/egress_gate.py` | `67a0acf46a45f6f458e21e3e2f34cfeb49dbaca67c45c9d6c41f7a58010d9f56` | **MATCH** |
| `poc/voice-agent/src/core/session.py` | `989b5c93f2971f9e47d1f524cac9030d601f7a650b2362a959f75815ce7289f7` | **MATCH** |
| `poc/voice-agent/src/voice_engine/livekit_bridge.py` | `9efea583754a2a0275d606fc280105bf7f9842cdb1e092ec7534ed3424fb1fd2` | **MATCH (3C.4E Frozen)** |
| `poc/voice-agent/src/voice_engine/livekit_worker_integration.py` | `84342299ae459047afbe349085febe990aaebe4c8cc8309f794eebec3cc82d16` | **MATCH (3C.4E Frozen)** |
| `tests/test_phase3c4a_local_sfu_qualification.py` | `3b666101e02b58a704e70c5d0c19604f90dbc200fbe1a806d2a7521dfc3686c4` | **MATCH (3C.4E Frozen)** |

---

## 2. Phase 3C.4D Step 1 Created / Updated Files

| File | SHA-256 Digest |
| :--- | :--- |
| `poc/voice-agent/src/voice_engine/voice_model_qualification.py` *(created)* | `c5cbf1dcb77fe754e5e6cb64d2f4c43a26fc328b971c34a96983fe6230a0a414` |
| `poc/voice-agent/src/voice_engine/openrouter_accounting.py` *(ContextVar async task reset hardening)* | `7d45599de49f834663a34e093c21a2d697f3eaba05b2ccd9e1681344e21bd252` |
| `poc/voice-agent/src/voice_engine/__init__.py` *(exports)* | `a6b5909d3b01e9bd7a9e5356780c4170dba018ddc2fab2dab90b0cf66d021413` |
| `tests/test_phase3c4d_step1_voice_qualification.py` *(created)* | `7664a8095c36bee083547164fa63823d46bca3f5a90b08d404d32813154a6392` |

# Phase 3C.4D Step 2B: Protected File Hash Verification Report

**Date:** `2026-11-28`

---

## 1. Protected Phase 3B & Frozen Phase 3C Files (`shasum -a 256`)

All protected Phase 3B core files and frozen 3C.4A/3C.4E artifacts matched their pre-edit baseline SHA-256 digests **byte-for-byte**:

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
| `tests/test_phase3c4a_local_sfu_qualification.py` | `3b666101e02b58a704e70c5d0c19604f90dbc200fbe1a806d2a7521dfc3686c4` | **MATCH (3C.4E Frozen)** |
| `tests/test_phase3c4e_barge_in_race.py` | `9af0df5de4c44cbd3c8df4fc88e5d41639be2e8581101c335e28411457188af6` | **MATCH (3C.4E Frozen)** |

---

## 2. Step 2B Files Added / Hardened

| File | Final SHA-256 Digest |
| :--- | :--- |
| `poc/voice-agent/src/voice_engine/openrouter_accounting.py` *(added fail-closed unknown cache-write/cache-read settlement guard)* | `1bf9be3ae45fdeb334acaf95a4421e6a81bd32e8a6a8488971cefb76503bf931` |
| `poc/voice-agent/src/voice_engine/provider_adapters.py` *(`resolve_llm_transport_mode` supports live `GuardedOpenRouterAdapter` vs injected)* | `46b8e9a8a0c46606ddefcb82bb1492e3637c3332aae567089e1974b48b0a009d` |
| `tests/test_phase3c4d_step2b_readiness.py` *(created)* | `a8233e27e09e92ff4d1dfb134daec4ba966e36320ef18e0e0f2a4dbbc6cf1573` |

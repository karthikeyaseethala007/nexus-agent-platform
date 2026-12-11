# Phase 3C.4D Step 2A: Protected File Hash Verification Report

**Date:** `2026-11-28`

---

## 1. Protected Phase 3B & Frozen Phase 3C Files (`shasum -a 256`)

All protected Phase 3B core files and frozen 3C.4A/3C.4E artifacts matched their pre-edit SHA-256 baseline digests **byte-for-byte**:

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

## 2. Authorized Step 2A Created / Updated Files

| File | Final SHA-256 Digest |
| :--- | :--- |
| `poc/voice-agent/src/voice_engine/clause_chunker.py` *(created)* | `3ca62787c16ed3758ef79f4846580037ab52e6501c6761b8e6f2e841f6115eba` |
| `poc/voice-agent/src/voice_engine/cartesia_adapter.py` | `d938c1f441c039c86bf8f408ddccba897bfc927d9b32a07ff86b96fbbae96d25` |
| `poc/voice-agent/src/voice_engine/elevenlabs_adapter.py` | `b9f3f73274047a4d15f4858adc2eb89c5dcfd5a6e96a49e373db9d8d34e49c83` |
| `poc/voice-agent/src/voice_engine/interfaces.py` | `e1d5512637b1385cd33e4f5fadb0eb71550847a16d943a1b07f9287c9fe78c0c` |
| `poc/voice-agent/src/voice_engine/openrouter_accounting.py` | `7948e254681e7c39c94f93cc9b2d7975fa1b3f9056dfc0da378242f9abf48f17` |
| `poc/voice-agent/src/voice_engine/voice_model_qualification.py` | `f280f6380bcca26ca8417eb428d8d00282d37f31224ab305f817e07550545c6b` |
| `poc/voice-agent/src/voice_engine/livekit_worker_integration.py` | `b058baa1890b81c6b63dadd8b0f9822c486ab6cf882a35f61ea12c2b78c1d4eb` |
| `poc/voice-agent/src/voice_engine/__init__.py` | `eb8cf12953df26450b372ffd743a7620bf84123e351c8fa5ed4448e70e792065` |
| `tests/test_phase3c4d_step2a_streaming_worker.py` *(created)* | `a59c549bbc2b68b53288cae21b0bdc28ac7a046c384b661fea26b1d1bed71e45` |

# Phase 3C.4E: Protected File Hash Verification Report

**Date:** `2026-11-28`

---

## 1. Protected Phase 3B Files SHA-256 Digest Comparison

Verified via `shasum -a 256` before and after Phase 3C.4E edits — **100% identical**:

| Protected File | SHA-256 Digest | Match |
| :--- | :--- | :---: |
| `poc/voice-agent/src/core/livekit_worker.py` | `607e80d6bafd411bfb3dcbf501c943ec463c3437493f9841e7c3294e257218a5` | **MATCH** |
| `poc/voice-agent/src/core/livekit_agent.py` | `5a49380ec9bebac305cdc1a2d12af7ffe65ca532a894dace9ae50a2a770cde82` | **MATCH** |
| `poc/voice-agent/src/core/egress_gate.py` | `67a0acf46a45f6f458e21e3e2f34cfeb49dbaca67c45c9d6c41f7a58010d9f56` | **MATCH** |
| `poc/voice-agent/src/core/model_manager.py` | `63ea1fbf47d22252438f8409e04148fdb35801736abe8e3da3110e231e80e439` | **MATCH** |
| `poc/voice-agent/src/core/model_adapters.py` | `5c1357f515c9e7f117d3e33ea20401eb71606bfe9cc0897a528df6c1767bc891` | **MATCH** |
| `poc/voice-agent/src/core/pricing_catalogue.py` | `7a2cc3e2b95067bb0ed14e162423a66d34ad970441ebf879f77e0c6f3c028540` | **MATCH** |
| `poc/voice-agent/src/speech/*` (`8` files) | All 8 baseline digests unchanged | **ALL MATCH** |
| `poc/voice-agent/src/telephony/*` (`15` files) | All 15 baseline digests unchanged | **ALL MATCH** |
| `poc/voice-agent/src/web/*` (`3` files) | All 3 baseline digests unchanged | **ALL MATCH** |

*(Note: Authorized test file [test_phase3c4a_local_sfu_qualification.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c4a_local_sfu_qualification.py) received a single surgical fix at `line 612` adding `ns >= t_barge_ns` per Phase 3C.4E authorization while leaving `assert old_after_new == []` intact.)*

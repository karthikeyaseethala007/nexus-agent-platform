# Protected File Hash Report: Phase 3C.4B Step 2A OpenRouter Remediation

**Date:** `2026-11-28`

---

## 1. SHA-256 Digest Comparison (`shasum -a 256`)

All protected Phase 3B files (`poc/voice-agent/src/{core,speech,telephony,web}/*.py`) and [test_phase3c4a_local_sfu_qualification.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c4a_local_sfu_qualification.py) remain byte-for-byte identical:

| Protected File | SHA-256 Digest Verified | Matches Baseline |
| :--- | :--- | :---: |
| `poc/voice-agent/src/core/model_manager.py` | `63ea1fbf47d22252438f8409e04148fdb35801736abe8e3da3110e231e80e439` | **MATCH** |
| `poc/voice-agent/src/core/model_adapters.py` | `5c1357f515c9e7f117d3e33ea20401eb71606bfe9cc0897a528df6c1767bc891` | **MATCH** |
| `poc/voice-agent/src/core/pricing_catalogue.py` | `7a2cc3e2b95067bb0ed14e162423a66d34ad970441ebf879f77e0c6f3c028540` | **MATCH** |
| `poc/voice-agent/src/core/livekit_worker.py` | `607e80d6bafd411bfb3dcbf501c943ec463c3437493f9841e7c3294e257218a5` | **MATCH** |
| `poc/voice-agent/src/core/livekit_agent.py` | `5a49380ec9bebac305cdc1a2d12af7ffe65ca532a894dace9ae50a2a770cde82` | **MATCH** |
| `poc/voice-agent/src/core/egress_gate.py` | `67a0acf46a45f6f458e21e3e2f34cfeb49dbaca67c45c9d6c41f7a58010d9f56` | **MATCH** |
| `poc/voice-agent/src/speech/*` (`8` files) | Baseline digests identical | **ALL MATCH** |
| `poc/voice-agent/src/telephony/*` (`15` files) | Baseline digests identical | **ALL MATCH** |
| `poc/voice-agent/src/web/*` (`3` files) | Baseline digests identical | **ALL MATCH** |
| `tests/test_phase3c4a_local_sfu_qualification.py` | `6d081796c05089bcb212f7fdaea9fb66b301b19c4547a25c722be11096f3d5f6` | **MATCH** |

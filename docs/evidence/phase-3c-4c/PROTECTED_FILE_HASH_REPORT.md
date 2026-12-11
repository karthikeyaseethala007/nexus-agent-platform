# Phase 3C.4C: Protected File Hash Verification Report

**Date:** `2026-11-28`

---

## 1. Protected Phase 3B Core Files (`shasum -a 256`)

All protected Phase 3B files remained **byte-for-byte identical** before and after Phase 3C.4C implementation:

| File | Verified SHA-256 Digest | Baseline Match |
| :--- | :--- | :---: |
| `poc/voice-agent/src/core/model_adapters.py` | `5c1357f515c9e7f117d3e33ea20401eb71606bfe9cc0897a528df6c1767bc891` | **MATCH** |
| `poc/voice-agent/src/core/model_manager.py` | `63ea1fbf47d22252438f8409e04148fdb35801736abe8e3da3110e231e80e439` | **MATCH** |
| `poc/voice-agent/src/core/pricing_catalogue.py` | `7a2cc3e2b95067bb0ed14e162423a66d34ad970441ebf879f77e0c6f3c028540` | **MATCH** |
| `poc/voice-agent/src/core/model_persistence.py` | `50ff255e892f221a223535fa47bf98ce3dc26851d01885b4a0bc386af057af07` | **MATCH** |
| `poc/voice-agent/src/core/livekit_worker.py` | `607e80d6bafd411bfb3dcbf501c943ec463c3437493f9841e7c3294e257218a5` | **MATCH** |
| `poc/voice-agent/src/core/livekit_agent.py` | `5a49380ec9bebac305cdc1a2d12af7ffe65ca532a894dace9ae50a2a770cde82` | **MATCH** |
| `poc/voice-agent/src/core/egress_gate.py` | `67a0acf46a45f6f458e21e3e2f34cfeb49dbaca67c45c9d6c41f7a58010d9f56` | **MATCH** |

---

## 2. Protected `src/speech/*`, `src/telephony/*`, and `src/web/*` Files

- `poc/voice-agent/src/speech/*.py` (8 files): unchanged (`848c1ef8...` through `a65c5b70...`).
- `poc/voice-agent/src/telephony/*.py` (15 files): unchanged (`5e61a1eb...` through `be5c8758...`).
- `poc/voice-agent/src/web/*.py` (3 files): unchanged (`ddec0986...`, `a6cab8e8...`, `2f5bb184...`).
- `tests/test_phase3c4a_local_sfu_qualification.py`: `3b666101e02b58a704e70c5d0c19604f90dbc200fbe1a806d2a7521dfc3686c4` (untouched since Phase 3C.4E).

---

## 3. Authorized Phase 3C.4C File Digests

| Authorized File | Final SHA-256 Digest |
| :--- | :--- |
| `poc/voice-agent/src/voice_engine/openrouter_accounting.py` | `61ee021190b378c455cffb34d13b2be906aba604d6315f18e8827b313b373875` |
| `poc/voice-agent/src/voice_engine/qualification_guardrails.py` | `00cd730f90c7cd4e2507cff9abdfb1269fb9d4ae760c1ae46c0dbb448503d4f9` |
| `poc/voice-agent/src/voice_engine/__init__.py` | `820e9d976ea2221850b4e5af026a21cb815838b98cd293b1d0ccb21974c1e9e4` |
| `tests/test_phase3c4c_openrouter_reasoning_accounting.py` | `0f4b1a0222a0e3cbe01afd12c8f747b0b9aea7b2192a1a9c09418f290f4b2cdf` |

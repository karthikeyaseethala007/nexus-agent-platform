# Phase 3C.4D Step 2F: Protected & Step 2E Baseline SHA-256 Manifest

**Date:** `2026-11-28`  
**Verification Method:** `shasum -a 256` executed directly against repository files with zero code/config edits in Step 2F.

| File | Verified SHA-256 Digest | Baseline Match |
| :--- | :--- | :---: |
| `poc/voice-agent/src/core/model_adapters.py` | `5c1357f515c9e7f117d3e33ea20401eb71606bfe9cc0897a528df6c1767bc891` | **MATCH (3B Protected)** |
| `poc/voice-agent/src/core/model_manager.py` | `63ea1fbf47d22252438f8409e04148fdb35801736abe8e3da3110e231e80e439` | **MATCH (3B Protected)** |
| `poc/voice-agent/src/core/pricing_catalogue.py` | `7a2cc3e2b95067bb0ed14e162423a66d34ad970441ebf879f77e0c6f3c028540` | **MATCH (3B Protected)** |
| `poc/voice-agent/src/core/model_persistence.py` | `50ff255e892f221a223535fa47bf98ce3dc26851d01885b4a0bc386af057af07` | **MATCH (3B Protected)** |
| `poc/voice-agent/src/core/livekit_worker.py` | `607e80d6bafd411bfb3dcbf501c943ec463c3437493f9841e7c3294e257218a5` | **MATCH (3B Protected)** |
| `poc/voice-agent/src/core/livekit_agent.py` | `5a49380ec9bebac305cdc1a2d12af7ffe65ca532a894dace9ae50a2a770cde82` | **MATCH (3B Protected)** |
| `poc/voice-agent/src/core/egress_gate.py` | `67a0acf46a45f6f458e21e3e2f34cfeb49dbaca67c45c9d6c41f7a58010d9f56` | **MATCH (3B Protected)** |
| `poc/voice-agent/src/core/session.py` | `989b5c93f2971f9e47d1f524cac9030d601f7a650b2362a959f75815ce7289f7` | **MATCH (3B Protected)** |
| `poc/voice-agent/src/speech/deepgram_stt.py` | `9e3a4bdc16628a8756759d940de458ae7cfe70a1a82d76e6a6901d2af1d230e8` | **MATCH (3B Protected)** |
| `poc/voice-agent/src/speech/cartesia_tts.py` | `6bab1e61544d6ee886cd120829844df85493d55f61c616ebe0b0d4da320e55f5` | **MATCH (3B Protected)** |
| `poc/voice-agent/src/speech/elevenlabs_tts.py` | `e225f44a1517642c4480fbd8ad14abad714e3fac82a5d220696d7c94cd9a0584` | **MATCH (3B Protected)** |
| `poc/voice-agent/src/voice_engine/livekit_bridge.py` | `9efea583754a2a0275d606fc280105bf7f9842cdb1e092ec7534ed3424fb1fd2` | **MATCH (3C.4E Frozen)** |
| `tests/test_phase3c4a_local_sfu_qualification.py` | `3b666101e02b58a704e70c5d0c19604f90dbc200fbe1a806d2a7521dfc3686c4` | **MATCH (3C.4E Frozen)** |
| `tests/test_phase3c4e_barge_in_race.py` | `9af0df5de4c44cbd3c8df4fc88e5d41639be2e8581101c335e28411457188af6` | **MATCH (3C.4E Frozen)** |
| `poc/voice-agent/src/voice_engine/qualification_guardrails.py` | `ab592962d3a791a10b5d088fc792195a38e4067fc3f77df49dfe3ba6787f7096` | **MATCH (Step 2E)** |
| `poc/voice-agent/src/voice_engine/provider_adapters.py` | `a0488fb384fa39c0cf1dca57a385ce65cf1c0c48c1879ef3a5bd72c7e6462bad` | **MATCH (Step 2E)** |
| `poc/voice-agent/src/voice_engine/deepgram_adapter.py` | `4ea9ceb724b78c32299bcf771284e16d933bbf1b811aaf658a7e7e9897c64138` | **MATCH (Step 2E)** |
| `poc/voice-agent/src/voice_engine/cartesia_adapter.py` | `6082170e6363e29eb01f145e84e544f17af3292999e416201ccb17e4cf1944d5` | **MATCH (Step 2E)** |
| `poc/voice-agent/src/voice_engine/elevenlabs_adapter.py` | `b0d252a01d885433b09b4fcbef354e27eaa9c778175990004fb231da3de6915e` | **MATCH (Step 2E)** |
| `poc/voice-agent/src/voice_engine/openrouter_accounting.py` | `f63a75429056ea88e968ea6249da677017de436a1eef2c73f2bacd27bfc7f86d` | **MATCH (Step 2E)** |
| `poc/voice-agent/src/voice_engine/benchmark_runner.py` | `02b51dba09a2e3fc132aa24ebc18dbfaa718dccedc70e3acbfce021f69849f56` | **MATCH (Step 2E)** |
| `poc/voice-agent/src/voice_engine/livekit_worker_integration.py` | `570bce89c51117ca2355cfc77b5afae8041d7c482fb28845d2c2089532c623f6` | **MATCH (Step 2E)** |
| `tests/test_phase3c4d_step2e_live_worker_guardrails.py` | `7789ec0f87fc434582d6093e07b9510a1a5d28a6409aa2ea5396f2e3303b7958` | **MATCH (Step 2E)** |

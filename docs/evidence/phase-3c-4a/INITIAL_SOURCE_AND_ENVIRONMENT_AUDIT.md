# Nexus Agent Platform — Phase 3C.4A: Initial Source and Environment Audit

**Audit Date:** `2026-11-27`  
**Audit Method:** Read-only inspection prior to modifying or creating any Phase 3C.4A harness or test file.

---

## 1. Local Infrastructure & SDK Inventory

| Component | Observed Availability / Version | Isolation Plan for Phase 3C.4A |
| :--- | :--- | :--- |
| **`livekit-server` binary** | **Available** at `poc/voice-agent/bin/livekit-server` (`livekit-server version 1.13.11`) | Pre-existing dev process (`PID 59620` on `--dev`) is running separately and MUST NOT be shared or altered. Phase 3C.4A spawns an ephemeral dedicated `livekit-server` subprocess bound strictly to `127.0.0.1`, custom free ports, `room.auto_create: false`, and fresh CSPRNG API keys. |
| **PostgreSQL Test Database** | **Available** — `PostgreSQL 16.16 (Homebrew) on aarch64-apple-darwin27.2.0` at `127.0.0.1:5433` (`nexus_telephony`) | Uses existing test DB (`nexus_admin` for additive schema check, `nexus_app` `NOBYPASSRLS` for runtime RLS & fencing queries). Zero production DB access. |
| **Python Environment & Packages** | `Python 3.14.6` in `poc/voice-agent/.venv`: `livekit==1.2.1`, `livekit-agents==1.8.13`, `livekit-api==1.2.3`, `psycopg==3.3.9`, `pydantic==2.14.4`, `websockets==17.4`, `psutil==7.2.2`, `pytest==9.2.0` | Sufficient as-is; zero package installs or downloads required. |
| **Phase 3C.1–3C.3 Engine Modules** | `poc/voice-agent/src/voice_engine/` (`contracts.py`, `interfaces.py`, `session_manager.py`, `audio_streaming.py`, `provider_adapters.py`, `deepgram_adapter.py`, `cartesia_adapter.py`, `elevenlabs_adapter.py`, `livekit_bridge.py`, `livekit_worker_integration.py`, `postgres_persistence.py`, `metrics_exporter.py`, `benchmark_runner.py`) | Ready to wire into real LiveKit SFU WebRTC tracks & `rtc.AudioSource` / `rtc.AudioStream`. |

---

## 2. Initial Git Status Snapshot

Observed via `git status -s` prior to Phase 3C.4A changes:
- Pre-existing tracked modifications (unchanged since Phase 3C/3C.1/3C.2/3C.3): `.env.example`, `docs/architecture/overview.md`, `docs/architecture/technology-decisions.md`, `docs/architecture/threat-model.md`.
- Untracked existing project directories/files: `poc/`, `tests/`, `docs/evidence/`, `docs/architecture/`, `docs/ecosystem/`, `infra/`, `pyproject.toml`, `pytest.ini`, `requirements.txt`, prior-phase manifests/bundles.

---

## 3. Baseline SHA-256 Hashes of Protected Phase 3B Files (§3 & §11)

Recorded before any Phase 3C.4A test execution (to be re-verified identically post-test):

| Protected File | Baseline SHA-256 |
| :--- | :--- |
| `poc/voice-agent/src/core/livekit_worker.py` | `607e80d6bafd411bfb3dcbf501c943ec463c3437493f9841e7c3294e257218a5` |
| `poc/voice-agent/src/core/livekit_agent.py` | `5a49380ec9bebac305cdc1a2d12af7ffe65ca532a894dace9ae50a2a770cde82` |
| `poc/voice-agent/src/core/egress_gate.py` | `67a0acf46a45f6f458e21e3e2f34cfeb49dbaca67c45c9d6c41f7a58010d9f56` |
| `poc/voice-agent/src/speech/__init__.py` | `848c1ef8c32a1c9565ade1a6b0a1c820e447a1cbbf5baef44efe05547ae7579f` |
| `poc/voice-agent/src/speech/audio_converter.py` | `ac2dee1fe1469a050d0fb73bd51fb6102adf7b692bd3782c0cbab9b30c2a76b7` |
| `poc/voice-agent/src/speech/base.py` | `13ecd2f0e3721226a441cf7ccd4aa9b9dd80eaaac237929b971f5d8649eb8fc1` |
| `poc/voice-agent/src/speech/cartesia_tts.py` | `6bab1e61544d6ee886cd120829844df85493d55f61c616ebe0b0d4da320e55f5` |
| `poc/voice-agent/src/speech/deepgram_stt.py` | `9e3a4bdc16628a8756759d940de458ae7cfe70a1a82d76e6a6901d2af1d230e8` |
| `poc/voice-agent/src/speech/elevenlabs_tts.py` | `e225f44a1517642c4480fbd8ad14abad714e3fac82a5d220696d7c94cd9a0584` |
| `poc/voice-agent/src/speech/factory.py` | `49edeec37ba2f3be4e5649fe32d6530fd2356a0fddaf6eb6415eaccbb93479b0` |
| `poc/voice-agent/src/speech/mock_speech.py` | `a65c5b7055721327419cfc8d38226fdc98d09541aedac85a48671cae4509d766` |
| `poc/voice-agent/src/telephony/__init__.py` | `5e61a1ebc43c7bf021638104bbb4ef6db79042b8e925668e92d7fee4f19ceef0` |
| `poc/voice-agent/src/telephony/base.py` | `96c9d29ba72ffcd4735b0a5a5d971f7bdb5167524274a051d2e66be09c40487d` |
| `poc/voice-agent/src/telephony/carrier_edge.py` | `f223205ecab51414b5becaa565cddb29ade72d195cff84f54f295d0053278515` |
| `poc/voice-agent/src/telephony/circuit_breaker.py` | `394c774d35adcbe0cd16e97552c4fe863a02ddb78efad6332c1ccfda54ba0160` |
| `poc/voice-agent/src/telephony/codecs.py` | `84d52d8393183658163e0d3537f830243c076cc9ed9e628a56a3730f0519d499` |
| `poc/voice-agent/src/telephony/compliance.py` | `9529e852c61cac7ae2e6495ef7dcea95cb3ad3efc7b2beae3fa8072a3202c663` |
| `poc/voice-agent/src/telephony/exotel_adapter.py` | `1bec35cb92c3b78961d0508244b2f30f5a43abebfaacdb2a26566d3d2b7e3855` |
| `poc/voice-agent/src/telephony/exotel_stream_handler.py` | `0f0d69198375670ccd4d429c2fc79b74e1bb58a801a3bfd500dddb4d55b9ea96` |
| `poc/voice-agent/src/telephony/livekit_bridge.py` | `6614a0ef1e912829f124f6ce32463baec48943f4bfff6d4cdf2ee90cff75f6f2` |
| `poc/voice-agent/src/telephony/media_runtime.py` | `f7b8f4ae3479281ec04a7209333ca1b550a06f30c9b1dca406366f7c7d78ba0a` |
| `poc/voice-agent/src/telephony/persistence.py` | `c55348bf8ec56b7c8b54666ee2299d2b4f1ef5c191b98402ab4e53c77e9aa06d` |
| `poc/voice-agent/src/telephony/sfu_fencing.py` | `300a123f6c687caf6ed7a870470af799250ce635eeb93f651c032f7cefdc6d07` |
| `poc/voice-agent/src/telephony/twilio_adapter.py` | `e41b95509115f0731f6625b642171ba7087f413fe9f2171ba7087f413fe9f217` |
| `poc/voice-agent/src/telephony/twilio_stream_handler.py` | `55501021a42b59c52b5c2bcce3c19ed18788b98e5386bfe3a629dbe58a94d023` |
| `poc/voice-agent/src/telephony/twilio_validator.py` | `be5c87586c394adbf02f7763cb338194424de54ec517e2c5e7d381c11258bb5d` |
| `poc/voice-agent/src/web/__init__.py` | `ddec0986f9df865a51dcd5ae6dc61860c674fbc55e371b583ea60fae0c496ff9` |
| `poc/voice-agent/src/web/security_middleware.py` | `a6cab8e8dab4bafacf0f723a0108b3d6772a78d767f5e66cbdf6215562484366` |
| `poc/voice-agent/src/web/server.py` | `2f5bb184032cd3bd0fb8ac7da41fe2347ad3a38e60892b6438ebd8678bcbb311` |

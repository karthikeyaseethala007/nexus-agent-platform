# Phase D.6.2 Read-Only Security Verification Report

**Date:** 2026-12-10  
**Repository:** `/Users/karthikeya.s/Documents/agent`  
**Branch:** `main`  
**HEAD:** `ab9015046d63c25396bebcb336dee185b433354b` (`ab90150`)  
**Execution Mode:** Strictly read-only (zero source, test, configuration, or prior-evidence modifications).  
**Final Decision:** Critical/High implementation gaps identified (`C-001`, `EDGE-CG-01`, `C-002`) — **`NOT READY`**; awaiting maintainer approval before further remediation or external acceptance.

---

## 1. Starting HEAD, Branch & Working-Tree State
- **Branch / HEAD:** `main` @ `ab9015046d63c25396bebcb336dee185b433354b`.
- **Uncommitted Tracked Diff (`git diff ab90150 --stat`):**
  - `.specify/memory/constitution.md` (`65 ++++---`)
  - `docs/INDEPENDENT_REVIEW_REQUEST.md` (`12 ++`)
  - `poc/voice-agent/src/core/livekit_agent.py` (`23 ++-`)
  - `poc/voice-agent/src/core/session.py` (`53 +++++-`)
  - `poc/voice-agent/src/telephony/carrier_edge.py` (`51 +++++-`)
  - `poc/voice-agent/src/telephony/media_runtime.py` (`49 ++++-`)
  - `poc/voice-agent/src/web/server.py` (`13 +-`)
  - `tests/conftest.py` (`238 ++++++++++++++++++++++---`)
- **Preserved Evidence:** All D.3, D.4, D.5, D.6, and D.6.1 files remain untouched.

---

## 2. Exact Files & Evidence Inspected
- **Review A (CarrierEdge Authenticity):** `poc/voice-agent/src/telephony/carrier_edge.py`, `poc/voice-agent/src/telephony/media_runtime.py`, `poc/voice-agent/src/telephony/persistence.py`, `poc/voice-agent/tests/test_phone_disclosure_and_speak_auth.py`.
- **Review B (PostgreSQL Isolation Guard):** `tests/conftest.py`, `tests/test_root_pg_fixture_isolation.py`, `poc/voice-agent/src/core/db_config.py`, `poc/voice-agent/src/core/schema_migrations.py`, `poc/voice-agent/src/core/model_persistence.py`, `poc/voice-agent/src/telephony/persistence.py`, `poc/voice-agent/tests/conftest.py`, `pytest.ini`.
- **Review C (TTS vs. Transport Delivery):** `poc/voice-agent/src/core/session.py`, `poc/voice-agent/src/core/livekit_agent.py`, `poc/voice-agent/src/core/livekit_worker.py`, `poc/voice-agent/src/telephony/media_runtime.py`, `poc/voice-agent/src/telephony/twilio_stream_handler.py`, `poc/voice-agent/src/telephony/exotel_stream_handler.py`, `poc/voice-agent/src/speech/mock_speech.py`, `poc/voice-agent/src/speech/cartesia_tts.py`, `poc/voice-agent/src/speech/elevenlabs_tts.py`.
- **Prior Reports:** `docs/evidence/phase-d3/`, `docs/evidence/phase-d6/D6_REMEDIATION_REPORT.md`, `docs/evidence/phase-d6-1/D6_1_VERIFICATION_REPORT.md`.

---

## 3. CarrierEdge Message-Origin & Lifecycle Findings
- **Payload Validation vs. Message Authenticity:**
  - *Payload validation* (`ActiveEdgeHandle.apply_consent_gate_message`, `carrier_edge.py:1098-1116`; `edge_internal_worker_ws` frame loop, `carrier_edge.py:1866-1892`) strictly enforces `isinstance(..., bool)` for `disclosure_satisfied` and `recording_consent_granted`, `edge_session_id`, `generation`, and monotonic `seq`, failing closed (`1008` + resetting flags + clearing `inbound_queue`).
  - *Message authenticity* is channel-level via `/edge/v1/internal/stream` handshake (`verify_edge_authorization_token` HMAC-SHA256 + DB `validate_edge_session` + `get_stream_reservation` + one-time `consume_edge_authorization` nonce at `carrier_edge.py:1773-1839`). Individual `"consent_gate"` frames carry no per-message MAC.
- **No Producer Implemented (`EDGE-CG-01`):** No worker or runtime (`media_runtime.py` or elsewhere) currently connects to `/edge/v1/internal/stream` or sends `"consent_gate"` messages (`VERIFIED_OFFLINE`). Default `False` keeps inbound capture permanently closed on `CarrierMediaEdge` in production until a worker producer is wired.
- **Additional Lifecycle Gaps:** `handle.internal_ws = websocket` overwrites without checking existing occupancy (`EDGE-CG-02`, `carrier_edge.py:1841`); concurrent `inbound_queue` drain/send between `_carrier_ws_endpoint` and `edge_internal_worker_ws` lacks a lock (`EDGE-CG-03`, `1699-1714, 1851-1862`); `internal_ws` lacks `MAX_EDGE_FRAME_BYTES` check (`EDGE-CG-04`, `1866`); `_carrier_ws_endpoint` `finally:` sets `revoked=True` without clearing `inbound_queue` (`EDGE-CG-05`, `1743-1761`).

---

## 4. PostgreSQL Connection-Path Coverage Matrix

| Connection Path | Pre-Network Blocking | Marker & Tx Handling | Evidence Classification | Notes / Findings |
|---|---|---|---|---|
| `psycopg.connect` | Yes (`_validate_guarded_connect_target`) | `assert_scratch_db_marker_on_connection` + `rollback()` if non-autocommit | `VERIFIED_OFFLINE` | Rejects libpq override `**kwargs` |
| `psycopg.Connection.connect` | Yes (`_guarded_conn_connect`) | `assert_scratch_db_marker_on_connection` + `rollback()` if non-autocommit | `VERIFIED_OFFLINE` | Covered |
| `psycopg.AsyncConnection.connect` | Yes (`_guarded_async_conn_connect`) | `_assert_async_scratch_marker` + `await rollback()` | `VERIFIED_OFFLINE` / `INFERRED_FROM_IMPLEMENTATION` | `REV-B-01`: `row[0]` fails on `dict_row` |
| `psycopg_pool.ConnectionPool._connect` | Yes (`_guarded_pool_connect`) | Delegates to `Connection.connect` | `VERIFIED_OFFLINE` | `REV-B-02/03/04`: callable conninfo/kwargs, thread `skip`, custom `connection_class` |
| `psycopg_pool.AsyncConnectionPool._connect` | Yes (`_guarded_async_pool_connect`) | Delegates to `AsyncConnection.connect` | `VERIFIED_OFFLINE` | Same as `ConnectionPool._connect` |
| Pre-bound `apply_schema_migrations` | Yes (`_guarded_apply_migrations`) | Rebinds `sys.modules` refs + `orig_apply_migrations` hits `psycopg.connect` | `VERIFIED_OFFLINE` | Covered |
| Other paths (`model_persistence.py`, `persistence.py`, `role_provisioning.py`, `maintenance_runner.py`, `voice_engine/postgres_persistence.py`) | Yes under `tests/` | Use `psycopg.connect` / `ConnectionPool` | `VERIFIED_OFFLINE` | No `asyncpg`, `sqlalchemy`, or `from psycopg import connect` found (`VERIFIED_OFFLINE`); `poc/voice-agent/tests/conftest.py` does not share `enforce_root_pg_isolation_guard` (`REV-B-05`) |

---

## 5. TTS Generation vs. Actual Disclosure Transport Delivery

1. **TTS Generation (`session.py:258-268, 769-783`):** `play_disclosure()` -> `speak()` -> `_run_tts()` iterates `self.tts.synthesize_stream(text)`. `VERIFIED_OFFLINE`.
2. **Audio Chunk Consumption (`session.py:771-781`):** `emitted_audio_bytes > 0` and `saw_final_chunk` measure **TTS provider output only** (`VERIFIED_OFFLINE`). `chunk.audio_bytes` is discarded after emitting `VoiceEventType.AUDIO_OUTPUT_CHUNK` (`{"size_bytes", "is_final"}`).
3. **Transport Handoff (`C-001`, Critical):** **0 bytes of disclosure audio are converted, encoded, or handed to any transport** during `play_disclosure()` (`VERIFIED_OFFLINE`). Neither `LiveKitVoiceAgent.publish_audio_frame()` / `speak_text_to_room()` (`livekit_agent.py:397-461`) nor `CarrierMediaSessionRunner.enqueue_agent_audio()` / `_outbound_pump_loop()` (`media_runtime.py:283, 383-390, 440-450, 600-638`) is invoked by `play_disclosure()` or `VoiceSession.speak()`.
4. **Post-TTS Transport Failure & Race (`C-002`, High):** `play_disclosure()` sets `_disclosure_played = True` immediately on TTS stream completion without awaiting transport queue drain, `AudioSource` playout, or Twilio `mark` ack (`twilio_stream_handler.py:265-287`, `media_runtime.py:422-426`). There is **no** remote-participant playback acknowledgment (`VERIFIED_OFFLINE`).
5. **ElevenLabs Finality (`C-003`, Medium):** `ElevenLabsTTS.synthesize_stream()` (`elevenlabs_tts.py:114-123`) skips `yield` when `isFinal: true` arrives without `b64_audio`, leaving `saw_final_chunk = False`. `VERIFIED_OFFLINE`.
6. **Live SFU/PSTN Audibility (`C-004`, Low):** Actual remote audio delivery and playback are `NOT_VERIFIABLE_OFFLINE` / `NOT_RUN`.

---

## 6. Unresolved Decisions Preserved (F-02 & F-06)
- **F-02 (`BLOCKED: PRODUCT/COMPLIANCE DECISION REQUIRED`):** LiveKit `VoiceSession` gates persistent `_capture_buffer` on `recording_consent_state == "GRANTED" and not recording_suppressed`, while transient `stt.push_audio()` remains allowed post-disclosure after `revoke_recording_consent()` (`test_worker_interrupt_handler.py:550-553`). `CarrierMediaSessionRunner` and `CarrierMediaEdge` gate both capture and STT.
- **F-06 (`BLOCKED: PRODUCT/COMPLIANCE DECISION REQUIRED`):** Live carrier consent collection (DTMF/verbal opt-in/decline) is unimplemented; carrier audio remains fail-closed while consent is `"PENDING"`.

---

## 7. Commands Executed & Exact Results (Read-Only)
1. **Root PG Isolation + P04 Suite (repo root):**
   - `poc/voice-agent/.venv/bin/pytest -q tests/test_root_pg_fixture_isolation.py tests/test_p04_telephony_webhooks_and_sessions.py`
   - Result: **`17 passed, 2 skipped in 1.25s`** (`exit_code=0`, `VERIFIED_OFFLINE`).
2. **Offline Baseline (`poc/voice-agent`):**
   - `.venv/bin/pytest -q -m "not integration" --ignore=tests/test_live_sfu_integration.py -rs`
   - Result: **`346 passed, 34 skipped in 18.07s`** (`exit_code=0`, `VERIFIED_OFFLINE`; all 34 skips are PG scratch-DB skips).
3. **Isolated PG Guard File (Review B, repo root):**
   - `poc/voice-agent/.venv/bin/python -m pytest tests/test_root_pg_fixture_isolation.py -v`
   - Result: **`10 passed`** (`exit_code=0`, `VERIFIED_OFFLINE`).

---

## 8. Checks `NOT_RUN` and Why
- LiveKit real-audio acceptance (`NEXUS_ACCEPTANCE_REAL_AUDIO=1`), native-host 30 ms / 120 ms latency benchmarks, live Twilio/Exotel PSTN calls, Python 3.12 runtime `pytest`, and authorized PostgreSQL 16 scratch/staging execution: **`NOT_RUN`** / **`BLOCKED`** (prohibited in read-only D.6.2; requires live infrastructure and maintainer authorization).

---

## 9. Gitleaks Result
- Verified on `D6_2_READ_ONLY_VERIFICATION_REPORT.md` with `--redact --no-banner` (`GITLEAKS_D6_2_CLEAN`).

---

## 10. Severity-Ranked Findings
1. **[Critical] C-001** (`session.py:268-280,769-782`, `livekit_agent.py:397-461`, `media_runtime.py:383-390,481`): `play_disclosure()` / `VoiceSession.speak()` discards `chunk.audio_bytes` and never delivers disclosure audio to any transport (`VERIFIED_OFFLINE`).
2. **[High] EDGE-CG-01** (`carrier_edge.py:1887-1892`, `media_runtime.py`): `"consent_gate"` has no internal worker producer in the repo (`VERIFIED_OFFLINE`).
3. **[High] C-002** (`media_runtime.py:440-485,600-638`, `session.py:254-275,785-792`): Disclosure completion does not await transport send, queue drain, or Twilio `mark` ack (`VERIFIED_OFFLINE`).
4. **[Medium] EDGE-CG-02** (`carrier_edge.py:1841`): `handle.internal_ws` overwrites without checking existing socket occupancy (`VERIFIED_OFFLINE`).
5. **[Medium] C-003** (`elevenlabs_tts.py:114-123`): Final empty-audio `isFinal: true` message does not yield `is_final=True` chunk (`VERIFIED_OFFLINE`).
6. **[Medium] REV-B-01** (`tests/conftest.py:175-189`): `_assert_async_scratch_marker` indexes `row[0]`, failing on `dict_row` (`INFERRED_FROM_IMPLEMENTATION`).
7. **[Low] EDGE-CG-03 / EDGE-CG-04** (`carrier_edge.py:1699-1714,1851-1907`): Concurrent `inbound_queue` drain lacks lock; `internal_ws` lacks `MAX_EDGE_FRAME_BYTES` check (`VERIFIED_OFFLINE`).
8. **[Low] REV-B-02 / REV-B-03 / REV-B-04** (`tests/conftest.py:229-243`): Callable `conninfo`/`kwargs` on pools, background thread `pytest.skip` -> `PoolTimeout`, and custom `connection_class` marker gap (`VERIFIED_OFFLINE` / `INFERRED_FROM_IMPLEMENTATION`).
9. **[Low] C-004** (`livekit_agent.py:423`, `media_runtime.py:624-631`): Remote SFU/PSTN playback unverifiable offline (`NOT_VERIFIABLE_OFFLINE`).
10. **[Info] EDGE-CG-05 & REV-B-05** (`carrier_edge.py:1743-1761`, `poc/voice-agent/tests/conftest.py`): Defense-in-depth queue clear on carrier disconnect; `poc/voice-agent/tests/conftest.py` scope boundary (`VERIFIED_OFFLINE`).

---

## 11. Recommended Follow-Up Actions (Awaiting Maintainer Approval)
1. **Fix `C-001` & `C-002`:** Wire `VoiceSession.speak()` audio chunks to `LiveKitVoiceAgent` (`AudioSource`) and `CarrierMediaSessionRunner` (`enqueue_agent_audio()`), and gate `play_disclosure()` completion on transport dispatch + `drain_queues()` / Twilio `mark` ack.
2. **Fix `EDGE-CG-01` & `EDGE-CG-02`:** Implement the internal worker `consent_gate` producer for `CarrierMediaEdge` and guard `handle.internal_ws` occupancy under `edge._lock`.
3. **Fix `C-003` & `REV-B-01`:** Yield trailing `is_final=True` chunk in `ElevenLabsTTS.synthesize_stream()` and support `dict_row` in `_assert_async_scratch_marker`.
4. **Resolve `F-02` & `F-06`:** Obtain Product/Compliance decision on WebRTC STT consent and live carrier consent collection, and assign an independent external security reviewer.

---

## 12. Final Decision
- **Read-Only Verification:** Complete.
- **Release Posture:** **`NOT READY`** — no source/test modifications, commits, pushes, or external acceptance executed; awaiting maintainer approval.

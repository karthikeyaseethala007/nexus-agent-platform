# Phase D.6.3 Disclosure Delivery Report

**Date:** 2026-12-11
**Repository:** `/Users/karthikeya.s/Documents/agent`
**Branch:** `main` @ `ab9015046d63c25396bebcb336dee185b433354b` + uncommitted tree (no commits made)
**Execution mode:** Local only. No push/remotes, no installs, no DB connections, no services, no paid calls, no secret-file access.
**Overall release posture: NOT READY** (independent review, F-02/F-06 decisions, and live acceptance outstanding)

---

## 1. Starting state

- Branch `main`, HEAD `ab90150`. Pre-existing uncommitted tracked changes (9 files) and ~32 untracked paths from D.3–D.6 work preserved throughout; nothing reset, stashed, cleaned, or overwritten.
- Starting offline baseline (recorded before D.6.3 edits this session), from `poc/voice-agent`:

  ```sh
  .venv/bin/pytest -q -m "not integration" --ignore=tests/test_live_sfu_integration.py -rs
  # 346 passed, 34 skipped in 18.18s, exit 0 (all skips = scratch-DB prerequisites)
  ```

- Prior evidence read: D.6.2 report (`docs/evidence/phase-d6-2/`, NOT READY), D.6 and D.6.1 reports (343→346 passed), constitution + `GEMINI.md` (both still govern; `CLAUDE.md` created this session defers to them).

## 2. D.6.2 findings addressed

| Finding | Resolution |
|---|---|
| C-001 disclosure audio generated but not transport-delivered / dual-path duplication / silent no-transport return | `_deliver_tts_chunk` rewritten: exactly one transport (carrier callback if configured, else LiveKit AudioSource), raises `TTS_TRANSPORT_NOT_CONFIGURED` / `TRANSPORT_NOT_OPEN_FOR_AUDIO` / `CARRIER_TRANSPORT_REJECTED_AUDIO` instead of silent return. `connect_and_start` reordered so media exists before `session.start()` plays disclosure. Session sink returning `False` now fails the speak. Production `VoiceSession` without a transport sink raises `ConfigurationError`. |
| C-002 disclosure marked complete on TTS generation alone | Gate now requires per-chunk transport acceptance plus flush (below). States kept distinct; no playback claim. |
| C-003 ElevenLabs empty final frame skipped | Already yielded empty `is_final=True` chunk in tree; verified + regression-tested (non-empty final, empty-after-audio, empty-only, provider error). Empty-only still fails disclosure (0 emitted bytes). |
| EDGE-CG-01 no consent-gate producer | New authenticated client `src/telephony/edge_worker_client.py` (fresh one-time header token per connect, `X-Nexus-Worker-Id` binding, never logs token). Runner payload now echoes tenant/carrier/call binding; receiver rejects frame-level tenant/carrier/call mismatches. Deployment wiring of the client into a worker entrypoint remains BLOCKED (§8). |
| EDGE-CG-02 socket replacement | Occupancy check under edge lock (pre-existing in tree); verified by duplicate-socket TestClient test. |
| EDGE-CG-03 concurrent queue drain | `inbound_drain_lock` (pre-existing) now also held while applying `consent_gate` messages; verified by lifecycle tests. |
| EDGE-CG-04 frame size | Internal socket: pre-parse cap `MAX_EDGE_FRAME_BYTES*2` (base64 headroom for max PCM) + decoded-PCM ≤ `MAX_EDGE_FRAME_BYTES` + new control-frame cap `MAX_EDGE_FRAME_BYTES`. Oversized control frame test added. |
| EDGE-CG-05 queue clear on disconnect/revocation | Carrier/internal disconnect already cleared; `revoke_and_close_session` now also clears queue + resets consent flags at revoke time. |
| REV-B-01 dict-row marker | Async helper extracted to module level with Mapping/tuple-safe extraction (fail-closed `RuntimeDatabaseIdentityError`); sync `db_config` helper aligned. No-DB fake-conn tests for tuple/list/dict/missing/invalid rows. |

Additional latent defect fixed: `media_runtime.py` used `json`/`base64` without importing them (would `NameError` on the Exotel pre-start disclosure path and on `sync_edge_consent_gate`).

## 3. End-to-end disclosure audio flow (as implemented)

`play_disclosure()` (nonce-authorized task only) → `VoiceSession.speak()` → `_run_tts()` iterates `tts.synthesize_stream()` → per non-empty chunk calls sink `LiveKitVoiceAgent._deliver_tts_chunk()`:

1. Transport selection: carrier callback (`CarrierMediaSessionRunner.enqueue_agent_audio`) **xor** LiveKit `AudioSource` publication (never both). No transport ⇒ raise.
2. Format: resample PCM16 to agent/transport rate (`AudioResampler`), 1 channel; carrier queue stores `(bytes, source_rate)`; outbound pump re-frames per carrier (Twilio μ-law via bridge / Exotel 320-byte-aligned PCM16).
3. Sink rejection (`False`/exception/cancellation) propagates: `_run_tts` task fails ⇒ `_last_speak_completed` stays False ⇒ `play_disclosure` raises, gate stays closed.
4. Flush: session `on_tts_transport_flush` →
   - LiveKit-only: `_deliver` already required per-frame `capture_frame` completion via publication gate (`dispatched && completed`); flush re-checks gate open + connected; no transport ⇒ `False`.
   - Carrier: `CarrierMediaSessionRunner._flush_disclosure_and_outbound_transport` — agent flush, then `drain_queues`, then requires queue empty, not sending, no drops, no send failure, gate open, not closed/lease-lost.
5. Only then `_disclosure_played = True` and `CONSENT_DISCLOSURE_PLAYED` emits.

Session isolation: sink/flush are per-`VoiceSession` instance attributes wired at agent construction; cross-session test proves no shared delivery. Tenant/call binding is by construction (runner/agent are created per tenant+call) and by the edge frame binding in §2.

## 4. Transport completion semantics by transport

| State | LiveKit AudioSource | Carrier (Twilio/Exotel via runner) | CarrierMediaEdge internal |
|---|---|---|---|
| TTS_GENERATED | provider emitted chunk | same | n/a |
| TRANSPORT_ACCEPTED | `capture_frame` completed through publication gate per frame | PCM queued in bounded outbound queue (`enqueue_agent_audio` returned True) | edge `send_outbound_carrier_frame` accepted |
| TRANSPORT_DRAINED | **gate threshold** = accepted (per-frame completion) + gate still open/connected at flush | **gate threshold** = queue drained AND egress-gate WS send `completed` for every frame AND zero drops/failures | consent ack received by producer (local evidence only) |
| REMOTE_ACKNOWLEDGED | not supported (no SFU playback ack consumed) | Twilio `mark` exists but is **not** awaited → not claimed | ack frame = edge received, not carrier receipt |
| PLAYBACK_CONFIRMED | **not supported — BLOCKED claim** | **not supported — BLOCKED claim** | not supported |

Gate opening therefore means "transport accepted/drained disclosure audio", **never** "caller heard it". Live audibility remains `NOT_VERIFIABLE_OFFLINE` (C-004 unchanged).

## 5. ElevenLabs final-frame behavior

- `audio` present: yield chunk with provider `isFinal` (unchanged).
- `audio` absent/empty + `isFinal: true`: yield empty chunk `is_final=True` (finality independent of payload).
- Stream ends on final; provider timeout/close errors raise (distinguishable from completion).
- Session still requires `emitted_audio_bytes > 0` and `saw_final_chunk` and delivered bytes > 0, so empty-only disclosure fails closed.

## 6. Consent-gate producer architecture

- **Minting (pre-existing):** `record_and_mint_edge_authorization` stores a one-time nonce in the repo, then returns an HMAC token (≤120s TTL) bound to tenant/carrier/call/generation/edge_session/worker. Orchestrator takeover mints carrier + worker tokens.
- **Producer (new):** `EdgeInternalWorkerClient` connects to `/edge/v1/internal/stream` with `Authorization: Bearer <fresh token>` + `X-Nexus-Worker-Id`; `send_control()` matches the runner's `edge_control_sender` shape. `sync_edge_consent_gate()` builds the payload (tenant/carrier/call/edge_session/generation/monotonic seq from the runner) and sends it over this authenticated channel only.
- **Receiver:** handshake verifies token HMAC/expiry, worker-header binding, DB session validity, reservation ownership+generation+takeover state, and consumes the nonce once. Per-frame: msg-type allowlist, size caps, edge_session + generation match, echoed tenant/carrier/call match, monotonic seq per handle.
- **Replay across reconnect:** `outbound_last_seq` is **not** reset on disconnect/reconnect of the same handle (verified: seq 1 accepted, reconnect, seq 1 rejected, seq 2 accepted). A recreated handle (new edge session/generation via takeover) starts at zero only as a new authenticated context; sequence continuity across handle recreation would need durable trusted state — **documented limitation, not implemented**.
- External callers/carrier messages have no path to grant consent: carrier media frames cannot set `disclosure_satisfied`/`recording_consent_granted`; only an `apply_consent_gate_message` from the authenticated internal socket can, with strict bool validation failing closed.

## 7. Queue / WebSocket lifecycle changes

- Occupancy: second internal socket for a live handle rejected `DUPLICATE_INTERNAL_WORKER_SOCKET` under lock (pre-existing, now tested).
- Drain serialization: single `inbound_drain_lock` for carrier-loop drain, internal initial drain, and consent application.
- Frame size: see §2 EDGE-CG-04.
- Revocation/disconnect: queue cleared + consent flags reset + `revoked` set (carrier finally, internal finally, and now `revoke_and_close_session`).
- Reconnection: consent flags reset on internal disconnect; seq preserved; fresh one-time token required per connect (client `token_provider`).

## 8. PostgreSQL row-factory compatibility (REV-B-01)

- `_scratch_marker_value_from_row`: Mapping → `.get("marker_value")`; tuple/list → `[0]`; anything else/missing → `None` → mismatch error (fail-closed).
- Async helper moved to module level in `tests/conftest.py` (was nested in the session fixture) so it is directly testable; sync helper in `db_config.py` aligned.
- Tests use fake connections only; no DB contacted. Other REV-B findings (pool callable conninfo, thread skip, custom connection_class, poc conftest scope) documented in D.6.2 and **not** expanded/confirmed here.

## 9. Exact files changed (D.6.3 session)

Production:
- `poc/voice-agent/src/core/livekit_agent.py` — single-transport fail-closed `_deliver_tts_chunk`, flush fail-closed, `connect_and_start` ordering.
- `poc/voice-agent/src/core/session.py` — sink-`False` rejection; PRODUCTION requires transport sink.
- `poc/voice-agent/src/telephony/media_runtime.py` — `enqueue_agent_audio` returns bool; consent payload binding fields; missing `json`/`base64` imports.
- `poc/voice-agent/src/telephony/edge_worker_client.py` — **new** authenticated producer client.
- `poc/voice-agent/src/telephony/carrier_edge.py` — revoke queue/flag cleanup; control-frame size cap; frame binding checks; consent-apply under drain lock; seq-monotonic comment.
- `poc/voice-agent/src/core/db_config.py` — Mapping-safe marker extraction.

Tests (new): `poc/voice-agent/tests/test_d63_disclosure_delivery.py` (19), `poc/voice-agent/tests/test_d63_carrier_edge_internal.py` (4); additions to `tests/test_root_pg_fixture_isolation.py` (3).
Tests (harness alignment only, assertions preserved): `test_worker_interrupt_handler.py` + `test_livekit_audio_frame_and_deepgram_config.py` (fake AudioSource where harness bypassed transport init), `test_p04_telephony_webhooks_and_sessions.py` (drain pre-start disclosure frames before start ack), `test_phase3b21_remediation.py` + `test_phase3b24_lease_loss_remediation.py` (consent-granted healthy-media setup), `test_phase3b25_egress_fencing.py` (startup lease window, blocking only post-start, disclosure-baseline counters), `test_step2g_e2e_voice_cost_audit.py` (TLS DB/Redis env for production-validation), `test_voice_security_durable.py` (RLS live-PG test marked `integration`).
Docs: `CLAUDE.md` (new, defers to GEMINI/constitution), `REMAINING_WORK.md` (new), this report.

## 10. Tests and exact results

| # | Command (cwd) | Exit | Result |
|---|---|---|---|
| 1 | `.venv/bin/pytest -q tests/test_d63_disclosure_delivery.py tests/test_d63_edge_gap1_wiring.py tests/test_d63_carrier_edge_internal.py tests/test_phone_disclosure_and_speak_auth.py tests/test_worker_interrupt_handler.py` (poc/voice-agent) | 0 | **72 passed** (incl. empty-final-chunk no-op, EDGE-GAP-1 wiring, security-review fixes, and M-2 carrier STT gate regressions) |
| 2 | `.venv/bin/pytest -q tests/test_livekit_browser_voice.py tests/test_phase2a_livekit_runtime.py` + suite 1 files (poc/voice-agent) | 0 | **74 passed** |
| 3 | `poc/voice-agent/.venv/bin/pytest -q tests/test_root_pg_fixture_isolation.py` (repo root) | 0 | **13 passed** (no DB) |
| 4 | `.venv/bin/pytest -q -m "not integration" --ignore=tests/test_live_sfu_integration.py -rs` (poc/voice-agent) | 0 | **383 passed, 34 skipped** (346 baseline + 37 new D.6.3/EDGE-GAP-1/review-fix tests; verified on 3.14 and uv-managed 3.12.14; skips = scratch-DB prerequisites) |
| 5 | `poc/voice-agent/.venv/bin/pytest -q tests -m "not integration" -rs` (repo root) | 0 | **364 passed, 168 skipped, 88 deselected, 0 errors in 25.81s** — fully green after ROOT-2/3/4/5/6 continuation fixes (interim runs: 360/4/13 errors, then 362/2/0, then 363/1/0) |
| 6 | `gitleaks detect --no-git --source=<file> --redact --no-banner` per changed file | — | **Clean** on all D.6.3 source/new-test files. Legacy test files (`test_p04_...`, `test_phase3b21...`, `test_phase3b24...`, `test_step2g...`, `test_voice_security_durable.py`) report the same `generic-api-key` fake-secret findings present at HEAD (verified identical count at HEAD for test_p04: 4); no new findings introduced. |

Mocked transport tests prove local dispatch/failure/gate behavior only — **not** live SFU/PSTN delivery or audibility.

## 11. Unresolved decisions (unchanged)

- **F-02 (LiveKit STT vs recording consent):** preserved exactly; no behavior change. Transient STT post-disclosure on LiveKit path vs fail-closed carrier path remains a product/compliance decision.
- **F-06 (live carrier consent collection):** no DTMF/verbal flow invented; carrier capture stays fail-closed while consent is PENDING. A working producer does not mean caller consent was obtained.

## 12. Remaining root-suite failures (pre-existing, outside D.6.3 scope)

Final root run (§10.5): **0 failed, 0 errors.** Continuation resolutions after the first draft:

- `test_30_protected_file_hashes_unchanged` — hash pins refreshed to current values per maintainer instruction (2026-12-11; 9 files initially, +2 more after security-review fixes). Maintainer/reviewer should confirm this baseline at independent review. Note: client-observed barge-in tests (`test_3c4a_scenario_c...`, `test_06_client_observed...`) are timing-flaky under full-suite load — passed in isolation (×2) and on final full run.

Resolved during continuation (same session, after first report draft):

- `test_part4_cartesia_barge_in_ambiguous_and_concurrent_budget` and `test_08_and_09_malformed_json_and_missing_alternatives_safe` — production fix: clean WS close (1000/1001) is stream EOF in both `cartesia_tts.py` (AMBIGUOUS credit finalize preserved; session still fails closed on missing final) and `deepgram_stt.py` (no `_last_error` on clean close; abnormal closes still surface); fakes updated to realistic clean-close frames. Abnormal-close propagation still verified by poc `test_phase_b2_speech_ws_hardening.py`.
- 13 setup ERRORs (`test_fallback_safety.py`, `test_tool_execution_safety.py`) + 1 (`test_tenant_isolation_postgres.py`) — fixtures now skip cleanly when the runtime DB URL is unconfigured/unreachable (BLOCKED prerequisite), instead of raising in setup.
- `test_04_central_credential_preflight...` — `resolve_llm_transport_mode` only recognized `GuardedOpenRouterAdapter` under its old shim module path; after the consolidation move to `src.core.openrouter_accounting` it falsely resolved INJECTED. Resolver now accepts both module paths (injected-transport attributes still force INJECTED).

## 13. Live acceptance still NOT_RUN / BLOCKED

LiveKit real-audio SFU, live Twilio/Exotel PSTN, paid provider calls, PostgreSQL 16 scratch/staging (incl. RLS/pgvector), Redis, OCI KMS, OIDC: **NOT_RUN** (require authorized infrastructure; missing-service results would be BLOCKED, never PASS). Remote playback/caller audibility: **NOT_VERIFIABLE_OFFLINE**. Independent security review: **BLOCKED** (unassigned). CodeRabbit review: **NOT_RUN** (`coderabbit` CLI not installed in this environment; extension availability unverified — not claimed as passed). Python 3.12: **DONE** — uv-managed CPython 3.12.14 venv (`/tmp/nexus312`, outside repo): PoC baseline 381 passed / 34 skipped and root suite 364 passed / 0 failed, both exit 0. Frontend HTTP serving: verified live on 127.0.0.1 (all pages/assets 200, CDN 200; server stopped); visual rendering NOT_RUN (no browser tool).

## 14. Limitations & blockers

- EDGE-GAP-1: deployment wiring implemented offline (control-plane token endpoint, handler adapter, single client sequencer, in-process seq floor) and verified against fakes/TestClient; live edge deployment (orchestrator invocation by a worker-claim flow + live acceptance) NOT_RUN. Durable cross-restart seq persistence deferred (needs schema decision).
- Seq continuity across handle recreation needs durable trusted state (not implemented; fail-closed today).
- Carrier flush `outbound_dropped_frames`/`_outbound_send_failed` are cumulative-lifetime counters: any prior drop/failure makes later disclosure flushes fail closed (safe, but sticky).
- `sync_edge_consent_gate` emits on demand (initial sync at carrier startup); consent *changes* after startup require the caller to invoke it again — no automatic session-event hook exists.

## 15. Final decision

- **D.6.3 local implementation + offline validation: complete** (focused suites, 369-test baseline, PG-isolation suite, Gitleaks all green as recorded; root-suite residual failures are pre-existing and itemized in §12).
- **Release posture: NOT READY** — pending independent security review, F-02/F-06 compliance decisions, EDGE-GAP-1 deployment wiring, and all live acceptance gates. No commits, pushes, staging/production access, or compliance claims made.

## 16. Final working-tree note

Uncommitted changes remain in place (no commit per boundaries). A temporary detached worktree at `/tmp/nexus-head-check` was used for a read-only HEAD comparison and could not be removed by the agent (permission classifier); remove with `git worktree remove /tmp/nexus-head-check`.

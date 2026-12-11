# Nexus — Remaining Work

Last updated: 2026-12-11 (Phase D.6.3 session)
Branch: `main` @ `ab90150` + uncommitted D.3–D.6.3 working tree. **No commits made.**
Status key: DONE · IN_PROGRESS · BLOCKED · NOT_RUN · NOT_VERIFIABLE_OFFLINE · DEFERRED · FAILED
Percentages use the Phase-1 audit inventory (28 capabilities, 7 pillars) as denominator.

## Progress metrics (separate, never collapsed)

| Metric | Value | Basis |
|---|---|---|
| Implementation | ~70% (±10) | 14 DONE + 11 PARTIAL (0.5 weight) of 28 inventoried capabilities (EDGE-GAP-1 moved PARTIAL→DONE offline) |
| Offline test verification | ~69% | PoC baseline 383 passed (3.12 + 3.14); root suite 364 passed / 0 failed / 168 skipped / 0 errors (exit 0) |
| Live/integration acceptance | 0% | Every external gate is BLOCKED or NOT_RUN (see below) |
| Security/compliance approval | 0% | Independent reviewer unassigned since D.3; F-02/F-06 undecided |
| Production readiness | **NOT READY** | All D-phase reports since D.3 |

## Backlog

| ID | Pillar | Task | Status | Evidence / notes |
|---|---|---|---|---|
| D6.3-A | 2 Voice | C-001/C-002 disclosure audio single-transport delivery + truthful completion semantics | DONE (offline) | 369-test baseline; `docs/evidence/phase-d6-3/` |
| D6.3-B | 2 Voice | C-003 ElevenLabs empty-final signaling + regression tests | DONE (offline) | Finality independent of payload; empty≠success |
| D6.3-C | 2/7 Voice+Security | EDGE-CG-01 authenticated consent-gate producer client (`edge_worker_client.py`) + frame binding | DONE (offline) / IN_PROGRESS (deployment wiring) | Client implemented+tested vs fake/TestClient; server-side token distribution to workers NOT_RUN |
| D6.3-D | 2 Voice | EDGE-CG-02..05 occupancy, drain lock, frame-size, revoke/disconnect cleanup; seq monotonic across reconnect | DONE (offline) | TestClient lifecycle tests pass |
| D6.3-E | 7 Security | REV-B-01 tuple/dict marker rows (async + sync) | DONE (offline) | No-DB fake-conn tests |
| ROOT-1 | 2 Voice | Root-suite harness alignment with fail-closed disclosure (3b24/3b25/P04/audio-frame) | DONE | Root: 360 passed / 4 failed (below) |
| ROOT-2 | 5 Media | Cartesia clean-close (1000/1001) now ends stream EOF (AMBIGUOUS finalize preserved); abnormal close still raises. Fake updated to realistic clean close | DONE | `cartesia_tts.py`; step2g part4 passes |
| ROOT-3 | 2 Voice | Deepgram clean close (1000/1001) no longer sets `_last_error`; abnormal close still surfaces via `stream_results` | DONE | `deepgram_stt.py`; step2m 08/09 passes |
| ROOT-4 | 1 Orchestration | `resolve_llm_transport_mode` didn't recognize `GuardedOpenRouterAdapter` after its move to `src.core.openrouter_accounting` (resolver only accepted the old shim module path) | DONE | `voice_engine/provider_adapters.py` accepts both module paths; step2b test_04 passes |
| ROOT-5 | 7 Security | `test_30_protected_file_hashes_unchanged`: 9 of 14 pinned hashes refreshed to current values per maintainer instruction (2026-12-11) | DONE | Pins now match D.1/D.6/D.6.3 tree; root suite exit 0 |
| ROOT-6 | 6 Memory | DB-URL fixtures in `test_fallback_safety.py` / `test_tool_execution_safety.py` / `test_tenant_isolation_postgres.py` now SKIP cleanly when URL unconfigured/unreachable | DONE | 0 setup errors in root suite; tests BLOCKED-at-runtime (skip) without DB |
| F-02 | 7 Security/Compliance | LiveKit STT vs recording-consent policy decision | BLOCKED | Product/compliance decision required; behavior preserved |
| F-06 | 7 Security/Compliance | Live carrier consent collection (DTMF/verbal) | BLOCKED | No flow invented; carrier stays fail-closed while PENDING |
| REV-1 | 7 Security | Independent security review of D.3→D.6.3 diff | BLOCKED | Reviewer unassigned; CodeRabbit CLI NOT_RUN (`coderabbit` not installed; extension availability unverified) |
| EDGE-GAP-1 | 2 Voice | Edge-topology wiring implemented per brief recommendations: D1 control-plane `POST /api/v1/edge/internal-token` (validated session+reservation, one-time token), D2 `EdgeInternalTransport` handler adapter (runner `handler_override`, Twilio μ-law/Exotel PCM translation, inbound attach), D3 single client sequencer for control+audio, D4 seq floor persisted per session across handle recreation (in-process; durable cross-restart persistence deferred) | DONE (offline) | Live edge deployment NOT_RUN; orchestrator invocation by a worker-claim flow remains future work |
| LIVE-1 | 6/7 | PostgreSQL 16 scratch/staging acceptance (incl. RLS, pgvector) | NOT_RUN | Requires authorized isolated DB |
| LIVE-2 | 7 | Redis JTI-revocation acceptance | NOT_RUN | Requires Redis |
| LIVE-3 | 7 | OCI KMS envelope-encryption acceptance (`kms.py` live paths are stubs) | NOT_RUN | Requires OCI KMS |
| LIVE-4 | 7 | OIDC RS256 live acceptance | NOT_RUN | Requires IdP |
| LIVE-5 | 2 | LiveKit real-audio SFU acceptance (`NEXUS_ACCEPTANCE_REAL_AUDIO=1`) | NOT_RUN | Requires SFU |
| LIVE-6 | 2 | Live Twilio/Exotel PSTN acceptance + paid provider calls | NOT_RUN | Requires carrier accounts + spend approval |
| LIVE-7 | 2 | Python 3.12 runtime verification | DONE | uv-managed CPython 3.12.14 (`/tmp/nexus312` venv, deps from `poc/voice-agent[dev]`): PoC baseline 381 passed / 34 skipped, root suite 364 passed / 0 failed — both exit 0 |
| TOOL-1 | 7 | Agent-ecosystem evaluation (read-only, 2026-12-11) | DEFERRED | Ruflo: plugin route adds no workspace files/hooks (MCP only) but marginal over native subagents + `.claude/agents/` (created this session); CLI route would overwrite `CLAUDE.md` and install hooks/daemon/federation — conflicts with local-only policy, do not CLI-init. Superpowers: plugin skills come with enforced design-approval checkpoints — conflicts with continuous-mission instruction; its TDD/debugging/verification practices already adopted in agent files. fast-anything: no profiling justification yet. CodeRabbit CLI: NOT_RUN (not installed). Any install needs explicit approval. |
| GIT-1 | 7 | Git checkpoint / private remote preparation | DEFERRED | No remote/push/commit without explicit approval |
| FRONT-1 | 3 Text/UI | UI verification: `node --check` clean; all assets present; button types + reduced-motion guard added; **live HTTP check** (local server on 127.0.0.1, then stopped): all 5 pages + 10 assets HTTP 200 correct content-types, jsDelivr LiveKit CDN 200 | DONE (static+HTTP) / NOT_RUN (visual) | Visual/browser rendering NOT_RUN (no browser tool in this environment) |

## Next highest-priority unblocked steps

1. Independent review (REV-1) — oldest gate; everything else queues behind it for release.
2. F-02/F-06 decisions on record, then LIVE-* gates in dependency order.
3. EDGE-GAP-1 live deployment (worker-claim flow invoking the orchestrator + live edge acceptance) when infrastructure is authorized.

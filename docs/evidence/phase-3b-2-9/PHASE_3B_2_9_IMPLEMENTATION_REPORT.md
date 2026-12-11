# Nexus Agent Platform — Phase 3B.2.9 Implementation Report

**Scope:** Local Carrier Edge Hardening (Findings 1, 2, and 4 from Phase 3B.2.8 audit)  
**Deployment Gate:** **Staging: NO-GO** | **Production: NO-GO**  
**Phase 3B.2.8 Baseline:** Preserved untouched (`nexus-phase-3b-2-8-remediation-bundle.zip` SHA-256 `6896748542ad178688b1807b6a5d177f28232884a3206c3105c3ce1fbcfba200`).

---

## 1. Summary of Remediations Implemented

1. **Finding 1 — Atomic Carrier Egress & Revocation ([carrier_edge.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/telephony/carrier_edge.py#L69-L395), [#L912-L1025](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/telephony/carrier_edge.py#L912-L1025)):**
   - Replaced untracked fire-and-forget `loop.create_task(...)` outbound carrier sends with `CarrierEgressGate`.
   - Defined explicit egress lifecycle states `EdgeEgressState`: `ACTIVE -> REVOKING -> SENDS_DRAINED -> SOCKET_CLOSED -> REVOKED`, plus structured `EdgeRevocationReport`.
   - `CarrierEgressGate.send_text()` and `schedule_tracked_send()` synchronize admission checks and in-flight task registration (`self._in_flight`, `self._in_flight_meta`) under `self._sync_lock` (and `self._admission_lock` for async sends). Once state leaves `ACTIVE`, new sends reject before dispatch without creating tasks (`rejected_before_dispatch=True`).
   - `CarrierEgressGate.revoke_and_drain()` transitions `ACTIVE -> REVOKING`, serializes concurrent revocations via `self._close_lock`, awaits admitted in-flight tasks via `asyncio.wait(..., timeout=eff_drain_timeout)`, records exceptions/timeouts rather than discarding them (`clean_drain=False`, `drain_timed_out`, `drain_errors`), marks gate-cancelled tasks cleanly so external caller `.cancel()` still propagates `asyncio.CancelledError`, and invokes `close_fn()` only after the drain phase reaches `SENDS_DRAINED`.
   - Wired `CarrierMediaEdge` carrier WebSocket sends (`_tracked_carrier_send` in `_carrier_ws_endpoint`) and handler callbacks (including Twilio `clear` and Exotel `clear` frames) through `CarrierEgressGate`.

2. **Finding 2 — Carrier-Native WebSocket Authentication & State Machine ([carrier_edge.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/telephony/carrier_edge.py#L77-L83), [#L409-L820](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/telephony/carrier_edge.py#L409-L820), [#L1117-L1485](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/telephony/carrier_edge.py#L1117-L1485); [twilio_stream_handler.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/telephony/twilio_stream_handler.py#L134-L165); [exotel_stream_handler.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/telephony/exotel_stream_handler.py#L76-L93)):**
   - Implemented `CarrierAuthState`: `CONNECTED_UNAUTHENTICATED -> START_RECEIVED -> AUTHENTICATED -> MEDIA_ADMITTED` (or `REJECTED`) with configurable bounded `pre_auth_timeout_sec`.
   - Prohibited secret/capability delivery via query parameters (`?token=...`, `?auth=...`, etc. checked via `_FORBIDDEN_QUERY_SECRET_KEYS`) on both Twilio and Exotel edge endpoints and internal edge stream endpoints.
   - **Twilio edge handshake & stream binding:** Added `reconstruct_ws_external_url()` (honoring `X-Forwarded-Proto` / `X-Forwarded-Host` strictly when immediate TCP peer belongs to `TrustedProxyConfig`) and `validate_twilio_ws_handshake()` (`X-Twilio-Signature` via `twilio.request_validator.RequestValidator` when installed or repo's `TwilioRequestValidator`, failing closed before WebSocket accept). On the stream `start` frame, validates compact one-time `start.customParameters.nexus_cap` against `compute_carrier_binding_hash()` and `consume_edge_authorization()`.
   - **Exotel edge protocol & compact capability:** Kept WS upgrade compatible with Exotel's documented AgentStream/Voicebot flow (`connected` -> `start` -> `media`, without inventing custom upgrade headers/signatures), validating compact `< 256`-char (`ncap1` domain-separated HMAC-SHA256) `start.custom_parameters.nexus_cap`, one-time nonce consumption, `call_sid` / `account_sid` / `fencing_generation` / `edge_session_id` / `owner_worker_id` cryptographic binding hash, and strict duplicate-`start` / pre-`start`-event rejection.
   - **Stream handlers:** Updated `TwilioMediaStreamHandler._handle_start()` and `ExotelVoiceStreamHandler.handle_message()` to reject duplicate `start` frames with `"DUPLICATE_START_REJECTED"` and normalize `customParameters` / `custom_parameters`.

3. **Finding 4 — Disable Legacy Direct Worker WebSocket Routes ([server.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/web/server.py#L220-L355), [#L1475-L1485](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/web/server.py#L1475-L1485), [#L1819-L1827](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/web/server.py#L1819-L1827)):**
   - Added `_parse_strict_bool_flag()` and `resolve_legacy_worker_ws_policy()` with fail-closed semantics:
     - Default construction: `legacy_worker_ws_enabled=False` (`SAFE_DEFAULT_DISABLED`).
     - Strict mode (`strict_mode=True` or staging/production `NEXUS_ENV`): ALWAYS disabled (`STRICT_MODE_DISABLES_LEGACY_WS`).
     - Carrier edge enforced (`require_carrier_edge=True` or `NEXUS_REQUIRE_CARRIER_EDGE=true`): ALWAYS disabled (`CARRIER_EDGE_ENFORCED`).
     - Invalid, unrecognized, or contradictory env/args fail closed (`INVALID_*`, `CONTRADICTORY_LEGACY_WS_SETTING_FAIL_CLOSED`).
     - Legacy compatibility routes `/ws/streams/twilio/{call_sid}` and `/ws/streams/exotel/{call_sid}` mount only when `ctx.legacy_worker_ws_enabled` is `True` (explicit non-strict dev opt-in), and `_handle_carrier_media_ws()` enforces a defense-in-depth close guard (`code=1008`).

---

## 2. Changed & Added Files (Phase 3B.2.9)

| File | Role | Lines |
|---|---|---|
| [carrier_edge.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/telephony/carrier_edge.py) | `CarrierEgressGate`, compact `ncap1` capability helpers, Twilio WS handshake validator, carrier auth state machine, `CarrierMediaEdge` | 1902 |
| [server.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/web/server.py) | `resolve_legacy_worker_ws_policy()`, `ControlPlaneDependencies` policy flags, legacy `/ws/streams/...` route gating | 1914 |
| [twilio_stream_handler.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/telephony/twilio_stream_handler.py) | Duplicate `start` rejection (`DUPLICATE_START_REJECTED`) | 320 |
| [exotel_stream_handler.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/telephony/exotel_stream_handler.py) | Duplicate `start` rejection (`DUPLICATE_START_REJECTED`) & `custom_parameters` extraction | 191 |
| [test_phase3b28_hard_media_boundaries.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3b28_hard_media_boundaries.py) | Updated Twilio/Exotel edge simulator clients to authenticate via Twilio signature / `start` capability params | 1250 |
| [test_phase3b29_carrier_edge_hardening.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3b29_carrier_edge_hardening.py) | Phase 3B.2.9 hardening verification suite (Findings 1, 2, 4) | 655 |

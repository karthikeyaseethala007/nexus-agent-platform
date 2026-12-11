# Nexus Agent Platform — Phase 3B.2.9 Security Report

**Scope:** Local Carrier Edge Security Controls (Findings 1, 2, 4)  
**Qualification Boundary:** Local simulator tests only (`[SIMULATOR TEST — NOT LIVE CARRIER QUALIFICATION]`). Staging and Production remain **NO-GO**.

---

## 1. Authoritative Carrier Protocol Basis

Official documentation consulted during Phase 3B.2.9 design:
- **Twilio Media Streams:**
  - `https://www.twilio.com/docs/voice/media-streams`
  - `https://www.twilio.com/docs/voice/media-streams/websocket-messages`
  - `https://www.twilio.com/docs/usage/security`
  - **Protocol alignment:** Twilio connects via HTTPS/WSS with `X-Twilio-Signature` computed over the exact external `wss://` URL (and empty parameter dict `{}`) using the account Auth Token (`RequestValidator`). Individual JSON frames over the open socket are not HMAC-signed by Twilio; `<Parameter>` elements from `<Stream>` are delivered inside `start.customParameters` after `connected`. Note: `twilio` PyPI package is not installed in `.venv`, so `validate_twilio_ws_handshake()` falls back to the repository's verified `TwilioRequestValidator` ([twilio_validator.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/telephony/twilio_validator.py)).
- **Exotel AgentStream / Voicebot WebSocket:**
  - `https://developer.exotel.com/docs/agentstream/websocket-protocol`
  - `https://developer.exotel.com/docs/agentstream/connect-voice-ai`
  - `https://developer.exotel.com/docs/agentstream/wss-errors-monitoring`
  - **Protocol alignment:** Exotel connects to the `wss://` endpoint emitting `connected` -> `start` -> `media` (PCM16 little-endian Base64, 320B multiples) -> `dtmf` / `clear` / `stop`. No proprietary inbound WebSocket HTTP signature header is assumed (REST outbound `/v1/Accounts/{AccountSid}/Calls/connect` uses Basic Auth separately). Custom metadata arrives in `start.custom_parameters` (subject to 256-char guidance).

---

## 2. Carrier-Native Authentication State Machine

Implemented in `CarrierAuthState` and `_carrier_ws_endpoint` ([carrier_edge.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/telephony/carrier_edge.py#L77-L83), [#L1117-L1485](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/telephony/carrier_edge.py#L1117-L1485)):

1. **Pre-Accept Checks:**
   - Reject unknown carrier path parameter (`code=1008`, `UNSUPPORTED_CARRIER`).
   - Reject URL query-string secret/capability keys (`token`, `auth`, `access_token`, `sig`, `signature`, `cap`, `capability`, `secret`, `key`) via `_FORBIDDEN_QUERY_SECRET_KEYS` (`code=1008`, `QUERY_TOKEN_PROHIBITED`).
   - **Twilio only:** Resolve `auth_token` (or fail closed `code=1008`, `CARRIER_HANDSHAKE_REJECTED`), reconstruct public `wss://` URL only from `TrustedProxyConfig`-verified peers (`reconstruct_ws_external_url()`), and verify `X-Twilio-Signature` via `validate_twilio_ws_handshake()` before `websocket.accept()`.
2. **Post-Accept Pre-Auth Window (`CONNECTED_UNAUTHENTICATED` -> `START_RECEIVED`):**
   - Enforces total handshake deadline `pre_auth_timeout_sec` across pre-auth frames so silent/stalled sockets close (`code=1008`, `PRE_AUTH_TIMEOUT`).
   - Rejects any `media`, `dtmf`, or non-`connected`/`start` event arriving before `start` (`MEDIA_OR_EVENT_BEFORE_START_REJECTED`).
   - Rejects duplicate `connected` (`DUPLICATE_CONNECTED_REJECTED`) and `start` before `connected` (`START_BEFORE_CONNECTED_REJECTED`).
   - Rejects media payloads prior to `AUTHENTICATED`.
3. **One-Time Cryptographic Capability Verification (`START_RECEIVED` -> `AUTHENTICATED`):**
   - Extracts `customParameters.nexus_cap` (Twilio) or `custom_parameters.nexus_cap` (Exotel).
   - Verifies HMAC-SHA256 signature with domain separation (`b"ncap1." + body`), expiry (`exp > now`), and compact wire schema (`t`, `h`, `f`, `n`, `x`).
   - **PII-free compact wire token (< 200 chars):** Does not place `call_sid`, `account_sid`, `worker_id`, `edge_session_id`, or `stream_sid` in plaintext inside `nexus_cap`; binds all of them into `compute_carrier_binding_hash()` (`h`, 24-byte SHA-256 truncated base64url). Verified tokens measured under 256 chars (`assert len(cap) < 256`) for Exotel compatibility.
   - Verifies database `edge_rec` (`get_edge_session`, `validate_edge_session`), active matching reservation (`get_stream_reservation` matching `owner_worker_id`, `fencing_generation`, `state == "ACTIVE"`), envelope field consistency (`callSid`/`call_sid == path call_sid`, `accountSid`/`account_sid`, optional `streamSid`), `computed_hash == claims.binding_hash` using `hmac.compare_digest()`, and atomic one-time nonce consumption (`consume_edge_authorization()`).
   - Returns generic external close reason `CARRIER_SESSION_UNAUTHORIZED` on post-start auth failures to prevent tenant/call enumeration, while recording granular `EDGE_AUTH_REJECTED` audit events internally.
4. **Media Admission (`AUTHENTICATED` -> `MEDIA_ADMITTED`) & Revocation (`EdgeEgressState`):**
   - Duplicate `start` inside an authenticated stream is rejected with `DUPLICATE_START_REJECTED` and WebSocket close.
   - Internal worker connection (`/edge/v1/internal/stream`) enforces header-only bearer/custom-header auth (`extract_header_only_edge_token`) and rejects query secrets.

---

## 3. Atomic Egress Fencing Security Properties

`CarrierEgressGate` ensures outbound carrier WebSocket writes cannot race revocation:
- `EdgeEgressState` progresses monotonically: `ACTIVE -> REVOKING -> SENDS_DRAINED -> SOCKET_CLOSED -> REVOKED`.
- Admission and registration of every outbound task execute atomically under `self._sync_lock` and `self._admission_lock`.
- Once `revoke_and_drain()` transitions to `REVOKING`, zero new sends can be admitted (`rejected_before_dispatch=True`) and `close_fn()` cannot fire until in-flight admitted sends either complete cleanly or hit bounded `drain_timeout_sec` (`clean_drain=False`, `drain_timed_out=True`).

---

## 4. Legacy Direct Worker WebSocket Fail-Closed Controls

Implemented via `resolve_legacy_worker_ws_policy()` in [server.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/web/server.py#L231-L280):
- Default construction, `strict_mode=True`, staging/prod `NEXUS_ENV`, `require_carrier_edge=True`, `NEXUS_REQUIRE_CARRIER_EDGE=true`, malformed booleans (e.g. `"yes"`, `"1"`), and contradictory flags (`enable_legacy_worker_ws=True` with `NEXUS_ENABLE_LEGACY_WORKER_WS=false`) all resolve `legacy_worker_ws_enabled = False` and do not mount `/ws/streams/twilio/{call_sid}` or `/ws/streams/exotel/{call_sid}`.
- Even if reached defensively, `_handle_carrier_media_ws()` immediately closes with `code=1008` when `ctx.legacy_worker_ws_enabled` is `False`.

---

## 5. Log & Secret Hygiene

Secret/token scan across `/Users/karthikeya.s/.gemini/antigravity/brain/466315c7-28d4-478b-a18e-b1e8bbd86067/phase_3b_2_9/` reported `NO_LOG_SECRETS_FOUND` (`nexus_cap=`, query tokens, private keys, API keys, and `X-Twilio-Signature` absent from SFU/test logs).

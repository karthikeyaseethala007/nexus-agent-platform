# Nexus Agent Platform — Phase 3B.2.9.1 Security Report

**Scope:** Inbound Carrier-to-Edge Binding, Replay & Failure Reconciliation, Carrier Protocol Fidelity  
**Qualification Boundary:** Local simulators and isolated PostgreSQL/LiveKit only (`[SIMULATOR TEST — NOT LIVE CARRIER QUALIFICATION]`). Staging and Production remain **NO-GO**.

---

## 1. Official Carrier Documentation Verification

### Twilio Media Streams (Implemented & Fixed Locally)
- Sources consulted:
  - `https://www.twilio.com/docs/voice/media-streams`
  - `https://www.twilio.com/docs/voice/twiml/stream`
  - `https://www.twilio.com/docs/voice/media-streams/websocket-messages`
  - `https://www.twilio.com/docs/usage/security`
- **Alignment:** Twilio `<Connect><Stream url="wss://...">` does not support query-string parameters on `url` and documents nested `<Parameter name="..." value="..."/>` elements (combined `name` + `value` length `< 500` chars). Twilio strips `<Parameter>` off the WebSocket URL and transmits them inside the WS `start` JSON event (`start.customParameters`), while signing the HTTP/WSS upgrade with `X-Twilio-Signature` computed over the exact external `wss://` URL and `{}` parameters.
- `TwilioAdapter.generate_inbound_response()` XML-escapes all attributes (`quoteattr`/`escape`), rejects query-string tokens or any query string alongside `custom_parameters`, omits phone PII (`From`/`To`), and injects `nexus_cap` (~160 chars `< 500` limit).

### Exotel AgentStream (Documented Limitation — Fail-Closed Guard Implemented)
- Sources consulted:
  - `https://developer.exotel.com/docs/agentstream/websocket-protocol`
  - `https://developer.exotel.com/docs/agentstream/connect-voice-ai`
  - `https://developer.exotel.com/docs/agentstream/wss-errors-monitoring`
- **Verified Limitation:** Exotel's documented Voicebot dynamic HTTP webhook returns JSON `{"url": "wss://..."}`, and Exotel AgentStream populates `start.custom_parameters` **solely from query parameters appended to the `wss://` URL** (or App Bazaar static dashboard query params, up to 3 params / `<= 256` chars) — which are transmitted on the WebSocket handshake URL itself. Exotel does not document a non-query `<Parameter>` element or a non-query `"custom_parameters"` field in the dynamic HTTP response, nor custom upgrade HMAC headers.
- **Fail-Closed Enforcement:** In compliance with Phase 3B.2.9.1 §2 and §6 ("Avoid query-string capabilities" and "Do not invent an undocumented request field"), `ExotelAdapter.generate_inbound_response()` refuses `nexus_cap`/`custom_parameters` or query-string tokens (`UnsupportedExotelCapabilityTransportError`), and `_handle_exotel_voice` fails closed (`501 ERR_EXOTEL_QUERYLESS_CAPABILITY_UNSUPPORTED`) without emitting legacy routes, query capabilities, or dangling DB authorizations. Exotel's `CarrierMediaEdge` WebSocket state machine (`/edge/v1/carrier/exotel/{call_sid}`) remains verified in simulator tests should a future Exotel-native non-query mechanism or mutually authenticated/IP-allowlisted edge design be approved.

---

## 2. Durable Capability Security Properties (§4, §7)

- **Atomic Binding Fields:** Every `nexus_cap` (`ncap1` domain-separated HMAC-SHA256) cryptographically binds inside `compute_carrier_binding_hash()`:
  - `tenant_id`, `carrier`, `call_sid`, `account_sid`, `fencing_generation`, `edge_session_id`, `worker_id`, optional `expected_stream_sid`, and `session_id` (`reservation.reservation_id`), paired with 96-bit random `nonce` and configurable short expiry `exp` (`ttl_sec <= 120`, default `30.0s`).
- **Wire PII Minimization:** None of `call_sid`, `account_sid`, `worker_id`, `edge_session_id`, or `reservation_id` appear in plaintext inside `nexus_cap`.
- **Single-Use & Anti-Split-Brain Reconciliation:**
  - `record_edge_authorization` persists `(tenant_id, nonce, edge_session_id, carrier, call_sid, fencing_generation, worker_id, expires_at)` before returning the capability.
  - `consume_edge_authorization` atomically marks `consumed_at` in PostgreSQL/SQLite (`WHERE consumed_at IS NULL AND revoked_at IS NULL AND expires_at > now`); replays fail across restarted instances (`403` / `1008`).
  - `provision_inbound_carrier_edge_session()` atomically reconciles any DB failure, bounded timeout (`ERR_CAPABILITY_PROVISION_TIMEOUT`), or TwiML formatting error via `revoke_edge_authorizations` + `mark_edge_socket_closed` + `release_stream_reservation`, ensuring failed webhook requests leave zero usable authorizations or orphan reservations.
  - Reservation conflicts (`409 ERR_RESERVATION_CONFLICT`) and webhook replay rejections (`403`) ensure duplicate inbound webhook deliveries cannot mint multiple valid capabilities.
- **Non-Enumerating Error Behavior:** Twilio WS handshake rejection closes uniformly with `1008 CARRIER_HANDSHAKE_REJECTED` (no oracle between missing auth token and invalid signature), and post-start auth failures close uniformly with `1008 CARRIER_SESSION_UNAUTHORIZED`.
- **Legacy Route Gating:** `/ws/streams/twilio/{call_sid}` and `/ws/streams/exotel/{call_sid}` remain unmounted by default and cannot be enabled under `strict_mode=True` or `require_carrier_edge=True`. Even in explicit non-strict dev compat opt-in, `_handle_exotel_voice` no longer embeds `?token=` query strings in generated WebSocket URLs.

---

## 3. Log & Secret Hygiene

Secret/PII scan across `docs/evidence/phase-3b-2-9-1/` returned `NO_LOG_SECRETS_FOUND`, and `caplog` inspection in `test_3b291_twilio_inbound_webhook_to_edge_complete_flow_simulator` confirmed neither `nexus_cap`, `X-Twilio-Signature`, nor `TWILIO_AUTH_TOKEN` appeared in emitted logs.

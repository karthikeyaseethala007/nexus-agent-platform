# Nexus Agent Platform — Phase 3B.2.9.1 Implementation Report

**Parent Phase:** 3B.2.9  
**Objective:** Connect existing inbound carrier call setup to `CarrierMediaEdge` authentication, durable reservation/edge-session provisioning, and one-time capability consumption, and migrate the eight legacy WebSocket tests onto the secure edge ingress path.  
**Release Gate:** **Local implementation: CONDITIONAL GO** | **Staging: NO-GO** | **Production: NO-GO**  
**Preserved Baselines:**
- `nexus-phase-3b-2-8-remediation-bundle.zip`: `6896748542ad178688b1807b6a5d177f28232884a3206c3105c3ce1fbcfba200` (unchanged)
- `nexus-phase-3b-2-9-remediation-bundle.zip`: `100b3d62d2b7f46780aff17f67e75a9a2b0d87b11f91dd3809098561d2c2fc80` (unchanged)

---

## 1. Pre-Edit Call Lifecycle Diagram & Source Map (§3)

```
Carrier POST Webhook (/webhooks/{carrier}/voice)
   │
   ▼
[1] _parse_carrier_payload + _resolve_carrier_route        (server.py)
   │   Resolves tenant_id, account_sid, auth_token, agent_id
   ▼
[2] adapter.validate_incoming_webhook + VoiceSecurityValidator (twilio_adapter.py / exotel_adapter.py / security.py)
   │   Verifies HMAC signature BEFORE mutating webhook replay table (403 on fail/replay)
   ▼
[3] adapter.parse_inbound_call + res_repo.save_call_session  (server.py / persistence.py)
   │   Rejects missing/invalid CallSid (400); persists CallSessionInfo
   ▼
[4] Carrier Branch:
   ├── Twilio: provision_inbound_carrier_edge_session()      (carrier_edge.py)
   │      4a. acquire_stream_reservation(...) -> owner_id, fencing_generation, reservation_id (409 on active conflict)
   │      4b. acquire_edge_session(...)       -> edge_session_id bound to (owner_id, fencing_generation)
   │      4c. record_and_mint_carrier_capability(..., session_id=reservation_id) -> durable nonce + compact ncap1 token
   │      4d. On any error/timeout -> atomic rollback (revoke_edge_authorizations + mark_edge_socket_closed + release_stream_reservation)
   │      │
   │      ▼
   │   [5] adapter.generate_inbound_response(..., custom_parameters={"nexus_cap": ...}) (twilio_adapter.py)
   │      Emits XML-escaped TwiML <Connect><Stream url="wss://{edge_host}/edge/v1/carrier/twilio/{call_sid}">
   │      with nested <Parameter name="nexus_cap" value="..."/> (zero query tokens; rollback on build failure)
   │
   └── Exotel (Default/Strict/Edge Mode):
          Fails closed HTTP 501 ERR_EXOTEL_QUERYLESS_CAPABILITY_UNSUPPORTED (server.py / exotel_adapter.py)
          Reason: Documented AgentStream dynamic Voicebot HTTP response ({"url": "wss://..."}) populates
          `start.custom_parameters` solely from WS URL query parameters (prohibited for capabilities).
   │
   ▼ (Twilio Carrier WS Connection)
[6] CarrierMediaEdge._carrier_ws_endpoint                    (carrier_edge.py)
   ├── Rejects query-string tokens (_FORBIDDEN_QUERY_SECRET_KEYS)
   ├── Validates X-Twilio-Signature against reconstruct_ws_external_url() BEFORE accept (generic CARRIER_HANDSHAKE_REJECTED)
   ├── Accepts into CONNECTED_UNAUTHENTICATED with pre_auth_timeout_sec
   ├── connected -> start.customParameters.nexus_cap
   ├── Verifies ncap1 HMAC, expiry, DB edge_session + ACTIVE unexpired reservation, compute_carrier_binding_hash(..., session_id)
   ├── Atomically consumes one-time nonce via consume_edge_authorization()
   └── AUTHENTICATED -> MEDIA_ADMITTED (rejects pre-auth media & duplicate start)
```

---

## 2. Summary of Code Changes

| File | Summary of Phase 3B.2.9.1 Changes |
|---|---|
| [carrier_edge.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/telephony/carrier_edge.py) | Added `session_id` binding flag (`flags & 4`) in `CarrierCapabilityPayload` / `compute_carrier_binding_hash` / `mint_carrier_capability_token` / `record_and_mint_carrier_capability`; added `InboundProvisionError`, `InboundProvisionResult` (with idempotent `.rollback()`), and `provision_inbound_carrier_edge_session()`; hardened Twilio handshake close reason to generic `"CARRIER_HANDSHAKE_REJECTED"`; enforced `res_rec.lease_expires_at > time.time()` and `session_id` digest verification inside `_carrier_ws_endpoint`. |
| [twilio_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/telephony/twilio_adapter.py) | Updated `generate_inbound_response()` with XML attribute escaping (`_xml_attr`), `<Stream url>` query-string rejection (`custom_parameters` / forbidden query keys), `<Parameter>` 500-char boundary enforcement, and PII-free parameter support (`nexus_cap`). |
| [exotel_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/telephony/exotel_adapter.py) | Added `UnsupportedExotelCapabilityTransportError` failing closed when `nexus_cap`/`custom_parameters` or forbidden WS query tokens are passed to `generate_inbound_response()`, without inventing undocumented JSON response fields. |
| [server.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/web/server.py) | Added `carrier_edge_public_url`, `carrier_edge_auth_secret`, `carrier_edge_node_id`, `carrier_capability_ttl_sec`, `carrier_edge` to `ControlPlaneDependencies` and `bootstrap_control_plane_dependencies`; integrated `_handle_twilio_voice` with `provision_inbound_carrier_edge_session()` and `TwilioAdapter.generate_inbound_response(..., custom_parameters={"nexus_cap": ...})` + TwiML failure rollback; updated `_handle_exotel_voice` to fail closed `501 ERR_EXOTEL_QUERYLESS_CAPABILITY_UNSUPPORTED` outside explicit dev compat opt-in and removed `?token=` URL generation even in compat mode. |
| [test_phase3b29_1_inbound_edge_integration.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3b29_1_inbound_edge_integration.py) | Added complete-flow Twilio simulator tests, Exotel protocol-limitation fail-closed tests, cross-carrier/tenant/call/generation/revoked isolation tests, and duplicate webhook / mid-flight failure / timeout / reservation-loss tests. |
| [test_p04_telephony_webhooks_and_sessions.py](file:///Users/karthikeya.s/Documents/agent/tests/test_p04_telephony_webhooks_and_sessions.py), [test_phase3b22_remediation.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3b22_remediation.py), [test_phase3b23_remediation.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3b23_remediation.py), [test_phase3b24_lease_loss_remediation.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3b24_lease_loss_remediation.py), [test_phase3b26_live_sfu_and_distributed_fencing.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3b26_live_sfu_and_distributed_fencing.py), [test_phase3b27_sfu_eviction_fencing.py](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3b27_sfu_eviction_fencing.py) | Migrated all 8 legacy `/ws/streams/...` tests to the `CarrierMediaEdge` ingress path + capability consumption (preserving strict-mode enforcement checks, keeping P0.2 worker-factory dev compat explicitly opt-in `require_carrier_edge=False, enable_legacy_worker_ws=True`, and keeping `/ws/streams/...` unmounted by default). |

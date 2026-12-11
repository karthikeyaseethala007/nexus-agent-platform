# Nexus Agent Platform — Phase 3B.2.9.1 Open Findings & Gate Register

**Deployment Gate Decision:**
- **Phase 3B.2.9.1 Local Implementation:** **CONDITIONAL GO** (Twilio inbound-to-edge integration, durable capability provisioning/rollback, and legacy test migration complete and passing locally; Exotel dynamic inbound fails closed cleanly due to verified carrier protocol limitation)
- **Staging:** **NO-GO**
- **Production:** **NO-GO**

---

## 1. Phase 3B.2.9.1 Area Status

| Area | Status | Details |
|---|---|---|
| **Twilio Inbound Integration** | **FIXED** (Local Simulator) | `/webhooks/twilio/voice` provisions durable call session + stream reservation + edge session + one-time `nexus_cap` and emits XML-escaped `<Connect><Stream url="wss://.../edge/v1/carrier/twilio/{call_sid}"><Parameter name="nexus_cap" value="..."/></Stream></Connect>` verified end-to-end against `CarrierMediaEdge`. |
| **Exotel Inbound Integration** | **PARTIAL (Protocol-Blocked at Inbound Webhook; Fails Closed)** | **Exact Limitation:** Per official Exotel AgentStream documentation (`websocket-protocol`, `connect-voice-ai`), the dynamic Voicebot HTTP webhook returns `{"url": "wss://..."}` and Exotel populates `start.custom_parameters` **only** from query parameters on `"url"` (max 3 keys, `<= 256` chars), with no non-query `<Parameter>` mechanism or documented response body `custom_parameters` object and no custom upgrade HMAC signature. Placing `nexus_cap` in the WS URL query string is prohibited (§2, §6) and inventing an undocumented JSON key is prohibited (§6). `_handle_exotel_voice` therefore fails closed (`501 ERR_EXOTEL_QUERYLESS_CAPABILITY_UNSUPPORTED`) with zero dangling authorizations or legacy fallback. |
| **Durable Capability Lifecycle** | **FIXED** | `provision_inbound_carrier_edge_session()` enforces strict ordering (call session -> reservation -> edge session -> atomic capability record + `session_id` digest binding), bounded persistence timeout reconciliation, rollback on error/TwiML failure, duplicate/conflict rejection (`403`/`409`), and single-use PostgreSQL consumption across restarts. |
| **Legacy Test Migration** | **COMPLETE** | All 8 formerly failing tests in `tests/` (`test_p04`, `test_phase3b22`, `test_phase3b23` p01/p02/p03, `test_phase3b24`, `test_phase3b26`, `test_phase3b27`) migrated onto `CarrierMediaEdge` / explicit non-strict dev opt-in (`194/194 passed` in `tests/`), while legacy `/ws/streams/...` routes remain disabled by default and under `strict_mode=True`. |

---

## 2. Remaining Blockers Preventing Staging & Production GO

1. **Exotel Inbound Carrier Auth Strategy Decision (NEW / DOCUMENTED IN §6):**
   - Requires an explicit architecture/security sign-off before Exotel staging enablement: either IP allowlisting + mutual-TLS/trusted-network SIP/Voicebot origination without query capabilities, approved URI/Basic-Auth or short-lived single-use query-capability exception specifically for Exotel (updating Edge & §2 rules explicitly), or Exotel SIP Trunking (`generate_sip_trunking_response`) routed through a hardened SIP-to-Edge media gateway.
2. **Phase 3B.2.9 Open Finding 3 — Multi-Container / Independent-Node Network Isolation & Real Crash Fault Injection (OPEN):**
   - Docker is unavailable on this host (`docker: command not found`). Separate edge/worker/LiveKit/Postgres network namespaces and multi-node fault tests remain unverified.
3. **Phase 3B.2.9 Open Finding 5 — Staging Topology, KMS/Secret Distribution & Trusted Proxy Configuration (OPEN):**
   - Live staging KMS management of `carrier_edge_auth_secret` / `control_secret`, public `NEXUS_CARRIER_EDGE_PUBLIC_URL` ingress TLS termination, and trusted proxy CIDRs remain unconfigured/unverified.
4. **Live Carrier Qualification (OPEN — Prohibited in Local Phase):**
   - Neither live Twilio Media Streams calls (`<Connect><Stream><Parameter>`) nor live Exotel AgentStream calls have been placed; simulator tests use local `TestClient` / loopback `uvicorn` + `websockets` and repo `TwilioRequestValidator` (`twilio` PyPI package absent in `.venv`).
5. **External-Daemon Integration Test (`test_live_sfu_integration.py`):**
   - Requires externally pre-started `livekit-server` (`:7880`) and token server (`:8080`); excluded from standalone unit run (`tests/` covers self-spawning real LiveKit SFU v1.13.11 tests instead).

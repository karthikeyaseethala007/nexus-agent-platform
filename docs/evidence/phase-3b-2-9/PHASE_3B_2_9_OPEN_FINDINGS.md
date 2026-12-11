# Nexus Agent Platform — Phase 3B.2.9 Open Findings & Gate Register

**Deployment Decision:**
- **Staging:** **NO-GO**
- **Production:** **NO-GO**

---

## 1. Remediated Findings (Local Implementation & Simulator Verified)

| ID | Finding | Status | Local Evidence |
|---|---|---|---|
| **Finding 1** | Carrier WebSocket in-flight send / revocation race (`loop.create_task` untracked) | **Fixed Locally** | `CarrierEgressGate` (`ACTIVE -> REVOKING -> SENDS_DRAINED -> SOCKET_CLOSED -> REVOKED`) verified in `test_3b29_f1_*` & `test_phase3b28_hard_media_boundaries.py` |
| **Finding 2** | Non-carrier-native WebSocket authentication on `CarrierMediaEdge` | **Fixed Locally (Simulator Verified)** | Twilio (`X-Twilio-Signature` + trusted proxy `wss://` URL + `start.customParameters.nexus_cap`) & Exotel (`connected -> start.custom_parameters.nexus_cap`, `< 256` chars, `pre_auth_timeout_sec`), query secret rejection verified in `test_3b29_f2_*` |
| **Finding 4** | Legacy direct worker `/ws/streams/{carrier}/{call_sid}` routes remaining mounted | **Fixed Locally** | `resolve_legacy_worker_ws_policy()` fail-closed gating + route table & WS reject tests verified in `test_3b29_f4_legacy_worker_ws_gating` |

---

## 2. Remaining Open Findings (Blocking Staging & Production)

1. **Finding 3 — Real Multi-Container / Independent-Process Network Isolation & SIGKILL/Partition Validation (OPEN):**
   - Docker is unavailable on this local host (`docker: command not found`), and multi-process simulator/local-binary tests do not substitute for isolated container network namespaces, reverse-proxy TLS termination (`wss://` external hops), and independent multi-node failure/partition validation across separate carrier edge and LiveKit SFU hosts.
2. **Finding 5 — Deployment Topology, Secret/Key Management & Operational Runbooks in Live Staging (OPEN):**
   - Production-like edge deployment configuration, KMS/secret rotation integration for `edge_auth_secret` / `control_secret`, trusted proxy CIDR configuration in staging ingress, and end-to-end distributed alerting/runbooks remain outside local Phase 3B.2.9 scope.
3. **Live Carrier Interoperability Qualification (OPEN — Prohibited in Local Phase):**
   - Twilio Media Streams live webhook + `<Stream><Parameter name="nexus_cap" .../>` delivery, real TLS/proxy `X-Twilio-Signature` header matching across Twilio Edge POPs, and Exotel live AgentStream `connected` / `start.custom_parameters` delivery have **not** been tested against real carrier infrastructure (`[SIMULATOR TEST — NOT LIVE CARRIER QUALIFICATION]`).
4. **Pre-3B.2.9 Integration Test Migration (HOUSEKEEPING / NON-PRODUCTION):**
   - 8 existing root tests in `tests/` (`test_p04`, `test_phase3b22`, `test_phase3b23`, `test_phase3b24`, `test_phase3b26`, `test_phase3b27`) still instantiate `TestClient` against the intentionally disabled `/ws/streams/{carrier}/{call_sid}` direct worker route without migrating to `CarrierMediaEdge` or explicitly opting into dev compat (`enable_legacy_worker_ws=True` in non-strict dev tests).
5. **External-Daemon LiveKit Test & Optional `twilio` Package (ENVIRONMENT):**
   - `poc/voice-agent/tests/test_live_sfu_integration.py` requires pre-running local server/SFU daemons on `127.0.0.1:7880`/`8080`.
   - `twilio` Python package is absent in `.venv`, so Twilio signature checks currently exercise `TwilioRequestValidator` fallback rather than upstream `twilio.request_validator.RequestValidator`.

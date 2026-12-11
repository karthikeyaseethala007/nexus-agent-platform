# Nexus Agent Platform — Phase 3C.4A: Local SFU Configuration Report

**Date:** `2026-11-27`  
**Binary Used:** `poc/voice-agent/bin/livekit-server` (`livekit-server version 1.13.11`)

---

## 1. Isolation & Hardening Configuration (§4 & §8)

To stay completely isolated from the pre-existing host dev process (`PID 59620` on `--dev` / default `devkey`), `isolated_sfu_3c4a` in [`test_phase3c4a_local_sfu_qualification.py`](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c4a_local_sfu_qualification.py) launched a dedicated ephemeral `livekit-server` subprocess with:

| Control | Configured Setting | Security Verification |
| :--- | :--- | :--- |
| **Loopback-Only Bind** | `bind_addresses: ["127.0.0.1"]`, `rtc.use_external_ip: false` | Zero public network ingress |
| **Isolated Ports** | Dynamic ephemeral `http_port` + `rtc.tcp_port`, UDP `53100–53180` | Disjoint from pre-existing dev SFU (`7880`, `52000–52080`) |
| **Ephemeral Credentials** | `lk_3c4a_<12hex>` + `secrets.token_hex(24)` (48 chars) | Never reuses `devkey` or production credentials |
| **Disabled Room Auto-Create** | `room.auto_create: false` | Verified via raw SDK join against uncreated room returning `404 Not Found - requested room does not exist` |
| **Participant Token Policy** | `ttl = 60s`, `room_admin=False`, `room_create=False`, explicit `room=<opaque_room>` | Short-lived non-admin tokens; cannot create or hop rooms |

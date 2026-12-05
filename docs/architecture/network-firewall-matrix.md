# Nexus Agent Platform: Network & Firewall Matrix
## Network Perimeter, WireGuard Overlay, LiveKit Media Routing & Firewall Rules

- **Document ID:** `NEXUS-NET-001`
- **Phase:** 3A.2 (Architecture Corrections and Infrastructure Design Validation)
- **Status:** APPROVED TARGET DESIGN
- **Last Updated:** 2026-11-22
- **Related Documents:** `infrastructure-topology.md`, `threat-model.md`, `system-design.md`

---

## 1. Network Perimeter & Interconnect Architecture

The Nexus network perimeter is designed with a **Zero-Trust Network Architecture (ZTNA)**:
1. **Public Ingress:** All public HTTP, HTTPS, and WebSocket traffic terminates exclusively at **Caddy Edge Reverse Proxies** over ports `80` and `443` with automatic TLS 1.3 certificates.
2. **Private Inter-Node Mesh:** Host Node 1 (Control Plane) and Host Node 2 (Voice Media Node) communicate over a private, kernel-level **WireGuard VPN tunnel (`10.10.0.0/24`)**.
3. **Database & Cache Isolation:** PostgreSQL 16 and Redis 7 are strictly bound to loopback (`127.0.0.1`) and the internal WireGuard IP (`10.10.0.1`). They possess **zero public internet bindings**, and host firewalls drop any external connection attempts.
4. **Media Traffic Routing:** LiveKit WebRTC media streams bypass HTTP proxies for maximum throughput, utilizing authenticated UDP media ports directly terminated on Host Node 2.

```mermaid
flowchart TD
    subgraph PublicInternet ["Public Internet & External Services"]
        Users["Web & Browser Clients"]
        Carriers["Twilio / Exotel Telephony"]
        AI_APIs["Deepgram / Cartesia / Anthropic"]
    end

    subgraph Perimeter ["Edge Ingress Firewalls (UFW / Cloud Security Lists)"]
        FW_Control["Control Node Firewall\n(Allow TCP 80, 443, UDP 51820)"]
        FW_Media["Media Node Firewall\n(Allow TCP 80, 443, UDP 3478, UDP 50000-50020, UDP 51820)"]
    end

    subgraph PrivateMesh ["Internal Encrypted WireGuard Network (10.10.0.0/24)"]
        H1_Int["Control Node (10.10.0.1)"]
        H2_Int["Media Node (10.10.0.2)"]
    end

    Users -->|HTTPS / WSS (:443)| FW_Control
    Carriers -->|Webhooks (:443)| FW_Control
    Users -->|WebRTC Signaling (:443)| FW_Media
    Users -->|WebRTC UDP Media (:50000-50020)| FW_Media
    Carriers -->|WSS Audio Streams (:443)| FW_Media

    FW_Control --> H1_Int
    FW_Media --> H2_Int

    H1_Int <===>|WireGuard Mesh (UDP 51820)| H2_Int
    
    H2_Int -->|Outbound HTTPS (TCP 443)| AI_APIs
    H1_Int -->|Outbound HTTPS (TCP 443)| AI_APIs
```

---

## 2. Complete Network Access Matrix

The following matrix documents every authorized network path, port, protocol, source, destination, and architectural purpose across the platform:

| Rule ID | Direction | Protocol | Port / Range | Source | Destination | Service / Purpose |
| :---: | :---: | :---: | :---: | :--- | :--- | :--- |
| **ING-01** | Inbound | TCP | `80` | `0.0.0.0/0` (Any) | Host 1 & Host 2 Public IPs | HTTP plaintext redirect to HTTPS (ACME challenge validation) |
| **ING-02** | Inbound | TCP | `443` | `0.0.0.0/0` (Any) | Host 1 & Host 2 Public IPs | Caddy TLS 1.3 reverse proxy (REST API, WebSockets, Admin UI) |
| **ING-03** | Inbound | UDP | `50000–50020` | `0.0.0.0/0` (Any) | Host 2 Public IP (Media Node) | LiveKit WebRTC ICE / DTLS-SRTP media packet routing |
| **ING-04** | Inbound | UDP/TCP| `3478` | `0.0.0.0/0` (Any) | Host 2 Public IP (Media Node) | Coturn STUN / TURN server for WebRTC NAT traversal |
| **ING-05** | Inbound | TCP | `7880` | `127.0.0.1` | Host 2 Local SFU | Internal LiveKit signaling reverse-proxied from Caddy |
| **ING-06** | Inbound | UDP | `51820` | Host 2 Public IP | Host 1 Public IP | Encrypted WireGuard VPN tunnel ingress (Control Node) |
| **ING-07** | Inbound | UDP | `51820` | Host 1 Public IP | Host 2 Public IP | Encrypted WireGuard VPN tunnel ingress (Media Node) |
| **INT-01** | Internal | TCP | `5432` | `10.10.0.2` (Media Node) | `10.10.0.1` (Control Node) | PostgreSQL telephony session persistence & recipient locks |
| **INT-02** | Internal | TCP | `6379` | `10.10.0.2` (Media Node) | `10.10.0.1` (Control Node) | Redis transient cache, distributed locking & worker heartbeats |
| **INT-03** | Internal | TCP | `9100` | `10.10.0.1` (Control Node) | `10.10.0.2` (Media Node) | Prometheus node_exporter hardware metrics scraping |
| **EGR-01** | Outbound | TCP | `443` | Host 1 & Host 2 | Public Internet | Outbound HTTPS to Deepgram, Cartesia, Anthropic, Twilio APIs |
| **EGR-02** | Outbound | UDP | `123` | Host 1 & Host 2 | NTP Pool Servers | Network Time Protocol (NTP) clock synchronization |
| **EGR-03** | Outbound | UDP | `53` | Host 1 & Host 2 | Local / Upstream DNS | DNS name resolution (Cloudflare `1.1.1.1` / Quad9 `9.9.9.9`) |
| **BLK-01** | Drop | Any | Any | All Containers | `169.254.169.254` | **BLOCKED:** Cloud Instance Metadata Service (IMDS SSRF protection) |
| **BLK-02** | Drop | TCP | `5432, 6379` | `0.0.0.0/0` (Public) | Host 1 & Host 2 Public IPs | **BLOCKED:** Public access to PostgreSQL and Redis strictly forbidden |

---

## 3. Official LiveKit Port & Media Configuration

Based on official LiveKit documentation, the LiveKit SFU requires specific port configurations depending on whether it terminates TLS directly or sits behind a reverse proxy:

```yaml
# livekit.yaml configuration
port: 7880 # WebRTC signaling & HTTP API (bound to 127.0.0.1 behind Caddy)
rtc:
  tcp_port: 7881 # Fallback ICE over TCP (disabled in staging to conserve ports)
  port_range_start: 50000 # UDP WebRTC media start
  port_range_end: 50020 # UDP WebRTC media end (sized for staging concurrency)
  use_external_ip: true
turn:
  enabled: true
  domain: turn.nexusagent.io
  tls_port: 5349
  udp_port: 3478
  external_tls: true
```

### Critical Port Verification:
- **Signaling (TCP 7880):** Reverse-proxied via Caddy over `https://media.nexusagent.io`. External clients connect to port `443` via WebSocket; Caddy forwards to `127.0.0.1:7880`. Port `7880` is **never opened directly to the public internet**.
- **Media (UDP 50000–50020):** Opened directly in host firewall security lists. Sized to support up to 20 concurrent WebRTC/RTP audio streams in staging.
- **NAT / STUN (UDP 3478):** Required for clients behind symmetric NATs or restrictive enterprise firewalls to discover public reflexive transport addresses.

---

## 4. Internal Service Authentication & Token Security

Services communicating across nodes do not rely solely on IP whitelisting:
1. **WireGuard Encryption:** All inter-host traffic is authenticated and encrypted via ChaCha20-Poly1305 at the Linux kernel network layer.
2. **PostgreSQL Client Authentication (`pg_hba.conf`):**
   ```text
   # TYPE  DATABASE        USER            ADDRESS                 METHOD
   host    nexus_staging   nexus_user      10.10.0.2/32            scram-sha-256
   local   all             all                                     peer
   ```
   Unencrypted MD5 or plaintext passwords are completely disabled. All remote connections require **SCRAM-SHA-256**.
3. **Redis Authentication:** Protected by a high-entropy 64-character secret (`requirepass <REDIS_PASSWORD>`) and TLS over the WireGuard tunnel.
4. **Internal Service Task Tokens:** Control plane to worker dispatches include short-lived (60s TTL) Ed25519 signed JSON Web Tokens asserting `tenant_id`, `task_id`, and `authorized_tools`.

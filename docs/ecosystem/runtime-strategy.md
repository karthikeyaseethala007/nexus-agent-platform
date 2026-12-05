# Nexus Agent Platform: Runtime & Execution Infrastructure Strategy

## 1. Architectural Philosophy: Tiered Execution Boundaries

The **Nexus Agent Platform** is engineered to operate reliably on constrained cloud infrastructure (Oracle Cloud Always Free ARM64: 2 OCPU, 12 GB RAM) while supporting resource-intensive tasks including 3D rendering, video synthesis, browser automation, and computer vision.

To achieve this without compromising host stability or security, Nexus enforces a **Three-Tier Execution Architecture**.

```
+-----------------------------------------------------------------------------------+
|                        TIER A: CONTROL PLANE (ARM64 CLOUD)                        |
|                     2 OCPU / 12 GB RAM / Constrained Ceiling                      |
|                                                                                   |
|  [Caddy HTTPS] <---> [n8n Engine] <---> [Nexus Supervisor] <---> [PostgreSQL/Vec] |
|                             |                                                     |
|                 (Asynchronous Task Broker)                                        |
+-----------------------------+-----------------------------------------------------+
                              |
              +---------------+---------------+
              |                               |
              v                               v
+-----------------------------+ +---------------------------------------------------+
| TIER B: EPHEMERAL SANDBOX   | | TIER C: COMPUTE & GPU WORKER                      |
| (Short-Lived Micro-Tasks)   | | (Heavy Media & AI Rendering)                      |
|                             | |                                                   |
| - nexus-browser-runner      | | - Headless Blender Cycles / EEVEE-Next            |
| - Playwright MCP Container  | | - FFmpeg NVENC / ProRes Transcoder                |
| - nexus-voice-gateway       | | - Local Neural STT (faster-whisper / WhisperX)   |
|   (Pipecat / LiveKit Agents)| | - Local Neural TTS (Kokoro-82M / MeloTTS)         |
| - Python AST / Code Sandbox | | - Local Speech-to-Speech (Ultravox / Fixie)       |
| - SkillSpector Scanner      | | - WebGL Draco Bundle Optimizer                    |
|                             | |                                                   |
| Isolation: Docker / gVisor  | | Connection: mTLS WireGuard / WebSocket Daemon     |
| Egress: Filtered / Isolated | | Placement: Developer Workstation / Cloud GPU Node |
+-----------------------------+ +---------------------------------------------------+
```

---

## 2. Execution Tiers Specification

### 2.1 Tier A: Control Plane (Constrained Cloud)
- **Host Environment:** Ubuntu 24.04 LTS ARM64 (Oracle Cloud Ampere A1, 2 OCPU, 12 GB RAM).
- **Workloads:**
  - `caddy`: Reverse proxy, SSL termination, rate limiting.
  - `n8n`: Workflow orchestration, webhooks, human approval triggers.
  - `postgres` (with `pgvector`): Structured records, execution logs, semantic memory embeddings.
  - `nexus-supervisor`: Intent decomposition, capability registry matching, state machine tracking.
- **Strict Resource Boundaries:**
  - Total container CPU limits capped at 1.5 OCPU (preserving 0.5 OCPU OS headroom).
  - Total container RAM limits capped at 8.0 GB (preserving 4.0 GB OS and buffer cache headroom).
  - **Zero Heavy Compute Rule:** No video encoding (FFmpeg software transcode), 3D rendering, local neural speech-to-text/speech-to-speech, or local LLM/diffusion inference may ever run on Tier A. Any attempt by an agent to spawn a compute-intensive process on Tier A is intercepted by runtime quotas and terminated. Real-time telephony streams on Tier A are strictly limited to webhook reception, credential retrieval from the vault, and PostgreSQL state recording.

---

### 2.2 Tier B: Ephemeral Sandbox Containers & Streaming Gateways
- **Host Environment:** Dedicated container execution engine (Docker with gVisor / `runsc` runtime).
- **Workloads:**
  - Web scraping and browser automation (`nexus-browser-runner`, `playwright-mcp`).
  - Real-time voice streaming gateway (`nexus-voice-gateway` running Pipecat or LiveKit Agents bridging to cloud STT/TTS).
  - Untrusted code execution (Python data parsing, mathematical analysis).
  - Security static analysis (SkillSpector runs).
- **Isolation & Security Boundaries:**
  - **User Namespace:** Containers run exclusively as non-root user (`UID 10001:10001`).
  - **Filesystem Security:** Root filesystem mounted strictly read-only (`read_only: true`). Writable storage is limited to an ephemeral in-memory `tmpfs` mounted at `/tmp` (capped at 256 MB, non-executable `noexec,nosuid,nodev`).
  - **Linux Capabilities:** All Linux kernel capabilities dropped (`cap_drop: ALL`).
  - **Process Hardening:** `security_opt: ["no-new-privileges:true"]`, default Docker seccomp profile applied.
  - **Lifecycle:** Ephemeral by default. Sandboxes are spawned per-task and destroyed immediately upon step completion.

---

### 2.3 Tier C: Heavy Compute & GPU Workers
- **Host Environment:** External dedicated compute nodes (e.g., developer workstation with Apple Silicon Metal or NVIDIA RTX GPU, or on-demand cloud GPU instances via RunPod / Lambda).
- **Workloads:**
  - Headless 3D scene creation and rendering (`blender` headless via `blendrelay-mcp`).
  - Video composition, multitrack timeline rendering, and hardware transcoding (FFmpeg with NVENC/VideoToolbox).
  - High-sample audio synthesis, neural voice cloning, and local neural STT (`faster-whisper`, `WhisperX`).
  - Local neural TTS (`Kokoro-82M`, `MeloTTS`) and speech-to-speech inference (`Ultravox`).
  - Complex Three.js Draco asset generation and geometry decimation.
- **Connection & Job Dispatch Protocol:**
  - Workers connect to the Tier A Control Plane via secure mTLS over WireGuard or authenticated WebSocket daemons (`nexus-worker-agent`).
  - **Decoupled Job Queue:** Jobs are dispatched via PostgreSQL-backed task queues (or Redis queue when enabled).
  - If a Tier C worker disconnects or experiences a local failure, the Tier A Control Plane remains completely operational and marks the task as `PENDING_WORKER_AVAILABILITY` without crashing.

---

## 3. Isolated Browser Execution Service: Redesigning Agent Reach

### 3.1 Deficiencies in Upstream Agent Reach
Our security audit of `Panniantong/Agent-Reach` revealed critical security risks (SkillSpector Score: 100/100, 1 Critical, 25 High):
1. **Host Profile & Cookie Theft:** Directly accesses host directories (`~/.reach`, `~/.config/google-chrome`, `~/Library/Application Support/Google/Chrome`), reading user browser sessions, stored cookies, and authentication credentials via Chrome DevTools Protocol (CDP).
2. **Unsanitized Shell Execution:** Shell wrapper scripts (`install.sh`, `backends/opencli.py`) execute uncontrolled subprocess calls without input validation.
3. **No Network Egress Controls:** Scraper requests can probe internal network subnets and cloud metadata endpoints.

**Architectural Decision:** Upstream `Agent-Reach` cannot be deployed in Nexus. Nexus implements a clean-room, containerized replacement: **`nexus-browser-runner`**.

---

### 3.2 The `nexus-browser-runner` Architecture

```
+-----------------------------------------------------------------------------------+
|                           NEXUS CONTROL PLANE (TIER A)                            |
|                                                                                   |
|  +------------------------+             +--------------------------------------+  |
|  | Nexus Supervisor Agent |             | Encrypted Credential Vault           |  |
|  | (Issues Search Brief)  |             | (AES-256-GCM Session Tokens)         |  |
|  +------------------------+             +--------------------------------------+  |
|              |                                             |                      |
|              +----------------------+----------------------+                      |
|                                     |                                             |
|                                (mTLS / gRPC)                                      |
+-------------------------------------|---------------------------------------------+
                                      v
+-----------------------------------------------------------------------------------+
|                     TIER B: nexus-browser-runner CONTAINER                        |
|                                                                                   |
|  +-----------------------------------------------------------------------------+  |
|  | PLAYWRIGHT DISPATCHER DAEMON (Non-Root UID 10001, Read-Only FS)             |  |
|  | - Rejects Shell Execution            - Enforces Max Memory (1.5 GB)         |  |
|  +-----------------------------------------------------------------------------+  |
|         |                                                                         |
|         v                                                                         |
|  +-----------------------------------------------------------------------------+  |
|  | ISOLATED CHROMIUM PROCESS (Headless, Sandboxed, Ephemeral Profile)          |  |
|  | - NO access to host profiles          - StorageState injected in-memory     |  |
|  | - Ephemeral tmpfs user data dir       - Purged on disconnect                |  |
|  +-----------------------------------------------------------------------------+  |
|         |                                                                         |
|         v                                                                         |
|  +-----------------------------------------------------------------------------+  |
|  | EGRESS NETWORK FIREWALL (iptables / Container Network Namespace)            |  |
|  | [BLOCKED] 169.254.169.254 (Cloud Metadata Service)                          |  |
|  | [BLOCKED] 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 (Private LAN Subnets)   |  |
|  | [BLOCKED] 127.0.0.1/8 (Loopback / Host Services)                             |  |
|  | [ALLOWED] Outbound HTTPS (TCP 443) to Public Internet with Rate Limiting    |  |
|  +-----------------------------------------------------------------------------+  |
+-----------------------------------------------------------------------------------+
```

---

### 3.3 Core Security Principles of `nexus-browser-runner`

#### 1. Ephemeral, Per-Task Browser Profiles
- Every browser session starts with a brand new, empty Chromium profile created in an in-memory `tmpfs` directory (`/tmp/browser-profile-<uuid>/`).
- When the task completes, the entire profile is destroyed and unmounted. No browsing history, cached cookies, or downloaded binaries persist.

#### 2. Encrypted Credential Vault Injection
- If an agent requires authenticated web access (e.g., retrieving research papers behind a university portal or institutional login):
  - The agent **never** accesses a local host browser cookie database.
  - The user registers credentials or session tokens in the **Nexus Credential Vault** (encrypted with AES-256-GCM using a master key derived via Argon2id).
  - The runtime exports an ephemeral Playwright `storageState.json` into the container's memory space for that single session only.

#### 3. Strict Egress Network Policies
The container's Linux network namespace is locked down with strict iptables / nftables rules:
- **Cloud Metadata Protection:** Drops all traffic to `169.254.169.254` (preventing SSRF attacks targeting Oracle Cloud or AWS IAM tokens).
- **Internal Network Isolation:** Drops all traffic to RFC1918 private subnets (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`) and carrier-grade NAT (`100.64.0.0/10`).
- **Host Loopback Protection:** Prevents requests to `127.0.0.1` or host-bound ports (e.g., internal Postgres 5432, n8n 5678).
- **Allowed Traffic:** Only outbound DNS (UDP/TCP 53) and HTTPS (TCP 443) to verified public IPs.

---

### 3.4 Component Replacement Mapping

The table below details how every problematic upstream component from `Agent-Reach` is re-architected in the Nexus Platform:

| Upstream `Agent-Reach` Component | Security Defect | Nexus Replacement (`nexus-browser-runner`) |
| :--- | :--- | :--- |
| `runtime/browser.py` | Launches local host Chrome via raw subprocess calls, attaching CDP to host profiles. | **`core/browser/client.py`**: Connects via mTLS to a containerized Playwright server running in Docker/gVisor. |
| `runtime/session_reuse.py` | Scrapes SQLite cookie databases and session tokens from `~/.config/google-chrome`. | **`core/security/vault.py`**: Reads encrypted session tokens from PostgreSQL vault and injects memory-only `storageState.json`. |
| `backends/opencli.py` | Spawns unverified bash shell commands and terminal CLI scripts. | **`core/tools/browser_mcp.py`**: Pure Python MCP server implementing typed JSON-RPC tools (`navigate`, `extract_text`, `click`). |
| `install.sh` | Executes arbitrary curls, pulls unpinned packages, modifies local environment. | **`Dockerfile.sandbox`**: Deterministic, multi-stage Alpine/Debian-slim container with pinned Debian package hashes. |
| `~/.reach` configuration | Unencrypted plaintext directory storing session tokens and scraped HTML. | **`nexus-artifacts` volume**: Ephemeral volume mounted with strict POSIX permissions (`0700`), monitored by automated garbage collection. |

---

## 4. Voice Agent Streaming & Telephony Runtime Architecture

### 4.1 Latency Budget & Audio Buffering Strategy
To achieve natural conversational responsiveness, the Nexus Voice Agent enforces a **Glass-to-Glass Latency Budget of $\le 800\text{ ms}$**:

```
+-----------------------------------------------------------------------------------+
|                        GLASS-TO-GLASS LATENCY BUDGET                              |
+---------------------------------------+-------------------------------------------+
| Network Ingestion (PSTN / Twilio/Exotel) | 40 - 80 ms (G.711 / RTP / WebSocket)   |
| Voice Activity Detection (Silero VAD) | 80 - 150 ms (Confirmation Window)         |
| Streaming STT (Deepgram Nova-2)       | 150 - 220 ms (Time to Final Transcript)   |
| LLM Time-to-First-Token (Haiku / 4o-mini)| 150 - 250 ms (Streaming Token Yield)   |
| Streaming TTS TTFA (Cartesia Sonic)   | 90 - 140 ms (Time-to-First-Audio Chunk)   |
| Network Playback Egress (PSTN Egress) | 40 - 60 ms (Buffer Delivery)              |
+---------------------------------------+-------------------------------------------+
| TOTAL GLASS-TO-GLASS ROUNDTRIP        | 550 - 800 ms (TARGET ACHIEVED)            |
+---------------------------------------+-------------------------------------------+
```

### 4.2 Network Ports, WebRTC SFU & Telephony Ingress
- **Telephony WebSockets (Twilio Media Streams / Exotel Voice):**
  - Route through Caddy reverse proxy via HTTPS/WSS (TCP 443) using SNI routing (`voice.nexus-agent.internal`) directly into `nexus-voice-gateway` on Tier B.
- **WebRTC Traffic (LiveKit SFU):**
  - Signaling: TCP 7880 (HTTP/WebSocket).
  - Media Streams: UDP 50000–60000 (RTP/RTCP). When running on cloud VMs behind NAT, STUN/TURN servers are configured via public IP mapping.
- **SIP Trunking (Exotel / Twilio Elastic SIP):**
  - SIP Signaling: UDP/TCP 5060 (or TLS 5061) terminated on LiveKit SIP participant or FreeSWITCH edge.

### 4.3 Compute Allocation & Concurrency Scaling
- **Tier B Gateway Scaling:** A single 2-core container with 2 GB RAM running `nexus-voice-gateway` (Pipecat/LiveKit Python runtime) can comfortably manage **30 to 50 concurrent active voice calls** when offloading STT/TTS to hosted APIs (Deepgram/Cartesia).
- **Tier C Local Model Scaling:** A single NVIDIA RTX 4090 or L4 GPU worker running local quantized `faster-whisper` and `Kokoro-82M` supports **12 to 20 concurrent real-time audio streams** before latency degrades past 800ms.
- **Host Protection Rule:** If a tenant attempts to exceed their assigned concurrency quota or if the worker CPU load exceeds 80%, the gateway returns a standard telephony SIP 486 (Busy Here) or plays a polite overflow IVR message without destabilizing active calls.


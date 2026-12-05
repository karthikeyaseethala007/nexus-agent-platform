# Nexus Agent Platform: Resource Sizing & Capacity Model
## Workload Segregation, Sizing Scenarios & Evidence-Backed Concurrency Limits

- **Document ID:** `NEXUS-CAP-001`
- **Phase:** 3A.2.1 (Validation Findings Remediation)
- **Status:** APPROVED TARGET DESIGN
- **Last Updated:** 2026-11-22
- **Related Documents:** `infrastructure-topology.md`, `database-connection-budget.md`, `cost-model.md`

---

## 1. Grounding in Empirical Benchmark Evidence

Resource allocations in this specification are directly calibrated against empirical measurements gathered during Phase 2C and Phase 2D stress testing in `poc/voice-agent/`:
- **Initiation Ceiling:** A single Python worker process achieves a maximum sustained throughput of $\approx 81.97\text{ sessions/second}$.
- **Database Latency Scaling:** At 10 concurrent worker processes, PostgreSQL operation p95 latency remains under $100\text{ ms}$ ($91.95\text{ ms}$ median). Above 10 workers, database queue contention causes latency degradation ($240.55\text{ ms}$ at 25 workers, $814.17\text{ ms}$ at 100 workers).
- **Audio DSP Processing:** Polyphase sinc audio resampling and Silero neural VAD consume $\approx 0.08\text{ vCPU}$ and $\approx 15\text{ MB RAM}$ per active full-duplex stream, yielding a sub-4.5 ms audio frame processing latency ($4.34\text{ ms}$ p95).
- **Scaling Guardrail:** **Multi-replica linear scaling is explicitly rejected as unproven.** Sizing is modeled with an empirical cross-replica contention discount factor ($0.75\times$).

---

## 2. Independent Resource Budgets by Workload

To prevent resource starvation and thread contention, we establish separate, independent resource envelopes across four distinct execution workloads:

```
┌────────────────────────────────────────────────────────────────────────────────────────┐
│                        INDEPENDENT WORKLOAD RESOURCE PROFILES                          │
├───────────────────────┬──────────────┬──────────────┬──────────────────────────────────┤
│ Workload Type         │ CPU per Unit │ RAM per Unit │ Critical Performance Constraint  │
├───────────────────────┼──────────────┼──────────────┼──────────────────────────────────┤
│ 1. LiveKit SFU        │ 0.01 vCPU    │ 2.0 MB       │ Zero packet drop / UDP jitter    │
│ 2. Voice Agent Worker │ 0.08 vCPU    │ 16.0 MB      │ Audio frame latency < 10 ms      │
│ 3. Background Worker  │ 0.25 vCPU    │ 128.0 MB     │ CPU burst without blocking audio │
│ 4. Browser Worker     │ 0.50 vCPU    │ 384.0 MB     │ Isolated cgroups / OOM containment│
└───────────────────────┴──────────────┴──────────────┴──────────────────────────────────┘
```

---

## 3. The Three Concrete Deployment Scenarios

### Scenario 1: Small Personal Deployment
Designed for a single user or independent developer running personal AI assistants, home automation, and occasional phone calls.

| Sizing Dimension | Specification / Metric | Justification & Architecture |
| :--- | :--- | :--- |
| **Concurrent Voice Sessions** | **1 to 2 concurrent calls** | Personal usage profile |
| **Expected Background Load** | 10 async tasks/day | Email summarization, daily RSS/doc RAG chunking |
| **Host Node Infrastructure** | 1 Host: OCI Always Free A1 (2 OCPU / 12 GB RAM) | Co-located all-in-one stack |
| **LiveKit SFU Allocation** | 0.25 vCPU / 512 MB RAM | Lightweight WebRTC signaling |
| **Voice Worker Allocation** | 1 Worker: 0.50 vCPU / 1,024 MB RAM | Handles 2 concurrent audio streams |
| **Background Worker Allocation**| 1 Worker: 0.25 vCPU / 512 MB RAM | Processes non-urgent background queues |
| **Browser Worker Allocation** | Ephemeral: 0.50 vCPU / 1,024 MB RAM | Spawns on demand, destroyed upon completion |
| **PostgreSQL Connection Pool** | **`max_connections = 50`** (Pool active: 20 conns) | Well within safe 12 GB RAM footprint |
| **Estimated Monthly Voice Min** | $100\text{ minutes/month}$ | Personal testing and assistant calls |
| **Estimated Monthly Cost** | **~$4.57 / month** | $0.00 compute on OCI + $1.15 DID + $3.42 AI/Twilio |

---

### Scenario 2: Small Business Deployment (Recommended Staging Target)
Designed for small enterprises (10–50 employees) or pilot customer support teams operating 5–15 concurrent voice channels, customer appointment reminders, and automated CRM workflows.

| Sizing Dimension | Specification / Metric | Justification & Architecture |
| :--- | :--- | :--- |
| **Concurrent Voice Sessions** | **5 to 15 concurrent calls** | Peak office hours inbound customer support |
| **Expected Background Load** | 250 async tasks/day | Continuous CRM synchronization, invoice parsing |
| **Host Node Infrastructure** | **Host 1:** OCI PAYG (2 OCPU / 12 GB RAM) Control Node<br>**Host 2:** Hetzner CAX21 (4 vCPU / 8 GB RAM) Media Node | Physically decoupled architecture via WireGuard |
| **LiveKit SFU Allocation** | 1.0 vCPU / 1,024 MB RAM (Host 2) | Dedicated RTP forwarding and ICE routing |
| **Voice Worker Allocation** | 2 Replicas: 1.2 vCPU / 1,536 MB ea (Host 2) | 20 active audio streams capacity |
| **Background Worker Allocation**| 2 Replicas: 0.5 vCPU / 1,024 MB ea (Host 1) | Independent async queues without touching Host 2 |
| **Browser Worker Allocation** | 1 Dedicated Replica: 1.0 vCPU / 1,536 MB (Host 1) | Sandboxed web scraping and portal automation |
| **PostgreSQL Connection Pool** | **`max_connections = 100`** (Pool active: 70 conns) | 30% safety cushion, no PgBouncer needed |
| **Estimated Monthly Voice Min** | $1,000\text{ minutes/month}$ | Active staging pilot and internal dogfooding |
| **Estimated Monthly Cost** | **~$56.88 / month net ($59.46 gross)** | $22.75 fixed compute/network/DID + $34.13 AI/Twilio |
| **Budget Planning Cap Status** | **COMPLIANT ($100 Cap)** | **43.1% Buffer Headroom under $100 ceiling** |

---

### Scenario 3: Larger Multi-Tenant Pilot
Designed for a multi-tenant SaaS trial running 10–50 distinct business tenants with up to 50 concurrent voice calls, continuous background document ingestion, and heavy web scraping.

| Sizing Dimension | Specification / Metric | Justification & Architecture |
| :--- | :--- | :--- |
| **Concurrent Voice Sessions** | **25 to 50 concurrent calls** | High-density multi-tenant voice concurrency |
| **Expected Background Load** | 2,500 async tasks/day | High-volume RAG ingestion and batch webhooks |
| **Host Node Infrastructure** | **Host 1:** OCI A1 (or Hetzner CAX21 Fallback) Control<br>**Host 2:** Hetzner CAX31 (8 vCPU / 16 GB RAM) Media<br>**Host 3:** Hetzner CAX11 (2 vCPU / 4 GB RAM) Browser | 3-node physically isolated cluster |
| **LiveKit SFU Allocation** | 2.0 vCPU / 2,048 MB RAM (Host 2) | Sustained high-bandwidth packet switching |
| **Voice Worker Allocation** | 4 Replicas: 1.5 vCPU / 2,048 MB ea (Host 2) | Distributed voice audio processing |
| **Background Worker Allocation**| 4 Replicas: 0.5 vCPU / 1,024 MB ea (Host 1) | High-throughput async batch execution |
| **Browser Worker Allocation** | 2 Replicas: 1.0 vCPU / 1,536 MB ea (Host 3) | Completely offloaded to dedicated hardware |
| **PostgreSQL Connection Pool** | **`max_connections = 200`** (PgBouncer multiplexed)| 195 client conns $\rightarrow$ 25 backend conns |
| **Estimated Monthly Voice Min** | $5,000\text{ minutes/month}$ | Extended multi-tenant pilot volume |
| **Estimated Monthly Cost** | **~$220.63 / month net ($226.70 gross)** | $49.97 fixed compute/network/DID + $170.66 AI/Carrier |
| **Budget Planning Cap Status** | ⚠️ **EXCEEDS $100 BUDGET CAP** | Requires explicit human budget elevation before launch |

---

## 4. Planning Budget Cap as a Formal Administrative Boundary

> [!WARNING] Mandatory Budget Boundary
> The **$100.00/month budget ceiling** is an **administrative spending constraint**, **NOT** an inherent guarantee that arbitrary traffic volumes or high concurrency can be achieved within $100. 
> Under Scenario 2 (Expected Staging at 1,000 minutes), the estimated spend of **$56.88/month net** fits comfortably within the cap. However, if load testing reaches Scenario 3 volume (5,000 minutes), operational costs will reach **~$220–$227/month**, requiring explicit human budget elevation from the Project Owner.

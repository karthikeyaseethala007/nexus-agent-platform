# Nexus Agent Platform: Infrastructure Topology & Deployment Architecture
## Physical Placement, OCI Capacity Reality, Non-A1 Fallbacks & Hetzner Workload Segregation

- **Document ID:** `NEXUS-INFRA-001`
- **Phase:** 3A.2.1 (Validation Findings Remediation)
- **Status:** APPROVED TARGET DESIGN
- **Last Updated:** 2026-11-22
- **Related Documents:** `consolidated-target-architecture.md`, `cost-model.md`, `network-firewall-matrix.md`

---

## 1. Executive Summary & Critical Infrastructure Corrections

Phase 3A.2.1 remediates foundational assumptions regarding Oracle Cloud Infrastructure (OCI) capacity and updates Hetzner Cloud infrastructure models to official current pricing:

1. **OCI PAYG Capacity Reality (Correcting the A1 Capacity Myth):**
   - *Previous Flawed Assumption:* Converting an OCI tenancy to Pay-As-You-Go (PAYG) status guarantees Ampere A1 ARM capacity.
   - *Technical Reality:* **Account billing status has zero effect on physical server availability in a datacenter.** Upgrading to PAYG removes the free-tier provisioning throttle queue and authorizes paid usage, but **if an entire Availability Domain (AD) or region has physically run out of Ampere A1 bare-metal chassis, OCI returns `Out of host capacity` regardless of account tier**.
   - *Remediation:* We formally document OCI capacity constraints, detail regional and AD placement rules, and design an **explicit Non-A1 Fallback Architecture** that operates seamlessly if A1 ARM instances cannot be launched.
2. **Hetzner Cloud Pricing Update:**
   - All server costs are calibrated against official Hetzner pricing (verified 2026-11-22): CAX11 at €5.99 net ($6.47), CAX21 at €10.49 net ($11.33), and CAX31 at €20.99 net ($22.67). Primary IPv4 is included in cloud server base rates; automated snapshots are billed at 20% of the active instance price.
3. **Dedicated Workload Segregation:**
   - Real-time WebRTC audio processing (polyphase sinc resampling, Silero VAD) is strictly isolated on Host Node 2 (Hetzner CAX21). Heavy background document chunking and headless Chromium browser automations run on Host 1 or an isolated sandbox node (Host 3).

---

## 2. OCI Capacity Architecture & Non-A1 Fallback Strategy

### 2.1 OCI Ampere A1 Lifecycle & Limits
- **Always Free Resource Allowance:** Under both Free-Tier and PAYG accounts, Oracle provides up to **4 OCPU (Ampere Altra ARM64) and 24 GB RAM, with 200 GB NVMe block storage pooled across up to 4 instances at $0.00**.
- **Regional & Availability Domain Constraints:** Ampere A1 hardware is not distributed uniformly across all Oracle regions. In multi-AD regions (e.g., Frankfurt `eu-frankfurt-1`, Ashburn `us-ashburn-1`), A1 capacity may be completely exhausted in `AD-1` while available in `AD-2` or `AD-3`. In single-AD regions, exhaustion blocks all new provisioning.
- **Out-of-Host-Capacity Behavior:** When physical ARM racks are full, the OCI API returns HTTP 500 / `Out of host capacity`. Automating infinite retry loops against saturated ADs is unreliable and can trigger account rate-limiting.

### 2.2 Dual Fallback Architecture (Operating Without Always Free A1)

If the Control Plane cannot be launched on an OCI Always Free Ampere A1 instance:

```mermaid
flowchart TD
    Start["Attempt Launch: OCI Ampere A1 (2 OCPU / 12 GB RAM)"] --> TestCapacity{"Host Capacity Available?"}
    TestCapacity -->|Yes: Provisions Cleanly| PrimaryA1["Primary Path: OCI A1 PAYG (Free Allowance: $0.00)"]
    TestCapacity -->|No: Out of Host Capacity| EvaluateFallback{"Select Fallback Architecture"}

    EvaluateFallback -->|Option 1: OCI In-Tenancy Fallback| OCI_AMD["OCI Paid Shape: VM.Standard.E4.Flex / E5.Flex\n- 2 vCPU AMD EPYC / 12 GB RAM\n- Cost: ~$0.025/OCPU/hr + $0.0015/GB/hr\n- Monthly: ~$32.00 - $38.00 USD"]
    EvaluateFallback -->|Option 2: Hetzner Cloud Consolidation| Hetzner_Node["Hetzner Dedicated Control Node: CAX21 / CX22\n- Hetzner CAX21 ARM (4 vCPU / 8 GB): €10.49/mo (~$11.33)\n- Or Hetzner CX22 x86 (2 vCPU / 4 GB): €3.79/mo (~$4.15)\n- Retains multi-node WireGuard architecture"]
```

1. **Option 1 (OCI In-Tenancy Paid Fallback):**
   - Shape: `VM.Standard.E4.Flex` or `VM.Standard.E5.Flex` (AMD EPYC processors, x86_64).
   - Resources: Sized identically at 2 vCPU, 12 GB RAM, 50 GB boot volume.
   - Cost: AMD Flex compute incurs standard PAYG fees:
     $$2\text{ OCPU} \times \$0.025/\text{hr} \times 730\text{ hrs} = \$36.50/month$$
     $$12\text{ GB RAM} \times \$0.0015/\text{GB/hr} \times 730\text{ hrs} = \$13.14/month$$
     Total Paid OCI Compute: **~$49.64 / month**.
2. **Option 2 (Hetzner Cloud Consolidation — Preferred Low-Cost Fallback):**
   - If OCI free capacity is unavailable, deploy Host Node 1 directly to **Hetzner Cloud (Falkenstein/Nuremberg)** on a second **CAX21 ARM64 instance (€10.49/mo net = ~$11.33/mo)** or a **CX22 x86 instance (€3.79/mo net = ~$4.15/mo)**.
   - Advantages: Extremely low fixed cost (~$11.33 vs $49.64), co-locates Control Plane in the same European low-latency network as the Media SFU, reducing inter-node ping from ~25 ms to < 1 ms.

### 2.3 OCI Budget & Compartment Quotas
To prevent unexpected credit card charges under PAYG status:
- A strict **OCI Budget Rule** is configured with an alert threshold at **$5.00 USD**.
- If paid resource consumption exceeds $5.00, automated webhooks alert the operations team via email and Telegram to investigate un-decommissioned test resources.

---

## 3. Host Node Specifications & Physical Placement

```mermaid
flowchart LR
    subgraph Host1 ["Host Node 1: Control Plane (OCI PAYG A1 or Hetzner Fallback)"]
        H1_OS["Ubuntu 24.04 LTS (2 OCPU / 12 GB RAM)"]
        H1_WG["WireGuard Gateway (10.10.0.1/24)"]
        H1_CAD["Caddy Reverse Proxy (Port 80/443)"]
        H1_API["Nexus Control API (2 Replicas)"]
        H1_N8N["n8n Workflow Spine"]
        H1_PG[("PostgreSQL 16 + pgvector")]
        H1_REDIS[("Redis 7 Transient Cache")]
        H1_BG["Background Workers (RAG / Ingestion)"]
    end

    subgraph Host2 ["Host Node 2: Real-Time Media Node (Hetzner CAX21 - Falkenstein)"]
        H2_OS["Ubuntu 24.04 LTS ARM64 (4 vCPU / 8 GB RAM)"]
        H2_WG["WireGuard Client (10.10.0.2/24)"]
        H2_CAD["Caddy Edge TLS (Port 80/443)"]
        H2_LK["LiveKit SFU Core (Port 7880 / UDP 50000-50020)"]
        H2_VW["Voice Agent Workers (2 Replicas)"]
        H2_COTURN["Embedded STUN/TURN (UDP 3478)"]
    end

    subgraph Host3 ["Host Node 3: Isolated Browser Sandbox (Hetzner CAX11 - Optional Scale)"]
        H3_OS["Ubuntu 24.04 LTS ARM64 (2 vCPU / 4 GB RAM)"]
        H3_WG["WireGuard Client (10.10.0.3/24)"]
        H3_BW["Browser Automation Workers (Playwright / Chromium)"]
    end

    H1_WG <===>|Encrypted WireGuard Mesh (UDP 51820)| H2_WG
    H1_WG <===>|Encrypted WireGuard Mesh (UDP 51820)| H3_WG

    H2_VW -->|DB Queries (10.10.0.1:5432)| H1_PG
    H2_VW -->|Ephemeral Locks (10.10.0.1:6379)| H1_REDIS
    H3_BW -->|Job State (10.10.0.1:5432)| H1_PG
```

### Host Node Summary Table:
| Host Node | Hardware Machine Type | Physical Resources | Dedicated Software Workloads | Monthly Fixed Cost (USD Net) |
| :--- | :--- | :--- | :--- | :---: |
| **Host 1 (Control Node)** | OCI PAYG Ampere A1 (or Hetzner CAX21 Fallback) | 2 OCPU (Ampere ARM64), 12 GB RAM, 50 GB NVMe | Caddy Control, Nexus API (2x), n8n Spine, PostgreSQL 16 + pgvector, Redis 7, Background Workers | **$0.00** (Free Allowance) *(or $11.33 Hetzner Fallback)* |
| **Host 2 (Media Node)** | Hetzner Cloud CAX21 (Falkenstein / Nuremberg) | 4 vCPU (Ampere ARM64), 8 GB RAM, 80 GB NVMe | Caddy Media Edge, LiveKit SFU, Coturn STUN/TURN, Voice Agent Workers (2 Replicas) | **$11.33** (€10.49 net) |
| **Host 3 (Browser Node)**| Hetzner Cloud CAX11 (Optional Scale Sandbox)| 2 vCPU (Ampere ARM64), 4 GB RAM, 40 GB NVMe | Isolated Playwright / Ephemeral Chromium container sandboxes | **$6.47** (€5.99 net) *(Scenario 3 only)* |

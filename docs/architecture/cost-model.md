# Nexus Agent Platform: Comprehensive Cost & Capacity Model
## Workload Telemetry, Multi-Provider Model Sizing, Official Hetzner Rates & Sensitivity Analysis

- **Document ID:** `NEXUS-COST-001`
- **Phase:** 3A.2.1 / Final Provider Selection
- **Status:** APPROVED TARGET DESIGN (Proposed Configuration Candidates)
- **Last Updated:** 2026-11-22
- **Related Documents:** `provider-integration-matrix.md`, `resource-capacity-model.md`, `infrastructure-topology.md`

---

## 1. Executive Summary & Economic Baseline

This document provides a transparent, mathematically reproducible cost model for the **Nexus Agent Platform**, integrating the multi-provider model strategy adopted by the platform.

### Mandatory Design Invariants:
1. **Explicit Workload Grounding:** Unit costs are derived directly from conversational turn telemetry (user speech seconds, agent speech characters, LLM token counts, audio frame streaming seconds) rather than static approximations.
2. **Voice Route Optimization:** Conversational voice turns **are never routed through expensive advanced reasoning models**. Real-time voice interactions route exclusively to the **Fast & Economical Tier (`gpt-6-luna`, `claude-haiku-4-5-20251001`, or `qwen3.8-flash`)** to guarantee sub-350ms latency and minimize per-minute unit expenses. Main agent reasoning (`gpt-6.1-sol`) and escalation tiers (`claude-opus-5`, `gpt-6-astra`, `kimi-k3`) are reserved for asynchronous or complex multi-step reasoning.
3. **Current Official Hetzner Cloud Pricing:** All Hetzner Cloud pricing reflects official unbundled rates verified on **2026-11-22**: CAX11 at €5.99 net ($6.47), CAX21 at €10.49 net ($11.33), CAX31 at €20.99 net ($22.67), snapshots at 20%, and 19% German VAT explicitly documented.
4. **Planning Ceiling vs. Capacity Reality:** The **$100.00/month budget ceiling** is an authorized administrative cap. Sizing Scenario 2 operates comfortably within this ceiling (~$56.88/mo net). However, **Scenario 3 (Multi-Tenant Pilot at 5,000 minutes) requires ~$220.63/mo net and explicitly exceeds the ceiling**.

---

## 2. Fixed Infrastructure Cost Breakdown (Monthly)

### 2.1 Hetzner Cloud Official Pricing Structure (Verified: 2026-11-22)
- **Official Source:** [Hetzner Cloud Pricing](https://www.hetzner.com/cloud)
- **Currency & VAT Baseline:** EUR (€) converted to USD at **$1.08 USD per 1.00 EUR**. German statutory VAT of **19%** documented for European financial planning.
- **Network Inclusions:**
  * **Primary IPv4:** 1 Dedicated Cloud Primary IPv4 address is bundled directly into the base server price for CAX cloud instances.
  * **IPv6:** A dedicated `/64` IPv6 subnet is included **free of charge**.
  * **Outbound Traffic:** **20 TB of monthly bandwidth included** per cloud instance in EU data centers.
  * **Snapshots & Automated Backups:** Billed at **20% of the active instance price**.
  * **Block Storage:** NVMe block storage is billed at **€0.044 / GB / month net** ($0.0475 / GB).

| Machine Type | Physical Hardware Envelope | Monthly Net (€) | Monthly Gross (€, 19% VAT) | Monthly USD Net ($1.08/€) | Monthly USD Gross | Primary Deployment Role |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| **CAX11** | 2 vCPU Ampere ARM64, 4 GB RAM, 40 GB NVMe | €5.99 | €7.13 | **$6.47** | $7.70 | Isolated Browser Sandbox (Host 3) |
| **CAX21** | 4 vCPU Ampere ARM64, 8 GB RAM, 80 GB NVMe | €10.49 | €12.48 | **$11.33** | $13.48 | Real-Time Voice & Media SFU (Host 2) |
| **CAX31** | 8 vCPU Ampere ARM64, 16 GB RAM, 160 GB NVMe | €20.99 | €24.98 | **$22.67** | $26.98 | High-Concurrency Multi-Tenant Media Node |

### 2.2 Oracle Cloud Infrastructure (OCI) Control Plane Pricing
- **Always Free Allowance:** Under both Free-Tier and PAYG accounts, Oracle provides the first **3,000 OCPU hours and 18,000 GB-hours per month of Ampere A1 Compute at $0.00**.
- **Fixed Compute Cost:** Host Node 1 (2 OCPU, 12 GB RAM, 50 GB NVMe boot volume) incurs **$0.00 / month** under Always Free allowance *(or $11.33/mo under Hetzner CAX21 fallback)*.

---

## 3. Explicit Workload Telemetry & Unit Economic Formulas

All voice minute unit costs are derived from explicit conversational turn telemetry:

```
┌────────────────────────────────────────────────────────────────────────┐
│             TELEMETRIC WORKLOAD DERIVATION (1 VOICE MINUTE)            │
│  - Total Call Duration: 60 seconds (full-duplex media stream)          │
│  - User Speaks: 25-30 seconds (~65 words @ ~130 words/min cadence)     │
│  - Agent Speaks: 25-30 seconds (~75 words @ ~150 words/min cadence)    │
│  - Agent Text Characters: 75 words * 5.5 chars/word + spaces = ~450 ch │
│  - Conversational Turns: ~3-4 turns per minute                         │
│  - LLM Tokens / Turn: ~100 input / ~30 output                          │
│  - LLM Total per Minute: 400 prompt input tokens / 120 output tokens   │
│  - Voice Turn Model Selection: Fast Tier (gpt-6-luna / claude-haiku)   │
│  - Carrier Stream: 60s bidirectional 8kHz G.711 mu-law (160 bytes/20ms)│
│  - Unanswered / Busy Rate: 10% (outbound dials failing before pickup)  │
└────────────────────────────────────────────────────────────────────────┘
```

### 3.1 Unit Component Rates (Per 60-Second Call Minute):
1. **Speech-to-Text (Deepgram Nova-3 Streaming):**
   - Live continuous WebSocket stream capturing user barge-in speech.
   - Billed at **$0.0001283 per audio second** $\implies 60\text{ seconds} \times \$0.0001283 = \mathbf{\$0.00770 / \text{minute}}$.
2. **Text-to-Speech (Cartesia Sonic-3.6):**
   - Synthesizing ~450 characters of agent dialogue per conversational minute.
   - Billed at **$0.0380 per 1,000 characters** $\implies 0.450 \times \$0.0380 = \mathbf{\$0.01710 / \text{minute}}$.
3. **Conversational LLM Reasoning (Fast & Economical Tier):**
   - 400 prompt input tokens + 120 output tokens per minute.
   - **Primary Candidate: OpenAI `gpt-6-luna`** ($0.10 / 1M In, $0.50 / 1M Out):
     $$400 \times (\$0.10 / 1,000,000) + 120 \times (\$0.50 / 1,000,000) = \$0.000040 + \$0.000060 = \mathbf{\$0.000100 / \text{minute}}$$
   - **Fallback Candidate: Anthropic `claude-haiku-4-5-20251001`** ($1.00 / 1M In, $5.00 / 1M Out):
     $$400 \times (\$1.00 / 1,000,000) + 120 \times (\$5.00 / 1,000,000) = \$0.000400 + \$0.000600 = \mathbf{\$0.001000 / \text{minute}}$$
   - **Alternative Candidate: Alibaba `qwen3.8-flash`** ($0.15 / 1M In, $0.47 / 1M Out):
     $$400 \times (\$0.15 / 1,000,000) + 120 \times (\$0.47 / 1,000,000) = \$0.000060 + \$0.0000564 = \mathbf{\$0.000116 / \text{minute}}$$
   - *(Note: `qwen3.8-27b` is currently unverified for real-time voice pending empirical streaming and TTFT benchmarking).*
4. **PSTN Carrier Ingress/Egress (Twilio US Blended):**
   - 50% Inbound ($0.0085/min) / 50% Outbound ($0.0140/min) + Media Streams WSS ($0.0040/min) $\implies \mathbf{\$0.01525 / \text{minute}}$.
5. **WebRTC Browser Channel (Zero Carrier Fee):**
   - Direct WebRTC audio terminates at LiveKit SFU: $\mathbf{\$0.00000 / \text{minute}}$.

### 3.2 Summary of Variable Unit Costs:
- **PSTN Phone Call (Twilio US + `gpt-6-luna` + Deepgram + Cartesia):** **$0.04018 / minute**
- **WebRTC Browser Voice Call (`gpt-6-luna` + Deepgram + Cartesia):** **$0.02493 / minute**
- **Blended Traffic Rate (60% Phone / 40% WebRTC):**
  $$\text{Blended Rate} = (0.60 \times \$0.04018) + (0.40 \times \$0.02493) = \mathbf{\$0.03408 / \text{minute}}$$

---

## 4. Multi-Scenario Monthly Economic Projections

All projections assume the standard blended operational profile: **60% PSTN Phone Calls** and **40% WebRTC Browser Sessions**.

| Cost Category | Scenario 1: Personal (100 min/mo) | Scenario 2: Small Business (1,000 min/mo) | Scenario 3: Multi-Tenant Pilot (5,000 min/mo) | Cost Nature |
| :--- | :---: | :---: | :---: | :---: |
| **Control Node (OCI A1)** | $0.00 | $0.00 *(Fallback: $11.33)* | $0.00 *(Fallback: $11.33)* | Fixed Compute |
| **Media SFU Host (Hetzner CAX)** | $0.00 (Co-located) | $11.33 (CAX21 net / €10.49) | $22.67 (CAX31 net / €20.99) | Fixed Compute |
| **Browser Sandbox (Hetzner)** | $0.00 | $0.00 (Co-located on H1) | $6.47 (CAX11 net / €5.99) | Fixed Compute |
| **Primary IPv4 Addresses** | $0.00 (Included) | $0.00 (Included in CAX) | $0.00 (Included in CAX) | Fixed Network |
| **Automated Backups (20%)** | $0.00 | $2.27 (CAX21 snapshot) | $5.83 (CAX31 + CAX11 snapshots)| Fixed Backup |
| **Dedicated Phone Numbers** | $1.15 (1 US DID) | $9.15 (1 US DID + 1 Exotel VN) | $15.00 (2 US DIDs + 1 Exotel VN)| Monthly Carrier |
| **Subtotal Fixed Infrastructure** | **$1.15** | **$22.75** | **$49.97** | Fixed Total |
| **Speech-to-Text (Deepgram)** | $0.77 | $7.70 | $38.50 | Variable AI |
| **LLM Reasoning (Fast Tier `gpt-6-luna`)**| $0.01 | $0.13 | $0.66 | Variable AI |
| **Text-to-Speech (Cartesia)** | $1.71 | $17.10 | $85.50 | Variable AI |
| **Telephony Usage (Twilio 60%)** | $0.92 | $9.15 | $45.75 | Variable Carrier |
| **Audio Archival (S3 / R2)** | $0.01 | $0.05 | $0.25 | Variable Storage |
| **Subtotal Variable Operations** | **$3.42** | **$34.13** | **$170.66** | Variable Total |
| **TOTAL MONTHLY NET (USD)** | **$4.57 / month** | **$56.88 / month** | **$220.63 / month** | Net Total |
| **TOTAL MONTHLY GROSS (19% VAT)**| **$4.57 / month** | **$59.46 / month** | **$226.70 / month** | Gross Total |
| **Budget Planning Cap Status** | **COMPLIANT ($100 Cap)** | **COMPLIANT (43.1% Buffer)** | ⚠️ **EXCEEDS $100 BUDGET CAP** | Administrative |

---

## 5. Non-Voice Workload Sizing: Multi-Tier Inference Economics

When agents execute complex text reasoning, coding, and background tasks (outside of real-time voice turns), the Model Manager routes requests across higher-capability tiers:

| Task Category | Target Model Tier & Model ID | Typical Input / Output Profile | Cost per 100 Invocations | Budget Impact & Notes |
| :--- | :--- | :---: | :---: | :--- |
| **General Workflow & Chat** | **Main Agent:** `gpt-6.1-sol` | 1,000 In / 500 Out | **$0.70** per 100 runs | Balanced default agent reasoning |
| **Alternative Agent Dialogue** | **Fallback:** `claude-sonnet-5` | 1,000 In / 500 Out | **$0.70** per 100 runs | High-quality conversational synthesis |
| **Deep Reasoning & Code Audit** | **Advanced:** `claude-opus-5` | 4,000 In / 1,500 Out | **$5.75** per 100 runs | High-reasoning architectural tasks |
| **High-Volume Research / Long Doc**| **Alt Advanced:** `kimi-k3` | 25,000 In / 2,000 Out | **$10.50** per 100 runs | 1M context long-document RAG |
| **Highest Escalation / Critical Fix**| **Frontier:** `gpt-6-astra` | 4,000 In / 2,000 Out | **$14.00** per 100 runs | Reserved for high-value escalation |

---

## 6. Sensitivity Analysis Across Workload Variables (Scenario 2: 1,000 Min)

| Sensitivity Parameter | Low Sensitivity Profile (-25%) | Expected Baseline Profile | High Sensitivity Profile (+50%) |
| :--- | :--- | :--- | :--- |
| **Agent Talk-Time Ratio** | 35% duty cycle (~300 chars/min) $\rightarrow$ TTS: $11.40 | 50% duty cycle (~450 chars/min) $\rightarrow$ TTS: $17.10 | 75% duty cycle (~675 chars/min) $\rightarrow$ TTS: $25.65 |
| **Voice Turn Model Selection** | 100% `claude-haiku-5-5` $\rightarrow$ LLM: $0.10 | 100% `gpt-6-luna` $\rightarrow$ LLM: $0.13 | 100% `qwen3.8-27b` $\rightarrow$ LLM: $0.56 |
| **Telephony Channel Ratio** | 80% WebRTC / 20% PSTN $\rightarrow$ Carrier: $3.05 | 40% WebRTC / 60% PSTN $\rightarrow$ Carrier: $9.15 | 10% WebRTC / 90% PSTN $\rightarrow$ Carrier: $13.73 |
| **TOTAL MONTHLY NET** | **$48.73 / month** | **$56.88 / month** | **$73.84 / month** |
| **Headroom Under $100 Cap** | **$51.27 (51.3% buffer)** | **$43.12 (43.1% buffer)** | **$26.16 (26.2% buffer)** |

---

## 7. Budget Ceiling Disclaimer & Approval Boundary

> [!WARNING] Mandatory Budget Boundary
> The **$100.00/month figure is a planning and authorization ceiling, NOT a guarantee of unbounded capacity.**
> - Scenario 2 (Small Business Staging at 1,000 minutes) is **approved within the $100 cap** under all sensitivity variations (operating between $48.73 and $73.84/month).
> - Scenario 3 (Multi-Tenant Pilot at 5,000 minutes) requires **$220.63/month net ($226.70 gross)** and **EXCEEDS the $100.00/month cap**. Transitioning from Scenario 2 to Scenario 3 requires explicit human budget elevation from the Project Owner before activation.

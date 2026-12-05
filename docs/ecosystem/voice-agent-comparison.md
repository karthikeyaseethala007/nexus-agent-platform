# AI Voice Agent Ecosystem Comparison & Economic Analysis

## 1. Executive Summary

This document provides a rigorous comparative evaluation of conversational voice agent frameworks, speech components (STT/TTS/S2S), and telephony providers for the **Nexus Agent Platform**.

We evaluate:
- **Frameworks:** `LiveKit Agents`, `Pipecat`, `Vapi`, and `Retell AI`.
- **Speech Components:** Open-source local models (`sherpa-onnx`, `faster-whisper`, `Piper`, `Kokoro-82M`, `Ultravox`) versus cloud APIs (`Deepgram`, `Cartesia`, `ElevenLabs`, `OpenAI Realtime`, `Gemini Live`).
- **Telephony Carriers:** `Twilio` (Global) versus `Exotel` (India/SE Asia).
- **Total Cost of Ownership (TCO):** Financial analysis across $1,000$, $10,000$, and $50,000$ call hours per month.

---

## 2. Voice Agent Frameworks Comparison Matrix

| Evaluation Criteria | LiveKit Agents | Pipecat | Vapi | Retell AI |
| :--- | :---: | :---: | :---: | :---: |
| **Licensing** | **Apache 2.0 (Open Source)** | **BSD-2-Clause (Open Source)** | Proprietary SaaS | Proprietary SaaS |
| **Self-Hostable** | **Yes (Full Stack)** | **Yes (Python Pipeline)** | No (Cloud Only) | No (Cloud Only) |
| **Vendor Lock-In** | **Zero** | **Zero** | High | High |
| **Core Architecture** | Distributed WebRTC SFU + Agent Worker Pools | Modular Frame-Based Pipeline (Directed Graph) | Managed Black-Box Orchestration | Managed Proprietary Latency Stack |
| **Primary Language** | Go (Server) / Python & Node (Agents) | Pure Python | Multi-language REST/Webhooks | Multi-language REST/Webhooks |
| **Telephony Interconnect** | Native SIP Participant (Twilio, Exotel, FreeSWITCH) | WebSockets (Twilio Media Streams), WebRTC | Twilio, Vonage, Custom SIP Trunks | Twilio, Custom SIP Trunks |
| **Browser WebRTC** | **Native WebRTC (Production SFU)** | Daily.co WebRTC or LiveKit | Web SDK (Daily-based) | Custom WebRTC SDK |
| **Turn Detection / VAD** | Silero VAD + End-of-Turn models | Silero VAD + Turn Detectors | Proprietary VAD Tuning | Proprietary Turn Model |
| **Interruption Handling** | Native Track Flushes & Audio Buffer Clearing | Pipeline Frame Interruption & Queue Flushing | Automated Server-Side Barge-In | Automated Server-Side Barge-In |
| **MCP Tool Calling** | Custom Tool Bindings in Python Agent | Custom Pipeline Service Nodes | Webhook Function Calls | Webhook Function Calls |
| **Glass-to-Glass Latency** | **450–750 ms** (Cascaded)<br>**300–450 ms** (Realtime API) | **500–800 ms** (Cascaded) | 600–900 ms (Cascaded) | 550–800 ms (Cascaded) |
| **Platform Fee** | **$0.00 / min (Self-Hosted)** | **$0.00 / min (Self-Hosted)** | **$0.05 / min Platform Fee** | **$0.05–$0.12 / min Fee** |
| **Data Privacy & Residency** | **100% Local / Self-Controlled** | **100% Local / Self-Controlled** | Audio transits vendor cloud | Audio transits vendor cloud |

---

## 3. Speech Engines & Models Comparison

### 3.1 Speech-to-Text (STT) Engines

| Metric / Feature | sherpa-onnx (Offline) | faster-whisper (CTranslate2) | Deepgram Nova-3 / Flux (Cloud) | Whisper Streaming (Groq) |
| :--- | :---: | :---: | :---: | :---: |
| **License / Model** | Apache 2.0 (Open Source) | MIT (Open Source) | Commercial Cloud API | Commercial Cloud API |
| **Median Streaming Latency** | **120–180 ms** | 450–800 ms (CPU) / 180–280 ms (GPU) | **150–200 ms** (120ms EOT on Flux) | 250–350 ms |
| **Hardware Required** | **CPU (ARM64 / x86_64)** | 2–4 CPU cores or GPU | Zero Local Compute | Zero Local Compute |
| **RAM Footprint** | $< 250\text{ MB}$ | $1.5–4.0\text{ GB}$ | Zero | Zero |
| **Telephony 8kHz Accuracy** | Good (with acoustic fine-tuning)| Excellent | **Industry Best** | Excellent |
| **Unit Cost** | **$0.00 (Self-Hosted)** | **$0.00 (Self-Hosted)** | $\approx \$0.0077 / \text{min}$ ($0.0050 Growth) | $\approx \$0.002 / \text{min}$ |
| **Nexus Classification** | **Tier B (Local ARM64 STT)** | **Tier C (GPU Worker STT)** | **Tier E (Primary Cloud STT)** | **Tier E (Alternative Cloud STT)** |

---

### 3.2 Text-to-Speech (TTS) Engines

| Metric / Feature | Piper (Offline ONNX) | Kokoro-82M (Offline) | Cartesia Sonic-3.6 (Cloud) | ElevenLabs Flash / Turbo v2.5 |
| :--- | :---: | :---: | :---: | :---: |
| **License / Model** | MIT (Open Source) | Apache 2.0 (Weights & Code) | Commercial Cloud API | Commercial Cloud API |
| **Time-To-First-Audio (TTFA)**| **60–110 ms** | **150–250 ms** | **90–140 ms** | 180–280 ms |
| **Voice Naturalness & Cadence**| Functional / Robotic | **High / Expressive** | **Hyper-Realistic (State-Space)** | **Industry Benchmark** |
| **Hardware Required** | Ultra-low CPU ($< 0.2\text{ OCPU}$) | Low CPU or GPU | Zero Local Compute | Zero Local Compute |
| **RAM Footprint** | $< 100\text{ MB}$ | $\approx 400\text{ MB}$ | Zero | Zero |
| **Streaming Output** | PCM 16/22kHz raw chunks | PCM 24kHz raw chunks | WebSocket PCM/mu-law 8/24kHz | WebSocket MP3/PCM chunks |
| **Unit Cost** | **$0.00 (Self-Hosted)** | **$0.00 (Self-Hosted)** | $\approx \$0.038 / 1\text{k chars}$ (~$0.014/min) | $\approx \$0.08 / 1\text{k chars}$ (~$0.030/min) |
| **Nexus Classification** | **Tier B (Fallback Local TTS)**| **Tier B/C (Primary Local TTS)**| **Tier E (Primary Cloud TTS)** | **Tier E (High-Expressive TTS)** |

---

### 3.3 Cascaded Pipeline vs. Native Speech-to-Speech (S2S)

```
CASCADED PIPELINE (Modular, Highly Configurable)
[Audio In] -> [STT: ~180ms] -> [LLM First Token: ~250ms] -> [TTS First Chunk: ~120ms] -> [Audio Out]
TOTAL GLASS-TO-GLASS LATENCY: ~550 - 750 ms

NATIVE SPEECH-TO-SPEECH (End-to-End Multimodal)
[Audio In] -> [Realtime Audio-to-Audio Model: ~350ms] -> [Audio Out]
TOTAL GLASS-TO-GLASS LATENCY: ~350 - 450 ms
```

- **Cascaded Advantages:** Total control over model choice (e.g. Claude 3.5 Sonnet or Gemini 1.5 Pro for deep reasoning), deterministic tool execution, easy prompt inspection, and significantly lower token cost.
- **S2S Advantages:** Unprecedented responsiveness, natural conversational interruptions, human-like vocal inflection, laughter, and emotional tone matching.
- **Nexus Strategy:** The Voice Agent Service supports **both modes** via the Central Model Manager, allowing tenants to configure whether an agent runs in Cascaded Mode (standard business/support agents) or S2S Mode (executive concierges and VIP interactions).

---

## 4. Telephony Provider Comparison: Exotel vs. Twilio

| Feature / Metric | Twilio Voice | Exotel Voice |
| :--- | :--- | :--- |
| **Global Reach** | 180+ countries; global phone numbers. | India, Indonesia, Singapore, Middle East. |
| **Interconnect Architecture** | Twilio Media Streams (WebSocket) + Elastic SIP. | SIP Trunking + Call Leg Bridging REST APIs. |
| **Latency from India** | Higher (traffic routes to Singapore or US/EU edge). | **Very Low** (Direct interconnect with Indian telcos). |
| **Indian Regulatory Compliance**| Requires separate manual carrier approvals. | **Native TRAI, DLT, and NCPR/NDNC scrub APIs.** |
| **Telephony Cost (India)** | $\approx \$0.018 - \$0.024 / \text{min}$ ($\approx \text{₹}1.50 - \text{₹}2.00$) | **$\approx \text{₹}0.50 - \text{₹}0.90 / \text{min}$ (60% cheaper in India)** |
| **Telephony Cost (US/EU)** | **$\approx \$0.014 / \text{min}$ (Highly cost effective)** | Not applicable (outside regional focus). |
| **Nexus Integration Role** | **Default Global Telephony Gateway.** | **Default Telephony Gateway for Indian Enterprise.** |

---

## 5. Economic & Total Cost of Ownership (TCO) Analysis

For an exhaustive mathematical derivation, sensitivity ranges, and pricing sources, refer to the full dedicated report: [docs/ecosystem/voice-agent-cost-model.md](voice-agent-cost-model.md).

We summarize the verified monthly operating expenditure across three core volume tiers:
- **Scenario 1:** $100$ call hours / month ($6,000\text{ minutes}$).
- **Scenario 2:** $1,000$ call hours / month ($60,000\text{ minutes}$).
- **Scenario 3:** $10,000$ call hours / month ($600,000\text{ minutes}$).

### Verified Unit Assumptions (per call minute):
- **Telephony (Twilio US Blended):** $\$0.01525 / \text{min}$ ($0.014$ outbound, $0.0085$ inbound, $0.004$ Media Streams).
- **Streaming STT (Deepgram Nova-3):** $\$0.0077 / \text{min}$ (Pay-as-you-go) down to $\$0.0050 / \text{min}$ (Growth tier).
- **Streaming TTS (Cartesia Sonic-3.6):** $\$0.038 / 1\text{k chars}$ ($\approx \$0.01425 / \text{call min}$ assuming $375\text{ chars/min}$).
- **Fast Reasoning LLM (Claude 3.5 Haiku):** $\approx \$0.0040 / \text{call min}$ (with prompt caching).
- **Managed Platform Markup (Vapi / Retell):** Flat $\$0.0500 / \text{min}$ ($3.00/hour).

---

### Verified Monthly TCO Comparison Table

```
+---------------------------------------------------------------------------------------------------+
|                                  MONTHLY TCO COMPARISON (USD)                                     |
+---------------------+-------------------------------+--------------------+------------------------+
| Call Volume Tier    | Model A: Managed Platform     | Model B: Nexus     | Model C: Nexus         |
|                     | (Vapi / Retell AI)            | (Hybrid Architecture)| (100% Self-Hosted)   |
+---------------------+-------------------------------+--------------------+------------------------+
| 100 Hours / Month   | $552.20                       | $267.20            | $131.50                |
| (6,000 minutes)     | ($0.0920 / min)               | ($0.0445 / min)    | ($0.0219 / min)        |
| Net Monthly Savings | Baseline                      | **$285.00 (51.6%)**| **$420.70 (76.2%)**    |
+---------------------+-------------------------------+--------------------+------------------------+
| 1,000 Hours / Month | $5,492.00                     | $2,537.00          | $1,160.00              |
| (60,000 minutes)    | ($0.0915 / min)               | ($0.0423 / min)    | ($0.0193 / min)        |
| Net Monthly Savings | Baseline                      | **$2,955.00 (53.8%)**| **$4,332.00 (78.9%)**|
| Net Annual Savings  | Baseline                      | **$35,460 / year** | **$51,984 / year**     |
+---------------------+-------------------------------+--------------------+------------------------+
| 10,000 Hours / Month| $50,480.00                    | $20,660.00         | $8,660.00              |
| (600,000 minutes)   | ($0.0841 / min)               | ($0.0344 / min)    | ($0.0144 / min)        |
| Net Monthly Savings | Baseline                      | **$29,820.00 (59.1%)**| **$41,820.00 (82.8%)**|
| Net Annual Savings  | Baseline                      | **$357,840 / year**| **$501,840 / year**    |
+---------------------+-------------------------------+--------------------+------------------------+
```

### Key Economic Takeaways:
1. **Mathematical Derivation of Savings:** The $\approx \$29,820/\text{month}$ savings at $10,000\text{ hours}$ in Hybrid mode is directly derived from eliminating the $\$0.05/\text{minute}$ managed platform markup ($600,000 \times \$0.05 = \$30,000.00$) minus the minimal compute cost ($\$180.00/\text{month}$) of hosting the Tier B LiveKit gateway cluster.
2. **Data Sovereignty Advantage:** Self-hosting ensures customer call audio, biometric voiceprints, and transcripts are never exposed to third-party intermediary platforms.


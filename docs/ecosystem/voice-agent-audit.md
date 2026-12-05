# AI Voice Agent Ecosystem Audit: Technical & Capability Assessment

## 1. Executive Summary

As part of the **Nexus Agent Platform** expansion into real-time voice and conversational telephony, this audit evaluates the modern voice AI ecosystem across four architectural layers:
1. **Agent Orchestration Frameworks:** LiveKit Agents, Pipecat, Vapi, and Retell AI.
2. **Speech-to-Text (STT) Engines:** Open-source streaming engines (`sherpa-onnx`, `faster-whisper`, `vosk`) versus hosted APIs (`Deepgram Nova-2/3`, `AssemblyAI`).
3. **Text-to-Speech (TTS) Engines:** Open-source neural synthesizers (`Piper`, `Kokoro-82M`, `MeloTTS`) versus ultra-low-latency streaming APIs (`Cartesia Sonic`, `ElevenLabs Turbo v2.5`).
4. **Speech-to-Speech (S2S) End-to-End Models:** Native audio-to-audio foundation models (`OpenAI Realtime API`, `Google Gemini 2.0 Flash Multimodal Live`, `Ultravox`).
5. **Telephony & Carrier Integrations:** Twilio (Global, Programmable Voice, Media Streams) and Exotel (India/SE Asia, DLT/TRAI regulatory compliance, SIP Trunking).

Our evaluation balances **glass-to-glass conversational latency** ($< 800\text{ ms}$ target), **open-source self-hostability**, **telephony protocol compatibility** (SIP, RTP, WebRTC, WebSocket), and **resource efficiency** on constrained cloud infrastructure (Oracle ARM64: 2 OCPU, 12 GB RAM).

---

## 2. Voice Agent Frameworks Comparison

```
+--------------------------------------------------------------------------------------------------------------------------+
|                                    VOICE AGENT FRAMEWORK AUDIT SUMMARY                                                   |
+---------------------+-------------------+---------------------+-------------------------+--------------------------------+
| Framework / Engine  | License / Model   | Architecture        | Telephony Interconnect  | Self-Hosting Feasibility       |
+---------------------+-------------------+---------------------+-------------------------+--------------------------------+
| LiveKit Agents      | Apache 2.0        | Distributed WebRTC  | Native SIP Participant  | High (Go SFU + Python/Node     |
|                     | (Open Source)     | SFU + Agent Worker  | (Twilio, Exotel, Telnyx)| worker containers)             |
+---------------------+-------------------+---------------------+-------------------------+--------------------------------+
| Pipecat             | BSD-2-Clause      | Modular Pipeline    | WebSockets (Twilio MS), | High (Pure Python framework;   |
|                     | (Open Source)     | (Frames & Services) | Daily WebRTC, LiveKit   | flexible container deployment) |
+---------------------+-------------------+---------------------+-------------------------+--------------------------------+
| Vapi                | Proprietary SaaS  | Managed Cloud       | Twilio, Vonage, Custom  | Impossible (Closed-source      |
|                     | (Commercial API)  | Black-Box Pipeline  | SIP Trunks (BYOT)       | vendor platform; $0.05/min fee)|
+---------------------+-------------------+---------------------+-------------------------+--------------------------------+
| Retell AI           | Proprietary SaaS  | Managed Cloud       | Twilio, Custom SIP      | Impossible (Closed-source      |
|                     | (Commercial API)  | Turn-Key Agent API  | Trunks, Phone Numbers   | vendor platform; $0.05-0.12/m) |
+---------------------+-------------------+---------------------+-------------------------+--------------------------------+
```

### 2.1 LiveKit Agents (`livekit/agents`, `livekit/livekit-server`)
- **License:** Apache 2.0 (Both the LiveKit WebRTC SFU Server and the Agent Framework).
- **Core Architecture:**
  - **LiveKit Server:** High-performance Go-based WebRTC SFU handling audio/video routing, DTLS-SRTP encryption, and adaptive bitrate.
  - **LiveKit SIP Gateway:** Bridges standard SIP trunks (Twilio Elastic SIP, Exotel SIP, Asterisk/FreeSWITCH) directly into WebRTC rooms as virtual participants.
  - **LiveKit Agents SDK (`livekit-agents` in Python/Node):** Runs as worker processes that subscribe to room audio tracks, handle Voice Activity Detection (Silero VAD), stream to STT, query LLMs, and push synthesized audio back into the WebRTC room.
  - Supports both **Cascaded Pipelines** (STT $\to$ LLM $\to$ TTS) and **End-to-End Realtime Models** (OpenAI Realtime API, Gemini Multimodal Live API).
- **Pros:**
  - Truly open-source with no artificial self-hosting limits.
  - Native WebRTC provides sub-50ms network jitter buffer, ideal for browser clients and mobile apps.
  - Built-in SIP participant allows seamless inbound/outbound PSTN calling via Exotel and Twilio.
  - Worker pool architecture with automatic load balancing and worker discovery.
- **Cons:**
  - Running LiveKit Server requires exposing a range of UDP ports (RTC ports `50000-60000`) and configuring STUN/TURN, which requires public IP configuration.
  - Agent workers must run in an environment with sufficient network bandwidth and low jitter.
- **Nexus Verdict:** **Primary recommended framework for self-hosted voice infrastructure.**

---

### 2.2 Pipecat (`pipecat-ai/pipecat`)
- **License:** BSD-2-Clause.
- **Core Architecture:**
  - Designed around a **Frame Processing Pipeline**: Audio/text frames pass through a linear or branching directed graph of services:
    `Transport Input -> VAD -> STT -> LLM Context Aggregator -> LLM Service -> TTS Service -> Transport Output`.
  - Transport agnostic: Out-of-the-box support for Daily WebRTC, WebSocket (Twilio Media Streams), LiveKit WebRTC, and local soundcard (for testing).
  - Exceptionally rich ecosystem of service integrations: Deepgram, Whisper, Cartesia, ElevenLabs, OpenAI, Anthropic, Gemini, Groq, Azure, AWS.
  - Built-in interruption handler: Automatically flushes downstream queues when user speech is detected mid-turn.
- **Pros:**
  - Pure Python, modular, lightweight, and cleanly designed.
  - Direct integration with Twilio Media Streams over WebSockets without needing a full WebRTC SFU or SIP gateway.
  - Clean separation of concerns; easy to inject custom Nexus MCP tools and function calls mid-stream.
- **Cons:**
  - Relies on external WebRTC transport (such as Daily.co or LiveKit) for browser endpoints, or raw WebSockets for telephony.
  - Does not bundle its own SIP server; requires external SIP-to-WebSocket termination (e.g. Twilio Media Streams or FreeSWITCH).
- **Nexus Verdict:** **Primary recommended framework for modular Python pipelines and direct WebSocket telephony bridges.**

---

### 2.3 Vapi (`vapi.ai`)
- **License:** Proprietary SaaS.
- **Model:** Fully managed voice orchestrator. Provides REST APIs, Web SDKs, and pre-built telephony connections.
- **Pricing:** $\$0.05/\text{minute}$ platform orchestration fee **plus** underlying provider fees (Deepgram STT $\sim\$0.0077/\text{min}$, LLM tokens, ElevenLabs/Cartesia TTS $\sim\$0.02-0.08/\text{min}$, telephony $\sim\$0.015/\text{min}$). Total cost typically ranges from $\$0.10$ to $\$0.22/\text{minute}$.
- **Capabilities:** Built-in VAD, barge-in, function calling webhooks, call recording, transcription, and analytics.
- **Drawbacks for Nexus:**
  - Closed-source: Cannot be self-hosted, creating total dependency on an external vendor.
  - Data privacy: Call audio and transcripts transit through Vapi's servers, conflicting with strict data residency and on-premise enterprise deployments.
  - Pricing penalty: $\$0.05/\text{min}$ platform fee adds significant cost at volume ($3,000/month for 1,000 call hours).
- **Nexus Verdict:** **Not adopted as core runtime. Supported only as an optional external adapter for users already on Vapi.**

---

### 2.4 Retell AI (`retellai.com`)
- **License:** Proprietary SaaS.
- **Model:** Managed conversational voice engine with proprietary latency optimizations (claims $< 600\text{ ms}$ response times).
- **Pricing:** $\$0.08/\text{minute}$ (bundled with standard LLM/TTS) or $\$0.05/\text{minute}$ (Bring Your Own Keys).
- **Capabilities:** Turn detection, conversational state machine editor, inbound/outbound phone provisioning via Twilio, web call widget.
- **Drawbacks for Nexus:** Same fundamental limitations as Vapi: closed-source, proprietary vendor lock-in, recurring per-minute platform costs, and zero self-hosting capability.
- **Nexus Verdict:** **Evaluated for architectural benchmarking; not selected for core platform foundation.**

---

## 3. Speech-to-Text (STT) Engines Audit

Conversational voice agents require **continuous streaming ASR** with partial transcription results and low Word Error Rates (WER), specifically under background noise and telephone audio codecs (8kHz G.711 $\mu$-law / A-law).

| Engine | Type | Latency | Multilingual | Resource Footprint | Self-Hosting Assessment |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **`sherpa-onnx`** (Next-gen Kaldi) | Open Source (Apache 2.0) | **100–180 ms** | Good (Zipformer models: EN, ZH, DE, FR) | **Low** (Runs on CPU/ARM64, $< 250\text{ MB}$ RAM) | **Outstanding for local offline STT.** Sub-200ms streaming on CPU without GPU. |
| **`faster-whisper`** (CTranslate2) | Open Source (MIT) | 400–900 ms | Exceptional (99+ languages) | **Med–High** (Needs 1–2 CPU cores or GPU for fast inference) | Chunked streaming required; higher latency than Zipformer, but superior multilingual vocabulary. |
| **`Vosk`** (Kaldi-based) | Open Source (Apache 2.0) | 150–250 ms | Moderate | **Low** ($< 150\text{ MB}$ RAM on CPU) | Excellent lightweight offline engine; vocabulary adaptation requires custom language model graphs. |
| **Deepgram Nova-3 / Flux** | Hosted API | **120–200 ms** | Strong (30+ languages) | Zero local compute | **Best-in-class cloud streaming STT.** Ultra-low latency, conversational turn awareness (Flux), robust on 8kHz telephony. Cost: $\sim\$0.0050-\$0.0077/\text{min}$. |
| **Whisper Streaming API** (Groq / Cloud) | Hosted API | 250–400 ms | Exceptional | Zero local compute | Very high accuracy; cost-effective on Groq LPUs. |

---

## 4. Text-to-Speech (TTS) Engines Audit

Streaming conversational TTS requires **Time-To-First-Audio (TTFA)** under $250\text{ ms}$, chunked streaming playback over WebRTC/WebSocket, and natural conversational cadence.

| Engine | Type | TTFA Latency | Voice Quality | Resource Footprint | Self-Hosting Assessment |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **`Piper`** (ONNX-based) | Open Source (MIT) | **60–120 ms** | Clean, intelligible, slightly robotic | **Very Low** ($< 100\text{ MB}$ RAM, sub-100ms on ARM64 CPU) | **Optimal local self-hosted TTS** for low-resource environments. Runs cleanly on Oracle ARM64. |
| **`Kokoro-82M`** (StyleTTS2 variant)| Open Source (Apache 2.0) | **150–280 ms** | Very natural, expressive | **Low–Med** (82M params, runs on CPU or GPU) | **Top-tier open-source quality.** Exceptional naturalness for an 82M model. Supports EN and initial multilingual. |
| **`MeloTTS` / `XTTS v2`** | Open Source (MIT / Coqui CPML) | 400–800 ms | High (voice cloning) | **High** (Requires dedicated GPU) | Too slow for sub-second conversational turns unless run on high-end GPU with speculative decoding. |
| **Cartesia Sonic** | Hosted API | **90–150 ms** | Hyper-realistic, state-space model | Zero local compute | **Industry benchmark for cloud TTS latency.** Sub-100ms TTFA, natural conversational fillers. Cost: $\sim\$0.015-\$0.03/\text{min}$. |
| **ElevenLabs Turbo v2.5** | Hosted API | 200–300 ms | Industry-standard expressiveness | Zero local compute | Superb voice naturalness, emotional range. Cost: $\sim\$0.04-\$0.08/\text{min}$. |

---

## 5. End-to-End Speech-to-Speech (S2S) Models Audit

End-to-end models eliminate the cascaded pipeline (STT $\to$ LLM $\to$ TTS) by processing audio tokens directly into audio tokens, preserving tone, laughter, emotion, and vocal nuances.

| Model / API | Architecture | Latency | Capabilities | Licensing / Cost | Nexus Assessment |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **OpenAI Realtime API** (`gpt-4o-realtime-preview`) | Bidirectional WebSocket / WebRTC | **300–500 ms** | Native audio reasoning, emotion, instant interruption, tool calling | Proprietary Cloud API; $\$0.06/\text{min}$ input, $\$0.24/\text{min}$ output | Groundbreaking responsiveness, but expensive for high-volume call centers. Supported via Central Model Manager. |
| **Gemini 2.0 Flash Multimodal Live** | Bidirectional WebSocket | **350–550 ms** | Multimodal audio+vision in, audio out, low latency | Proprietary Cloud API; significantly lower cost than OpenAI | Ideal cloud S2S option. Direct integration with Google ecosystem. |
| **Ultravox** (Fixie.ai) | Open Weights (Apache 2.0) | 250–400 ms (on GPU) | Llama-3 / Mistral backbone with Whisper encoder | Open weights; self-hostable on Tier C GPU | Outstanding open-source candidate for private, enterprise-controlled S2S deployment. |

---

## 6. Telephony Integration: Exotel vs. Twilio

Telephony carriers provide Public Switched Telephone Network (PSTN) connectivity, Direct Inward Dialing (DID) numbers, and SIP trunks.

```
                                  +------------------------------------+
                                  |    TELEPHONY CARRIER COMPARISON    |
+---------------------------------+------------------------------------+------------------------------------+
| Parameter                       | Twilio                             | Exotel                             |
+---------------------------------+------------------------------------+------------------------------------+
| Primary Geographic Focus        | Global (US, EU, LatAm, APAC)       | India, Southeast Asia, Middle East |
+---------------------------------+------------------------------------+------------------------------------+
| Telephony Interconnect Methods  | - Twilio Media Streams (WebSocket) | - SIP Trunking (to LiveKit/PBX)    |
|                                 | - Elastic SIP Trunking             | - Voice APIs (Call bridging/legs)  |
|                                 | - Programmable Voice (TwiML)       | - Applet Flow Webhooks             |
+---------------------------------+------------------------------------+------------------------------------+
| Regulatory Compliance           | - STIR/SHAKEN (US FCC)             | - TRAI (India Telecom Reg Authority|
|                                 | - 10DLC Brand/Campaign (US)        | - DLT Registration (Entity/Header) |
|                                 | - GDPR (Europe)                    | - NDNC (National Do Not Call) Scrub|
+---------------------------------+------------------------------------+------------------------------------+
| Audio Codec & Format            | G.711 mu-law, 8000Hz, 8-bit mono   | G.711 A-law / mu-law, 8000Hz       |
+---------------------------------+------------------------------------+------------------------------------+
| Outbound Cost Benchmark         | ~$0.014 - $0.022 / min (US/EU)     | ~INR 0.50 - 0.90 / min (India)     |
|                                 | (~INR 1.20 - 1.85 / min)           | (Significantly lower in India)     |
+---------------------------------+------------------------------------+------------------------------------+
| Best Used In Nexus For          | Global deployments, US/EU numbers, | Domestic Indian enterprise calling,|
|                                 | instant Twilio Media Stream tests  | DLT-compliant CRM & support bots   |
+---------------------------------+------------------------------------+------------------------------------+
```

### Detailed Regulatory Analysis for Exotel (India):
- **DLT (Distributed Ledger Technology):** Mandatory registration of enterprise identity, sender headers, and telemarketing consent templates on blockchain portals (e.g. Jio, Airtel, Vodafone DLT).
- **NDNC / Do-Not-Call Registry:** Voice agents placing automated outbound calls must scrub lead lists against the National Customer Preference Register (NCPR) to avoid severe TRAI fines and telecom disconnection.
- **Calling Time Window:** Outbound promotional calling restricted strictly to **09:00 AM – 09:00 PM** local Indian Standard Time (IST).

---

## 7. Strategic Recommendation for Nexus Agent Platform

Based on our multi-layer audit, we recommend a **Hybrid Open-Source Core with Pluggable Cloud Fallbacks**:

1. **Voice Agent Engine Core:** Adopt a dual-engine architecture:
   - **`LiveKit Agents` (Apache 2.0)** as the primary enterprise WebRTC & SIP gateway infrastructure (for multi-tenant browser voice and high-throughput SIP trunks).
   - **`Pipecat` (BSD-2-Clause)** as the modular Python streaming pipeline (for rapid prototyping, direct Twilio Media Streams, and custom audio filters).
2. **STT Selection:**
   - **Default Cloud:** `Deepgram Nova-3` & `Deepgram Flux` (best-in-class latency and conversational turn detection).
   - **Default Self-Hosted:** `sherpa-onnx` (sub-180ms streaming Zipformer on ARM64 CPU) and `faster-whisper` (on Tier C GPU).
3. **TTS Selection:**
   - **Default Cloud:** `Cartesia Sonic-3.6` (sub-100ms TTFA, state-space model) and `ElevenLabs Flash / Turbo v2.5`.
   - **Default Self-Hosted:** `Kokoro-82M` (Apache 2.0, high naturalness) and `Piper` (ultra-low CPU overhead on Tier A/B).
4. **Telephony Providers:**
   - Dual-adapter architecture supporting **Twilio** (Global) and **Exotel** (India/SE Asia) managed via the Nexus Credential Vault.


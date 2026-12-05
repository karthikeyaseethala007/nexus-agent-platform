# Capability Matrix & Deployment Classification — Nexus Agent Platform

This document categorizes all capabilities across the **14 Nexus Capability Families**, mapping candidate tools, exposed interfaces, resource footprints, and deployment tiers.

---

## 1. Deployment Tier Definitions

To protect the **Oracle Cloud Always Free ARM64 server (2 OCPU, up to 12 GB RAM)** from CPU/GPU starvation or memory exhaustion, all capabilities are classified into one of six operational tiers:

- **Tier A (Developer Workstation Only):** Tools requiring local interactive desktop environments, local GPU, or local browser GUIs.
- **Tier B (Oracle ARM64 Server Compatible):** Lightweight services, headless container tools, and orchestration workflows running reliably within the 2 OCPU / 12 GB RAM envelope.
- **Tier C (Separate Worker Required):** Heavy compute workloads (Blender Cycles GPU rendering, high-resolution video composition, local whisper transcription) dispatched to dedicated secondary workers or workstations.
- **Tier D (External Cloud Service Required):** Capabilities delegating execution to hosted cloud infrastructure (e.g. cloud browsers, remote render farms).
- **Tier E (Requires Paid Subscription / API):** Capabilities requiring external third-party API credentials (OpenAI, Anthropic, ElevenLabs, Twilio).
- **Tier F (Not Currently Suitable):** Tools with critical security vulnerabilities, unmitigated cookie harvesting, or incompatible commercial licenses.

---

## 2. 14 Capability Families Matrix

| # | Capability Family | Primary Candidates Evaluated | Exposed Tools / Interfaces | Resource Profile | Deployment Tier | Adoption Decision |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **1** | **Research & Knowledge** | `PaperOrchestra`, `Agent-Reach` (Adapted), Tavily/Exa APIs | Web research, arXiv paper ingestion, citation analysis, document chunking | Low CPU, 256 MB RAM | **Tier B & E** | **Adopt PaperOrchestra pipeline logic under sandbox; use cloud search APIs.** |
| **2** | **Browser & Computer Use** | `playwright-mcp`, `browser-use`, `Agent-Reach` (Upstream) | Headless page navigation, structured accessibility snapshots, element interaction | Med CPU, 512 MB–1 GB RAM | **Tier B (Playwright MCP) / Tier C (Browser Use Vision)** | **Adopt Playwright MCP for core server; isolate vision browser-use to separate worker.** |
| **3** | **Social Media Management** | `instagram-agent` (NateGold), `instagram-agent-skill` (Jeet1309) | Reel scripting, hook scoring, caption formatting, carousel planning, humanizer | Low CPU, 128 MB RAM | **Tier B** | **Adopt NateGold's human-in-the-loop skills; reject unverified automated DM scripts.** |
| **4** | **Image Generation & Editing** | Flux, Stable Diffusion, Recraft API, DALL-E 3 | Text-to-image, inpainting, style transfer, thumbnail composition | High GPU (local) or API | **Tier D & E** | **Rely on cloud image generation APIs for Day-1; delegate local SD to Tier C worker.** |
| **5** | **Video Generation & Editing** | `video-production-master`, `smashcut`, `hyperframes`, `remotion` | Multi-track timeline assembly, transition pacing, audio muxing, FFmpeg cut/encode | High CPU / RAM for rendering | **Tier B (Routing/Scripts) / Tier C (FFmpeg Rendering)** | **Adopt video-production-master + smashcut; use HyperFrames (Apache 2.0) as default.** |
| **6** | **Motion Graphics** | `motionmaxxing`, `hyperframes`, GSAP | Kinetic typography, easing curves, SVG path morphing, lower-third overlays | Med CPU, 512 MB RAM | **Tier B** | **Adopt motionmaxxing design rules and HyperFrames GSAP timeline modules.** |
| **7** | **Blender & 3D Production** | `blendrelay-mcp`, `blender-production`, Blender 4.5+ | Procedural Python modeling, mesh inspection, scene lighting, camera paths | High CPU / GPU for Cycles | **Tier B (MCP Gateway) / Tier C (Blender Worker)** | **Deploy BlendRelay MCP on worker; orchestrate scene scripts from Nexus server.** |
| **8** | **Interactive 3D Websites** | `three.js`, `react-three-fiber` | WebGL canvas rendering, glTF/GLB asset loading, orbit controls, responsive layout | Client-side runtime | **Tier B (Code Generation)** | **Nexus agents generate production React/Three.js code deploying to static hosts.** |
| **9** | **Voice & Audio** | `earshot`, `voicestudio`, ElevenLabs, Deepgram | Text-to-speech, voice cloning, audio listening/critique, foley SFX, soundtrack mux | Med CPU / GPU (local TTS) or API | **Tier B (Earshot SFX / APIs) / Tier C (Local VoiceStudio)** | **Adopt Earshot SFX + VoiceStudio MCP; fallback to cloud TTS on constrained hosts.** |
| **10** | **Coding & Software Dev** | Antigravity Engine, Claude Code patterns, Tree-sitter | Code synthesis, refactoring, test generation, schema migrations, Git automation | Med CPU, 512 MB RAM | **Tier B** | **Core platform strength; executed via modular agent templates and sandboxes.** |
| **11** | **Document Generation** | `PaperOrchestra`, LaTeX, Typst, Pandoc | Multi-agent paper drafting, LaTeX compiling, table extraction, PDF export | Med CPU, 512 MB RAM | **Tier B** | **Adopt PaperOrchestra multi-agent drafting; run LaTeX compiler in container sandbox.** |
| **12** | **Business & Automation** | n8n Community Edition, Webhooks | Scheduled cron jobs, webhook intake, CRM integration, database synchronizers | Med CPU, 1.5 GB RAM | **Tier B** | **Day-1 Core spine of the platform.** |
| **13** | **Communication & Telephony (AI Voice Agent)** | `LiveKit Agents`, `Pipecat`, `Twilio`, `Exotel`, `Deepgram`, `Cartesia`, `sherpa-onnx`, `Piper`, `Kokoro-82M` | Inbound/outbound phone calling, real-time streaming STT/TTS, VAD/interruption, mid-call MCP tools, human handoff, call recording/transcription | Low–Med CPU (Cloud APIs) / GPU for local neural STT/TTS | **Tier B (Pipecat/LiveKit Gateway) / Tier C (Local Speech Worker) / Tier E (Carrier APIs)** | **Adopt LiveKit Agents (Apache 2.0) & Pipecat (BSD-2) as dual core engines; integrate Twilio & Exotel; reject proprietary Vapi/Retell.** |
| **14** | **Testing & Debugging** | `skillspector`, Playwright test runner, Diagnostic Agent | Static skill scanning, synthetic error reproduction, diff generation, patch harness | Med CPU, 512 MB RAM | **Tier B** | **Adopt SkillSpector for CI/tool gates; build Phase 6 diagnostic agent.** |

---

## 3. Worker Separation Architecture: Control Plane vs. Execution Plane

```mermaid
graph TD
    subgraph ControlPlane ["Nexus Control Plane (Oracle Cloud ARM64: 2 OCPU, 12 GB RAM)"]
        N8N["n8n Orchestration Spine"]
        MM["AI Model Manager"]
        REG["Capability Registry"]
        MEM["PostgreSQL 16 + pgvector"]
        SUPER["Supervisor Agent"]
        INGRESS["Caddy / Cloudflare Ingress"]
    end

    subgraph SandboxedLocal ["Tier B Local Sandbox (Server Container)"]
        PW_MCP["Playwright MCP (Headless Web)"]
        EAR_SFX["Earshot SFX Generator"]
        CODE_GEN["Code & Doc Generators"]
        VOICE_GATEWAY["Voice Agent Gateway\n(Pipecat / LiveKit Bridge)"]
    end

    subgraph HeavyWorkers ["Tier C Dedicated Workers (Workstation / Cloud GPU)"]
        BLEND_WORKER["Blender 4.5 Cycles Worker\n(BlendRelay MCP)"]
        VIDEO_WORKER["Video Rendering Farm\n(FFmpeg / Remotion / HyperFrames)"]
        LOCAL_TTS["Local VoiceStudio TTS / GPU Clone"]
        LOCAL_SPEECH["Local Neural Speech Worker\n(faster-whisper / Kokoro / Ultravox)"]
    end

    subgraph CloudServices ["Tier D & E External Cloud APIs"]
        LLM_APIS["Cloud LLMs (Anthropic, OpenAI, Gemini)"]
        VOX_APIS["Telephony & Speech APIs\n(Twilio, Exotel, Deepgram, Cartesia)"]
        SEARCH_APIS["Web Search (Tavily / Exa)"]
    end

    SUPER --> N8N
    N8N <--> SandboxedLocal
    N8N <--> HeavyWorkers
    MM --> CloudServices
```

### Architectural Safeguard
The **Control Plane** strictly orchestrates, plans, verifies, and stores state. Compute-heavy operations (Blender Cycles 4K frame bakes, 60fps video transcoding, local neural speech-to-text, and local voice model fine-tuning) are offloaded to **Tier C Workers**, preventing server crashes or CPU starvation on the Always Free instance. Real-time streaming voice sessions utilize **Tier B Gateways** (for lightweight WebSocket bridging to cloud APIs) or **Tier C GPU Workers** (for offline neural models).


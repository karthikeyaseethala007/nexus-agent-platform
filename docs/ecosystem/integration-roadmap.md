# Nexus Agent Platform: Capability Integration Roadmap

## 1. Executive Summary

This roadmap establishes the phased integration strategy for adopting external open-source capabilities into the **Nexus Agent Platform**. Based on our rigorous multi-repository audit, SkillSpector static security analysis, and licensing inventory, we define a lean, phased path forward that prioritizes platform stability, zero license contamination, and strict containment on constrained cloud infrastructure (2 OCPU, 12 GB RAM).

```
+-----------------------------------------------------------------------------------+
|                        NEXUS CAPABILITY ADOPTION ROADMAP                          |
+-----------------------------------------------------------------------------------+
                                         |
                                         v
+-----------------------------------------------------------------------------------+
| PHASE 1: FOUNDATION & SECURITY BASELINE (CURRENT)                                 |
| - Architecture & Ecosystem Audit (All 18 Repositories Analyzed)                   |
| - SkillSpector CLI v2.12.0 Deployed in Isolated Environment                       |
| - Capability Manifest Schema Defined (`capability-manifest.schema.json`)          |
| - Execution Tier Model Established (Tier A Control, Tier B Sandbox, Tier C GPU)   |
+-----------------------------------------------------------------------------------+
                                         |
                                         v
+-----------------------------------------------------------------------------------+
| PHASE 2: AGENT RUNTIME & "THE CORE SEVEN" INTEGRATION SET                          |
| - Nexus Supervisor State Machine & Capability Registry Implementation             |
| - Playwright MCP Container Integration (`microsoft/playwright-mcp`)               |
| - Video & Motion Graphics Engine (`heygen-com/hyperframes` - Apache 2.0)          |
| - Headless 3D & Blender RPC Bridge (`blendrelay-mcp` + `blender-production`)      |
| - Voice & Sound Design Pipeline (`voicestudio` MCP + `earshot`)                   |
| - Human-Approved Social Strategy (`nategoldai/instagram-agent`)                   |
| - Conversational Voice Agent Gateway (`pipecat-ai/pipecat` + `livekit/agents`)    |
+-----------------------------------------------------------------------------------+
                                         |
                                         v
+-----------------------------------------------------------------------------------+
| PHASE 3: DISTRIBUTED WORKER INFRASTRUCTURE & TELEPHONY EXPANSION                  |
| - nexus-browser-runner (Clean-room, secure containerized Agent-Reach redesign)    |
| - Exotel SIP Gateway & Indian Telephony (TRAI/DLT/NDNC Compliance Scrubbing)      |
| - Offline Neural Speech Workers (sherpa-onnx on CPU, Kokoro-82M & faster-whisper) |
| - Tier C Remote GPU Worker Daemon (mTLS job queue for Blender, FFmpeg & Audio)    |
| - Interactive Web 3D Generator (Three.js & React Three Fiber asset pipeline)      |
| - Hardened Academic Document Sandbox (`Ar9av/PaperOrchestra` containerization)    |
+-----------------------------------------------------------------------------------+
                                         |
                                         v
+-----------------------------------------------------------------------------------+
| PHASE 4: AUTONOMOUS CREATIVE STUDIO & SOCIAL OPERATIONS                           |
| - Automated Multi-Agent Jury & Multimodal QA Validation System                    |
| - Automated Multi-Format Content Repurposing (YouTube Master -> Reels / Shorts)   |
| - Commercial Plugin Marketplace (Optional Remotion Commercial Extension)          |
+-----------------------------------------------------------------------------------+
```

---

## 2. The Smallest Recommended Initial Integration Set ("The Core Seven")

To maximize capability while minimizing operational complexity, resource overhead, and security exposure, we recommend integrating the following **seven foundational capabilities** as the initial core set:

| Priority | Capability / Tool | Source Repository | License | SkillSpector Risk | Primary Function |
| :---: | :--- | :--- | :---: | :---: | :--- |
| **1** | **Master Workflow Router & Blender Automation** | `mikmidhun123/video-production-master` + `per-simmons/blender-production` | MIT | **11 / 100 (LOW)**<br>44 / 100 (MED) | Master video pipeline coordination; structured Python probes and headless Blender test runners. |
| **2** | **Isolated Browser Automation** | `microsoft/playwright-mcp` | Apache 2.0 | Clean | Enterprise-grade, officially maintained headless browser MCP tool for web research and testing. |
| **3** | **Blender 4.5+ Real-Time RPC Bridge** | `shefq/blendrelay-mcp` | MIT | Clean | Zero-bloat, direct WebSocket RPC interface for dynamic 3D scene generation and camera control. |
| **4** | **Unencumbered Video Composition Engine** | `heygen-com/hyperframes` | Apache 2.0 | **Clean Core** | Declarative, code-based video animation engine with zero commercial licensing restrictions. |
| **5** | **Safe Social Strategy & Copywriting** | `nategoldai/instagram-agent` | MIT | **36 / 100 (MED)** | Human-approved content planning, caption formatting, and engagement strategy without automated scraping. |
| **6** | **Voice Synthesis & Sound Design MCP** | `Leonxlnx/earshot` + `voicestudiohq/voicestudio` | MIT | **30 / 100 (MED)**<br>16 / 100 (LOW) | Programmatic sound effects prompt generation paired with standardized voice generation MCP tools. |
| **7** | **Conversational Voice Agent Gateway** | `pipecat-ai/pipecat` + `livekit/agents` | BSD-2 / Apache 2.0 | Clean Open Source | Low-latency streaming voice pipeline, VAD, interruption handling, and Twilio/Exotel WebRTC/SIP telephony. |

---

### Detailed Justification for "The Core Seven"

#### 1. `video-production-master` + `blender-production`
- **Why Selected:** `video-production-master` achieved the cleanest SkillSpector score in our entire audit (**11 / 100**, 0 Critical, 0 High findings). Its multi-agent taxonomy directly mirrors Nexus's modular architecture. Pairing it with `blender-production` provides immediate, reliable Python scripts for validating headless Blender operations and asset generation.
- **Resource Footprint:** Negligible on Tier A (orchestration logic only). Heavy rendering dispatches to Tier C.

#### 2. `microsoft/playwright-mcp`
- **Why Selected:** Developed and maintained by Microsoft under Apache 2.0. Eliminates the critical security flaws of raw browser wrappers (such as upstream `Agent-Reach`). Communicates over standard JSON-RPC/stdio and runs cleanly within our Tier B unprivileged container.
- **Resource Footprint:** 1 CPU, 1.5 GB RAM inside ephemeral Tier B container. Zero host footprint.

#### 3. `shefq/blendrelay-mcp`
- **Why Selected:** A lightweight, single-purpose MCP server communicating with Blender via WebSockets. It avoids injecting bloated dependencies into Blender while providing our 3D Scene Agent with precise, programmatic control over meshes, lighting, and cameras.
- **Resource Footprint:** Lightweight JSON-RPC client on Tier A connecting to Blender daemon on Tier C.

#### 4. `heygen-com/hyperframes`
- **Why Selected:** Remotion imposes a restrictive commercial license (entities with > 3 employees must purchase paid enterprise licenses). To keep the core Nexus distribution truly open-source and unencumbered, `hyperframes` (Apache 2.0 by HeyGen) provides the ideal declarative, code-based video and motion graphics engine.
- **Resource Footprint:** Fast WebM/canvas rendering; runs efficiently on Tier B / Tier C.

#### 5. `nategoldai/instagram-agent`
- **Why Selected:** Unlike `Jeet1309/instagram-agent-skill` (which attempted aggressive automated DM scraping via Apify, scoring 100/100 Critical), NateGold's implementation enforces a strict **human-in-the-loop copywriting and visual strategy** model. It produces high-quality hooks, captions, and carousel layouts without risking account bans or violating social platform terms of service.
- **Resource Footprint:** Lightweight LLM prompt execution on Tier A.

#### 6. `Leonxlnx/earshot` + `voicestudiohq/voicestudio`
- **Why Selected:** Both tools scored exceptionally well in SkillSpector scans (16/100 and 30/100). `voicestudio` provides standardized MCP interfaces for multi-provider speech generation, while `earshot` brings specialized prompt engineering rules for procedural sound design and Foley effects.
- **Resource Footprint:** Lightweight API orchestration on Tier A.

#### 7. `pipecat-ai/pipecat` + `livekit/agents`
- **Why Selected:** Together, Pipecat and LiveKit Agents provide a complete, 100% open-source voice platform stack. Pipecat offers a clean, modular Python pipeline for streaming STT/LLM/TTS and direct WebSocket telephony bridges, while LiveKit provides production-grade WebRTC SFU and SIP trunking. Adopting this stack avoids proprietary SaaS markups ($0.05/min on Vapi/Retell) and ensures total data sovereignty.
- **Resource Footprint:** Runs on Tier B (streaming gateway container, 1-2 CPU cores, 1-2 GB RAM); offloads compute to cloud speech APIs (Tier E) or local GPU speech models (Tier C).

---

## 3. Repositories Deferred, Adapted, or Excluded

| Candidate Repository | Action Taken | Rationale & Remediation |
| :--- | :---: | :--- |
| **`livekit/agents` & `livekit-server`** | **ADOPTED** | Apache 2.0. Selected as core open-source WebRTC SFU and enterprise SIP trunking gateway for telephony. |
| **`pipecat-ai/pipecat`** | **ADOPTED** | BSD-2-Clause. Selected as core modular Python streaming pipeline for VAD, interruption, and MCP tool execution. |
| **`Vapi` & `Retell AI`** | **EXCLUDED (CORE)** | Closed-source proprietary SaaS with steep per-minute platform fees ($0.05–$0.12/min) and vendor lock-in. Supported only as optional third-party adapters. |
| **`Panniantong/Agent-Reach`** | **ADAPTED** | **Blocked from direct installation** due to critical findings (Score 100/100: direct extraction of host Chrome cookies, unsanitized shell scripts). Must be re-engineered as the clean-room `nexus-browser-runner` container service in Phase 3. |
| **`remotion-dev/remotion`** | **DEFERRED** | Due to Remotion's Company License (commercial fee for > 3 employees), it **cannot** be a hard dependency in open-source Nexus. Deferred to an optional commercial plugin in Phase 4. `hyperframes` serves as default. |
| **`Ar9av/PaperOrchestra`** | **DEFERRED** | High security risk (Score 100/100: executes unauthenticated shell commands and scans host agent caches). Requires a hardened, isolated Docker container with sandboxed TeX Live before adoption. |
| **`Jeet1309/instagram-agent-skill`** | **EXCLUDED** | High security risk (Score 100/100) and dangerous automated DM/scraping operations that violate Meta TOS and create high account ban liabilities. Replaced by `nategoldai/instagram-agent`. |
| **`Tejashmakwana/motionmaxxing`** | **EXTRACTED** | Bundled minified JavaScript and binaries flagged by SkillSpector. We extract its valuable Markdown motion graphics design guidelines and discard all binary dependencies. |
| **`browser-use/browser-use`** | **DEFERRED** | A monolithic agent framework in its own right. While clean, Nexus uses `microsoft/playwright-mcp` for browser automation to keep our agent orchestration unified under the Nexus Supervisor. |
| **`mrdoob/three.js` & `pmndrs/react-three-fiber`** | **FRONTEND ONLY** | These are frontend application frameworks rather than agent skills. They are integrated as project templates generated by our Frontend Agent rather than runtime server dependencies. |

---

## 4. Next Actions (Phase 1 Review & Approval Gate)

1. **Verify Integrity of Phase 1 Deliverables:**
   - [x] `docs/ecosystem/repository-audit.md`
   - [x] `docs/ecosystem/capability-matrix.md`
   - [x] `docs/ecosystem/security-assessment.md`
   - [x] `docs/ecosystem/licensing-inventory.md`
   - [x] `docs/ecosystem/capability-manifest.schema.json`
   - [x] `docs/ecosystem/agent-architecture.md`
   - [x] `docs/ecosystem/creator-workflows.md`
   - [x] `docs/ecosystem/runtime-strategy.md`
   - [x] `docs/ecosystem/integration-roadmap.md`
   - [x] `docs/ecosystem/voice-agent-audit.md`
   - [x] `docs/ecosystem/voice-agent-architecture.md`
   - [x] `docs/ecosystem/voice-agent-comparison.md`
   - [x] `docs/ecosystem/voice-agent-security.md`
2. **Present Final Report to User:** Present the complete findings, highlighting "The Core Seven" integration set, the voice agent architectural additions, telephony carrier strategy (Twilio & Exotel), and the economic advantages of self-hosting over proprietary platforms.
3. **Await User Approval:** Await explicit user authorization before starting Phase 2 or initiating any package installation.


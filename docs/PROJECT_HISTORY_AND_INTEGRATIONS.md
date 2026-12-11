# Nexus Agent Platform — Complete Project History, Conversation Chronicle & Repository Integration Ledger

**Generated:** 2026-12-08  
**Repository Root:** `/Users/karthikeya.s/Documents/agent`  
**Git HEAD:** `81c9f7e` (`main`, 53 commits from `eaacd1e` to `81c9f7e`, plus uncommitted Phase-1 consent-gate work in `poc/voice-agent/src/core/{session,livekit_agent,livekit_worker}.py` and `tests/test_worker_interrupt_handler.py`)  
**Conversation Span:** `2026-11-21T11:07:11Z` (Turn 1) → `2026-12-08T04:19:01Z` (Turn 361) — 361 user turns logged in the primary Antigravity session (`466315c7-28d4-478b-a18e-b1e8bbd86067`).

---

## 1. Executive Summary

The **Nexus Agent Platform** began on **2026-11-21** as an architecture and repository-foundation initiative to build an open-source, multi-tenant, production-oriented AI agent and real-time voice/telephony platform. Across **18 days and 361 conversation turns**, the project progressed through:

1. **Architecture & Open-Source Ecosystem Audit** (`2026-11-21`): Audited 18 open-source repositories, established licensing/security baselines, and selected LiveKit + Deepgram + Cartesia + PostgreSQL + Redis + FastAPI.
2. **Voice Agent PoC & Telephony Integration** (`2026-11-21` – `2026-11-22`): Built `poc/voice-agent/` with real LiveKit WebRTC (`Phase 2A`), Twilio & Exotel telephony bridges (`Phase 2B` – `2B.2`), concurrency/DB optimization (`Phase 2C` – `2D`).
3. **Security, KMS, Isolation & Staging Hardening** (`2026-11-22` – `2026-11-27`): Executed `Phase 3A` (OCI/Vault KMS, OIDC, RLS, RBAC, tool sandboxing) and `Phase 3B` (media egress fencing, SFU eviction, carrier edge hardening, signed remediation bundles).
4. **Voice Engine Evaluation, Model Qualification & OSS Release Prep** (`2026-11-27` – `2026-11-28`): Evaluated VoiceStudio (`Phase 3C`), built OpenRouter/Cartesia cost accounting & guardrails (`Phase 3C.4B` – `3C.4D`), adopted Apache-2.0, and ran Gitleaks secret scans.
5. **Live Canary Voice Runtime & Deepgram/OpenRouter Hardening** (`2026-11-29` – `2026-12-01`): Wired n8n/MCP bridges, fixed LiveKit dispatch/401/SIGSEGV issues, and built durable OpenRouter & Deepgram usage accounting (`Stage 1` – `Stage 3B.6`).
6. **Text-Agent Platform, Multi-Agent, Media Engine & External Adapters** (`2026-12-01` – `2026-12-04`): Built the text-agent runtime, dashboard/chat UI (`/platform`, `/chat`), durable tool-approval recovery (`Stage 3C` – `3E`), selective AnyModelBot/OpenBot/250+ Agent Library integrations (`Stage 3F`), isolated AI media generation (`Stage 3G`), `Agent-Reach` & `Mem0` adapters (`Stage 3H.6`), and `Stage 3I` – `3L` readiness.
7. **Harness 2, gstack, Governance (`GEMINI.md`), PG16/Redis/LiveKit Scratch Acceptance & Spec-Kit** (`2026-12-05` – `2026-12-07`): Built `src/harness2/`, installed `garrytan/gstack` (`v1.108.0.0`), codified `GEMINI.md` overrides, verified PostgreSQL 16 + Redis 7 + LiveKit SFU on isolated local scratch, installed `github/spec-kit` (`v1.4.8`), and hardened live SFU barge-in (`Phase C.1` – `C.14`).
8. **Local Engineering Resumption: Consent Gate Closure & Voice Runtime Consolidation Audit** (`2026-12-07` – `2026-12-08`): Fixed pre-disclosure inbound audio capture in `session.py` / `livekit_agent.py` / `livekit_worker.py`, inventoried the platform, and completed a read-only audit of the Phase 1 Voice Runtime Consolidation Plan (`src/core/`, `src/speech/`, `src/telephony/`, `src/voice_engine/`).

---

## 2. Complete Chronological Conversation History (Turns 1–361)

### Phase 1: Project Initialization, Architecture & Ecosystem Audit (`2026-11-21`, Turns 1–6)
- **Turns 1–2 (`2026-11-21T11:07Z`–`11:22Z`):** Initialized the Nexus Agent Platform repository (`eaacd1e`), defined foundational architecture (`docs/architecture/overview.md`, `system-design.md`, `roadmap.md`, `technology-decisions.md`), and corrected CPU resource budget (`2.4 OCPU` baseline), license proposal, benchmarks, and model tiers (`d160db9`).
- **Turn 3 (`11:38Z`):** Pre-Phase 2 developer environment & agent-skills security preparation.
- **Turns 4–6 (`12:45Z`–`14:01Z`):** Conducted the **Comprehensive Open-Source Capability Ecosystem Audit** across 18 candidate repositories (`docs/ecosystem/repository-audit.md`, `capability-matrix.md`, `licensing-inventory.md`, `security-assessment.md`), extended the architecture to include **AI Voice Agent** as a first-class domain (`voice-agent-architecture.md`, `voice-agent-audit.md`), and locked the owner decisions (LiveKit Agents + Deepgram + Cartesia).

### Phase 2: Isolated Voice PoC, LiveKit WebRTC, Telephony & DB Readiness (`2026-11-21` – `2026-11-22`, Turns 7–19)
- **Turns 7–9 (`2026-11-21T14:12Z`–`14:38Z`):** Built the isolated `poc/voice-agent/` PoC, performed a source-level verification audit (identifying 1 Critical, 3 High, and Medium security findings), and executed the Security Remediation Phase.
- **Turns 10–13 (`2026-11-21T14:49Z`–`16:00Z`):** **Phase 2A** — Verified LiveKit SDK installation (`livekit`, `livekit-agents`, `livekit-plugins-*`), implemented the real LiveKit Agents WebRTC runtime and browser voice experience, passed independent integration verification, and cleared the local WebRTC SFU gate.
- **Turns 14–17 (`2026-11-22T07:25Z`–`07:58Z`):** **Phase 2B / 2B.1 / 2B.2** — Implemented isolated Twilio & Exotel telephony adapters, codecs (`MuLawCodec`, `AudioResampler`), request validators, and stream handlers (`src/telephony/`), packaged an audit ZIP bundle (`poc/voice-agent-audit-bundle.zip`), and remediated independent Phase 2B.1 audit findings.
- **Turns 18–19 (`09:28Z`–`09:55Z`):** **Phase 2C & 2D** — Executed high-concurrency benchmarking, production packaging readiness, and PostgreSQL performance optimization (`database-connection-budget.md`, `multi-tenant-data-model.md`).

### Phase 3A: Staging Design, Model Manager, KMS & Security Hardening (`2026-11-22` – `2026-11-25`, Turns 20–35)
- **Turns 20–22 (`2026-11-22T10:25Z`–`12:36Z`):** **Phase 3A.1 – 3A.2.1** — Designed staging deployment topology, network firewall matrix, threat model, tenant isolation RBAC, and remediated architecture validation findings.
- **Turns 23–28 (`13:05Z`–`15:28Z`):** **Phase 3A.2.2 – 3A.3** — Finalized multi-provider model catalogue & pricing (`src/core/pricing_catalogue.py`, `model_adapters.py`, `model_persistence.py`), hardened `ModelManager`, and produced `nexus-phase-3a-3-hardening-bundle.zip`.
- **Turns 29–35 (`2026-11-24` – `2026-11-25`):** **Phase 3A.3.1 – 3A.3.4** — Verified KMS design (GCP/AWS/OCI KMS), fixed PostgreSQL `FORCE ROW LEVEL SECURITY` superuser exception & runtime role isolation (`role_provisioning.py`), hardened privileged maintenance and tool execution, and packaged signed remediation bundles (`nexus-phase-3a-3-{1..4}-remediation-bundle.zip`).

### Phase 3B: Staging-Readiness Audit, Media Fencing & Carrier Edge Hardening (`2026-11-25` – `2026-11-27`, Turns 36–62)
- **Turns 36–39 (`2026-11-25`):** **Phase 3B.1 / 3B.1.1** — Read-only staging-readiness audit issued a **NO-GO** due to mock speech leakage, lease-loss race conditions, and media egress gaps; produced 5 remediation planning docs.
- **Turns 40–62 (`2026-11-25` – `2026-11-27`):** **Phase 3B.2 – 3B.2.9.1** — Iterative remediation and independent ZIP-bundle verification across 10 sub-phases:
  - Wired real speech factories into production carrier sessions (`src/speech/factory.py`).
  - Built asynchronous media egress fencing (`src/core/egress_gate.py`) and immediate session termination on Redis lease loss.
  - Added LiveKit SFU participant eviction & distributed takeover fencing (`src/telephony/sfu_fencing.py`, generation-isolated rooms).
  - Hardened local carrier edge (`src/telephony/carrier_edge.py`) and inbound carrier-to-edge integration (`Phase 3B.2.9.1`, `PHASE_3B_2_9_1_RELEASE_MANIFEST.sha256`).

### Phase 3C: Voice Engine Evaluation, OpenRouter/Cartesia Guardrails & OSS Release Prep (`2026-11-27` – `2026-11-28`, Turns 63–102)
- **Turns 63–66 (`2026-11-27`):** **Phase 3C / 3C.1 – 3C.3** — Evaluated VoiceStudio locally via an isolated fail-closed adapter (`src/voice_engine/voicestudio_adapter.py`), built real-time voice engine foundation (`src/voice_engine/`), speech engine adapters, and LiveKit worker integration.
- **Turns 67–76 (`2026-11-27` – `2026-11-28`):** **Phase 3C.4A – 3C.4E** — Local LiveKit SFU qualification, zero-cost provider qualification guardrails (`src/voice_engine/qualification_guardrails.py`), OpenRouter reasoning-token cost accounting (`src/voice_engine/openrouter_accounting.py`), and SFU barge-in race remediation.
- **Turns 77–94 (`2026-11-28`):** **Phase 3C.4D Steps 2A–2Q** — Offline worker streaming + `clause_chunker.py`, OpenRouter candidate pricing verification, Cartesia pricing & voice request budget enforcement, open-source release readiness checks, and owner decision capture.
- **Turns 95–102 (`2026-11-28`):** Applied Apache-2.0 license (`LICENSE`), ran **Gitleaks 8.30.1** secret scans (0 findings in git history; triaged worktree test-fixture findings in `gitleaks-triage-report.md`), closed dependency legal review, and configured GitHub security reporting (`SECURITY.md`, `CONTRIBUTING.md`).

### Core Integration, Live Canary Prep, Deepgram & Worker Stability (`2026-11-28` – `2026-12-01`, Turns 103–164)
- **Turns 103–126 (`2026-11-28` – `2026-11-30`):** Integrated secure **MCP** (`src/tools/mcp_bridge.py`) and **n8n** (`src/tools/n8n_bridge.py`) into agent execution, fixed distributed LiveKit dispatch cleanup recovery (`src/core/livekit_dispatch.py`), resolved LiveKit browser token HTTP 401 and production wiring blockers.
- **Turns 127–147 (`2026-11-30`):** **Stage 1 & Stage 2 Steps 1–2N** — Provisioned local canary, verified authenticated LiveKit connection, fixed `AudioFrameEvent` handling, hardened `DeepgramSTT` WebSocket transport failures, moved OpenRouter reservation accounting to durable PostgreSQL, and built PostgreSQL backup/restore tooling.
- **Turns 148–164 (`2026-12-01`):** **Mock-Locked Canary, SIGSEGV Root-Cause & Stage 3A–3B.6** — Diagnosed and resolved a reproducible `-11` (`SIGSEGV`) during worker teardown via deterministic PostgreSQL pool & LiveKit `AudioStream` cleanup; verified complete mock voice conversation E2E (`Stage 3A`); audited Deepgram readiness and implemented durable incremental Deepgram STT usage checkpointing (`Stage 3B.1` – `3B.6`).

### Text-Agent Platform, Dashboard/Chat UI & Tool Recovery (`2026-12-01` – `2026-12-02`, Turns 165–219)
- **Turns 165–188 (`2026-12-01` – `2026-12-02`):** **Stage 3C.1 – 3D.8.3** — Built end-to-end text-agent execution (`src/core/text_agent.py`), cross-process concurrency controls, text-agent management dashboard & `/chat` UI, durable post-approval tool execution (`Stage 3D.5.1` – `3D.5.5` closing approval TOCTOU window), and local control-plane verification.
- **Turns 189–219 (`2026-12-02`):** **Stage 3D.9 – 3E.1-R.1** — Added tenant-scoped conversation discovery/resume, DNS-to-connection SSRF transport hardening (`Stage 3D.13.1` – `3D.13.2`), MCP discovery isolation (`Stage 3D.14.2`), durable tool-intent & batch-continuation recovery (`Stage 3D.17` – `3D.23`), automated maintenance runner (`src/core/maintenance_runner.py`, `Stage 3D.26` – `3D.28`), and controlled internal pilot checkpoint (`Stage 3E.1-R.1`).

### Multi-Agent, Media Engine, Agent-Reach, Mem0 & Pre-Handoff (`2026-12-02` – `2026-12-04`, Turns 220–268)
- **Turns 220–229 (`2026-12-02` – `2026-12-03`):** **Stage 3F.1 – 3F.6** — Selectively integrated **AnyModelBot** (`src/core/agent_workspace.py`), **OpenBot / AG-UI** (`src/core/agui_adapter.py`), and **250+ Agent Library** (`src/core/agent_library.py`) plus multi-agent delegation (`src/core/multi_agent.py`); provisioned isolated PostgreSQL 16 for integration tests; verified `/platform` UI.
- **Turns 230–234 (`2026-12-03`):** **Stage 3G.1 – 3G.5** — Built the AI Media Generation Engine (`src/core/media_adapters.py`, `media_providers.py`, `media_worker.py`, `media_workspace.py`, `src/tools/media_tools.py`).
- **Turns 235–250 (`2026-12-03` – `2026-12-04`):** **Stage 3H.1 – 3H.10** — Unified agent-to-media conversational execution (`src/core/conversational_execution.py`), verified PostgreSQL acceptance, and integrated **Agent-Reach** (`src/tools/agent_reach_adapter.py`) and **Mem0** (`src/core/mem0_adapter.py`) in `Stage 3H.6`.
- **Turns 251–268 (`2026-12-04`):** **Stage 3I – 3L.2** — Built secure configuration recovery (`src/core/config_recovery.py`), external infrastructure handoff packages, test-harness stabilization, **External Acceptance Harness** (`src/core/external_acceptance.py`, `Stage 3K`), Master Assessment (`AI_PLATFORM_ASSESSMENT_MASTER.md`), and Python 3.12 / Postgres safety gap closure (`Stage 3L` – `3L.2`).

### Harness 2, gstack, Governance, PG16/Redis/LiveKit Acceptance & Spec-Kit (`2026-12-05` – `2026-12-07`, Turns 269–349)
- **Turns 269–285 (`2026-12-05`):** Built **Nexus Harness 2** (`src/harness2/{planner,reasoning,evaluator,improver,memory,debugger,regression,safety,cli,gstack_bridge}.py`), committed core source/tests/infra (`4941f01`..`3faa0e9`), installed **Garry Tan's `gstack`** (`v1.108.0.0`) outside the app source with workspace skill symlinks (`.agents/skills/gstack*`), and created **`GEMINI.md`** (`c07accd`) overriding all external/plugin/gstack skills with strict local-only safety rules.
- **Turns 286–314 (`2026-12-05` – `2026-12-06`):** Reconciled `AUTONOMOUS_PROGRESS.md` / `REMAINING_WORK.md` / `FINAL_ACCEPTANCE_REPORT.md`, ran independent PostgreSQL destructive-test security reviews (`POSTGRES_SECURITY_REVIEW_REPORT.md`), unified scratch-DB guards (`d1fb2c0`, `382c8ca`, `d21fa3d`), and achieved **PASS (LOCAL SCRATCH)** for isolated PostgreSQL 16 live acceptance (`7891007`).
- **Turns 315–324 (`2026-12-06`):** **Phase B** — Completed offline-safe hardening, independent security/code reviews, and clean local checkpoint commit (`c5e6151`).
- **Turns 325–349 (`2026-12-07`):** **Phase C.1 – C.14 & Spec-Kit** — Hardened isolated scratch Redis guard (`src/core/redis_guard.py`, `13f5b62`, `fab35ba`), installed **`github/spec-kit` (`specify-cli==1.4.8`)** into `.specify/` and `.agents/skills/speckit-*` (`bf35d62`, `c45a94b`), executed live local Redis + LiveKit SFU scratch acceptance (`Phase C.3` – `C.6`), wired safeguarded DataChannel barge-in interrupt handling (`Phase C.7` – `C.12`, commits `ca35f61`..`81c9f7e`), verified Python 3.12.14 offline baseline, and prepared `INDEPENDENT_REVIEW_REQUEST.md` (`d1fb2c0..81c9f7e`).

### Local Engineering Resumption, Consent Closure & Voice Runtime Audit (`2026-12-07` – `2026-12-08`, Turns 350–361)
- **Turns 350–357 (`2026-12-07`):** Audited pending external-owner gates vs. local engineering, implemented and audited **deferred recording disclosure & pre-disclosure inbound audio capture gating** in `session.py`, `livekit_agent.py`, `livekit_worker.py`, `external_acceptance.py`, and `test_worker_interrupt_handler.py` (reaching 298 offline tests passing, 7 skipped; 16 focused consent tests passing).
- **Turns 358–361 (`2026-12-07` – `2026-12-08`):** Inventoried core platform architecture & roadmap, designed **Phase 1 Voice Runtime Consolidation** (`src/core/`, `src/speech/`, `src/telephony/`, `src/voice_engine/`), completed a read-only implementation-readiness audit (identifying circular-import hazards, `voice_engine/__init__.py` eager-import deprecation risks, and `tone_test` strict-mode gaps), and generated this complete chronicle.

---

## 3. Repository & Integration Ledger (Initialized, Integrated & Audited)

### 3.1 Repositories Initialized in Workspace / Environment
| Name | Source / Pin | Local Location | Purpose & Status |
|---|---|---|---|
| **Nexus Agent Platform** | Local Git repo (`eaacd1e` → `81c9f7e`, 53 commits) | `/Users/karthikeya.s/Documents/agent` | Core platform (`poc/voice-agent/`, `docs/`, `infra/`, `tests/`), Apache-2.0 (`LICENSE`). |
| **github/spec-kit** (`specify-cli`) | `https://github.com/github/spec-kit.git@v1.4.8` (`4ffb98d96e958f51492544e31a6edeee2f029cfd`) | `/Users/karthikeya.s/.local/bin/specify`, `.specify/`, `.agents/skills/speckit-*` | Spec-driven workflow scaffolding (`agy` integration, `sh` scripts). Initialized without git hooks; overridden by `GEMINI.md`. |
| **garrytan/gstack** | `https://github.com/garrytan/gstack` (`41750a2f55bce2636aad7a718440f50dfeab18e1`, `v1.108.0.0`, MIT) | `/Users/karthikeya.s/gstack`, `~/.gemini/antigravity-cli/skills`, symlinks in `.agents/skills/gstack*` | Developer review/QA workflow skills + Playwright `browse` binary. Bridged to `src/harness2/gstack_bridge.py`; restricted by `GEMINI.md`. |

### 3.2 Open-Source Projects & SDKs Integrated into Nexus (`poc/voice-agent/`)
| Project / Repo | Upstream / Package | Nexus Implementation File(s) | Integration Pattern & Scope |
|---|---|---|---|
| **LiveKit / LiveKit Agents** | `livekit>=1.2.1`, `livekit-agents>=1.8.13`, `livekit-api>=1.2.3`, `livekit-plugins-{silero,deepgram,cartesia,elevenlabs}` | `src/core/livekit_agent.py`, `livekit_worker.py`, `livekit_dispatch.py`, `src/telephony/sfu_fencing.py`, `livekit_bridge.py` | **Core Real-Time Voice/WebRTC Runtime** (SFU room dispatch, VAD/STT/TTS pipeline, DataChannel barge-in, consent gating). |
| **Mem0** | `github.com/mem0ai/mem0` (`mem0ai==2.2.1`, Apache-2.0) | `src/core/mem0_adapter.py` | **Integrated Adapter** (Stage 3H.6): tenant/user/agent/session semantic memory with pgvector or `AgentMemoryStore` fallback, secret exclusion & untrusted-context framing. |
| **Agent-Reach** | `github.com/Panniantong/Agent-Reach` (MIT; `yt-dlp==2026.8.19`, `feedparser==6.0.14`) | `src/tools/agent_reach_adapter.py` | **Reworked & Sandboxed Adapter** (Stage 3H.6): strips upstream host-cookie harvesting; provides SSRF-validated read-only search/read tools via `MCPToolBridge`. |
| **Model Context Protocol (MCP)** | `@modelcontextprotocol/sdk` / MCP tool schema | `src/tools/mcp_bridge.py` | **Core Tool Execution Bridge**: tenant-scoped MCP registry, schema validation, acoustic fillers, isolated discovery (`Stage 3D.14.2`). |
| **n8n** | Self-hosted n8n webhooks | `src/tools/n8n_bridge.py` | **Core Workflow Bridge**: async webhook dispatch with DNS-to-connection SSRF pinning (`Stage 3D.13.1`), HMAC signing, and fail-closed transport checks. |
| **AnyModelBot** | Selective architectural adoption | `src/core/agent_workspace.py` | **Selective Integration** (Stage 3F Phase 2): per-agent workspace boundaries, persistent memory, bounded task scheduling (no external gateway). |
| **OpenBot / AG-UI** | Selective architectural adoption | `src/core/agui_adapter.py` | **Selective Integration** (Stage 3F Phase 3): zero-CopilotKit AG-UI event frame translator + unified `/platform` workspace snapshot. |
| **250+ Agent Library** | Curated Markdown/JSON specialist definitions | `src/core/agent_library.py` | **Selective Integration** (Stage 3F Phase 4): import, frontmatter validation, tool sanitization, default-disabled governance, tenant discovery. |
| **VoiceStudio** | `github.com/voicestudiohq/voicestudio` (`51a0cf64aa7b2091aaab41a85b271a680410e500`, MIT) | `src/voice_engine/voicestudio_adapter.py` | **Isolated Compatibility Adapter** (Phase 3C.1): `enabled=False` by default, rejects direct loopback unless explicitly proxied (`OMNIVOICE_SERVER_MODE=1`). |
| **Speech & LLM Providers** | Deepgram, Cartesia, ElevenLabs, OpenRouter | `src/speech/{deepgram_stt,cartesia_tts,elevenlabs_tts,factory}.py`, `src/core/model_{manager,adapters}.py`, `src/voice_engine/{openrouter_accounting,qualification_guardrails}.py` | **Provider Adapters + Cost/Guardrail Controls**: strict-mode validation, reasoning-token settlement, Deepgram incremental checkpointing. |
| **Telephony Carriers** | Twilio Media Streams & Exotel Voicebot | `src/telephony/{twilio_adapter,twilio_stream_handler,twilio_validator,exotel_adapter,exotel_stream_handler,carrier_edge,codecs,compliance,circuit_breaker}.py` | **Carrier Edge & Codec Runtime**: $\mu$-law/PCM16 resampling, HMAC/signature validation, circuit breakers, Redis lease fencing. |
| **Core Infra Stack** | FastAPI, Uvicorn, PostgreSQL 16 (`psycopg`, `psycopg-pool`), Redis 7, OCI Vault KMS, OIDC (`PyJWT`), Docker, Terraform | `src/web/server.py`, `src/core/{auth,db_config,kms,redis_guard,schema_migrations,role_provisioning}.py`, `infra/` | **Control Plane, Persistence, Security & IaC**. |

### 3.3 Open-Source Ecosystem Candidates Audited (`docs/ecosystem/repository-audit.md`)
All **18 candidates** were shallow-cloned (`--depth=1`) in isolated evaluation directories (`/tmp/nexus-eval/`, `/tmp/nexus-skills-prep/`) on `2026-11-21` and audited for license, dependencies, security score, and adoption strategy:

1. **NVIDIA SkillSpector** (`NVIDIA/skillspector`, `9ef0ee18`, Apache-2.0) — **ADOPT** (Developer/CI static & YARA scanner for agent skills/MCP).
2. **Agent Reach** (`Panniantong/Agent-Reach`, `cf95d081`, MIT) — **REWORK & ADAPT** (Implemented as `src/tools/agent_reach_adapter.py` in Stage 3H.6).
3. **Microsoft Playwright MCP** (`microsoft/playwright-mcp`, `2337aff0`, Apache-2.0) — **ADOPT** (Core browser automation via accessibility snapshots).
4. **Browser Use** (`browser-use/browser-use`, `e682e0dc`, MIT) — **ADOPT AS ADVANCED OPTION** (Vision-based DOM automation on isolated worker).
5. **HyperFrames** (`heygen-com/hyperframes`, `e8f52dc8`, Apache-2.0) — **ADOPT** (Default deterministic HTML/GSAP/SVG video engine).
6. **Remotion** (`remotion-dev/remotion`, `970849fc`, Remotion Two-Tier License) — **OPTIONAL PLUGIN ONLY** (Excluded from core due to $>3$ employee commercial license).
7. **Motionmaxxing** (`Tejashmakwana/motionmaxxing`, `8c8ec0f2`, MIT) — **ADOPT SKILL SPECS** (Easing/typography rules only; rejected bundled JS/shell scripts).
8. **Smashcut** (`legostin/smashcut`, `49c822aa`, MIT) — **ADOPT** (16-skill multi-agent video studio workflow template).
9. **Video Production Master** (`mikmidhun123/video-production-master`, `12af1003`, MIT) — **ADOPT AS MASTER DISPATCHER** (Supervisor multimedia router).
10. **BlendRelay MCP** (`shefq/blendrelay-mcp`, `f080d89c`, MIT) — **ADOPT** (Core 3D Blender MCP server).
11. **Blender Production** (`per-simmons/blender-production`, `941f74d3`, MIT) — **ADOPT** (Parameterized Blender Python 3D skill).
12. **Three.js & React Three Fiber** (`mrdoob/three.js` `06f796f8`, `pmndrs/react-three-fiber` `d74622ea`, MIT) — **ADOPT** (Interactive 3D web output).
13. **Instagram Agent** (`nategoldai/instagram-agent`, `acd7615e`, MIT) — **ADOPT** (Human-in-the-loop social strategy/copywriting).
14. **Instagram Content Studio** (`Jeet1309/instagram-agent-skill`, `19a005ae`, MIT) — **SELECTIVE ADAPTATION ONLY** (Beat-sheet templates only; rejected Apify/auto-DM).
15. **Earshot** (`Leonxlnx/earshot`, `7a7f7c5c`, MIT) — **ADOPT** (Audio & foley sound design).
16. **Voice Studio** (`voicestudiohq/voicestudio`, `51a0cf64`, MIT) — **ADOPT** (Implemented as isolated `src/voice_engine/voicestudio_adapter.py`).
17. **PaperOrchestra** (`Ar9av/PaperOrchestra`, `6a319132`, MIT) — **ADAPT UNDER SANDBOX** (Multi-agent paper pipeline inside isolated containers).

---

## 4. Current Project State & Governance Baseline (`2026-12-08`)

- **Local Verification Status:**
  - Offline test baseline: **298 passed, 7 skipped** (verified on Python 3.12.14 as well as local dev Python); focused consent-gate tests: **16 passed** (`tests/test_worker_interrupt_handler.py`).
  - Local scratch infrastructure acceptance passed for **PostgreSQL 16 + pgvector**, **Redis 7** (`Phase C.2`), and **LiveKit SFU** (`Phase C.3`–`C.12` mock-mode & DataChannel barge-in).
- **Governance & Safety Guardrails:** [`GEMINI.md`](file:///Users/karthikeya.s/Documents/agent/GEMINI.md) enforces local-only git operations (no `git push`/remotes), no unapproved installs/commits/DB mutations/paid calls, strict secret hygiene, and destructive-test guards (`NEXUS_ALLOW_DESTRUCTIVE_TEST_DB` + isolated scratch markers).
- **Next Local Engineering Priority:** Execute the 6-step **Phase 1 Voice Runtime Consolidation** (`src/core/`, `src/speech/`, `src/telephony/`, `src/voice_engine/`) audited in Turn 360 to eliminate duplicate `src/voice_engine/` adapters while preserving `openrouter_accounting.py` and `qualification_guardrails.py` shims without circular imports.
- **Pending External Owner Gates (Non-Local):** Independent security review of `d1fb2c0..81c9f7e` (`INDEPENDENT_REVIEW_REQUEST.md`), OCI KMS / OIDC / Staging PostgreSQL DBA sign-offs, live paid provider canary approvals, and `NEXUS_ACCEPTANCE_REAL_AUDIO=1` native-host audio benchmarks.

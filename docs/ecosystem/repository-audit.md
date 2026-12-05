# Candidate Repository Technical Audit — Nexus Agent Platform

This document captures the rigorous technical inspection of 18 open-source candidate repositories evaluated for the **Nexus Agent Platform**.

---

## 1. Audit Methodology & Scope Notice

Each candidate was inspected for:
- Repository structure, manifests, and package dependencies.
- Agent skill definitions (`SKILL.md`), system prompts, and MCP tool declarations.
- Shell scripts, executable code, and `subprocess` execution vectors.
- Network access patterns, external API invocations, and cloud metadata access.
- Credential management, cookie harvesting, and session persistence.
- CI/CD workflows, Dockerfiles, and deployment targets.
- Exact licenses, third-party notices, and commercial usage restrictions.
- Pinned Git commit SHA at the time of evaluation.

*Completeness Statement:* All repositories were cloned shallowly (`--depth=1`) in an isolated inspection directory (`/tmp/nexus-eval/` and `/tmp/nexus-skills-prep/`). Historical git revisions and multi-gigabyte LFS binary blobs were excluded from the shallow clone profile to conserve memory. Active source code, manifests, and skill definitions were 100% inspected.

---

## 2. Research & Internet Access Candidates

### 2.1 NVIDIA SkillSpector
- **Repository:** `https://github.com/NVIDIA/skillspector`
- **Pinned Commit SHA:** `9ef0ee182fb8f3a39e944efd15e581179d671be6`
- **License:** Apache License 2.0 (Permissive with patent grant)
- **Runtime & Manifests:** Python 3.12–3.15 (`pyproject.toml` with `hatchling` backend).
- **Core Dependencies:** `typer`, `rich`, `yara-python` (v4.5.4), `tree-sitter` (v0.25.2), `pydantic` (v2.12+), `httpx`, `langgraph`.
- **Architectural Role:** Static and semantic security scanner for AI agent skills and MCP servers.
- **Tools Exposed:** CLI (`skillspector scan`, `skillspector baseline`) and optional MCP server (`skillspector mcp`).
- **Security Assessment:** Zero external network access required in `--no-llm` mode; operates entirely on local AST parsing and static YARA rules.
- **Adoption Recommendation:** **ADOPT (Developer Tooling / CI Pipeline).** Serves as our gatekeeper for third-party skill intake.

### 2.2 Agent Reach
- **Repository:** `https://github.com/Panniantong/Agent-Reach`
- **Pinned Commit SHA:** `cf95d081fdb41b9d4c79ea011e4fce9d3fe52e85`
- **License:** MIT License
- **Runtime & Manifests:** Python 3.10+ (`pyproject.toml` with `hatchling` backend).
- **Core Dependencies:** `requests>=2.28`, `loguru>=0.7`, `pyyaml>=6.0`, `yt-dlp[default]==2026.8.19`.
- **Architectural Role:** Read-only web, social media, and transcript scraper for AI agents.
- **Skills Found:** `agent_reach/skill/SKILL.md` (and `SKILL_en.md`).
- **Subprocess & Execution:** Spawns Chromium via `subprocess.Popen` with Chrome DevTools Protocol flags (`--remote-debugging-pipe`, `--headless=new`); executes shell scripts (`transcribe_xiaoyuzhou.sh`) piping `curl` into Perl one-liners.
- **Credential & Session Handling:** Scans host Chrome profile directories (`~/Library/Application Support/Google/Chrome/`) to export active cookies via CDP `Storage.getCookies`; stores snapshots in `~/.reach/sessions/`.
- **Security Assessment:** **CRITICAL (Score: 100/100).** Host cookie harvesting and untrusted shell scripts block direct installation into production.
- **Adoption Recommendation:** **REWORK & ADAPT.** Extract its channel scrapers into an isolated, containerized browser service with dedicated ephemeral profiles. Do not install the upstream runtime directly.

---

## 3. Browser & Computer Automation Candidates

### 3.1 Microsoft Playwright MCP
- **Repository:** `https://github.com/microsoft/playwright-mcp`
- **Pinned Commit SHA:** `2337aff0213d28db41d3e3daf48cee19b3d0bd82`
- **License:** Apache License 2.0
- **Runtime & Manifests:** Node.js 18+ / TypeScript (`package.json`, `package-lock.json`).
- **Core Dependencies:** `@modelcontextprotocol/sdk`, `playwright`, `playwright-core`.
- **Architectural Role:** Standardized MCP interface to Playwright browser automation.
- **Tools Exposed:** `navigate`, `click`, `fill`, `evaluate`, `wait_for_selector`, `accessibility_snapshot`. Interacts with pages via structured accessibility tree snapshots rather than full screenshots, radically reducing LLM token consumption.
- **Security & Permissions:** Runs in headless mode; supports isolated Chromium profiles; zero host cookie crawling.
- **Adoption Recommendation:** **ADOPT (Core Integration).** The cleanest, most secure foundation for browser automation on Nexus.

### 3.2 Browser Use
- **Repository:** `https://github.com/browser-use/browser-use`
- **Pinned Commit SHA:** `e682e0dc02d77a307a5b2aedf17142c2cd69af5b`
- **License:** MIT License
- **Runtime & Manifests:** Python 3.11+ (`pyproject.toml`).
- **Core Dependencies:** `playwright`, `langchain-core`, `pydantic`, `instructor`.
- **Architectural Role:** Autonomous vision-based browser agent with multi-modal DOM interaction.
- **Skills Found:** `browser_use/skills/browser-use/SKILL.md`, `skills/remote-browser/SKILL.md`, `skills/qa/SKILL.md`.
- **Security Assessment:** Score: 24 (Severity: MEDIUM). Clean skill specifications; relies on Playwright browser sandboxes. High token consumption due to full-page screenshot transmission.
- **Adoption Recommendation:** **ADOPT AS ADVANCED OPTION.** Use for complex visual verification where accessibility trees are insufficient; run on separate GPU/compute worker.

---

## 4. Video & Motion Graphics Candidates

### 4.1 HyperFrames
- **Repository:** `https://github.com/heygen-com/hyperframes`
- **Pinned Commit SHA:** `e8f52dc866221ff8ffad06ce4c198d0d969aaa05`
- **License:** Apache License 2.0 (HeyGen open-source)
- **Runtime & Manifests:** TypeScript / Bun / Node.js (`package.json`, `bun.lock`).
- **Core Dependencies:** GSAP, SVG, Canvas 2D, headless browser rendering engine.
- **Architectural Role:** Code-driven, deterministic HTML/CSS/GSAP/SVG timeline animation and video composition engine.
- **Skills Found:** `skills/hyperframes/SKILL.md`, `skills/hyperframes-cli/SKILL.md`, `skills/remotion-to-hyperframes/SKILL.md`.
- **Security Assessment:** Monorepo flagged with high findings due to bundled cloud rendering references (AWS Lambda scripts); core rendering modules are pure client-side/headless web graphics.
- **Adoption Recommendation:** **ADOPT (Default Video Engine).** Open-source Apache 2.0 licensing makes it the premier unencumbered alternative to commercial video libraries.

### 4.2 Remotion
- **Repository:** `https://github.com/remotion-dev/remotion`
- **Pinned Commit SHA:** `970849fc1921ed7e0c3175132fe9580e8875ab2f`
- **License:** **Remotion License (Non-Standard Two-Tier):**
  - Free for individuals, non-profits, and for-profit companies with $\le 3$ employees.
  - **Company License Required** for for-profit entities with $> 3$ employees.
- **Runtime & Manifests:** TypeScript / React monorepo.
- **Architectural Role:** React-based programmatic video rendering and composition framework.
- **Adoption Recommendation:** **OPTIONAL PLUGIN ONLY.** Must NOT be bundled as a mandatory dependency in the open-source Nexus core due to commercial licensing restrictions on organizations with $> 3$ employees.

### 4.3 Motionmaxxing
- **Repository:** `https://github.com/Tejashmakwana/motionmaxxing`
- **Pinned Commit SHA:** `8c8ec0f2a6f6c9a0da15cd24f7b1298ab298368c`
- **License:** MIT License
- **Runtime & Manifests:** Markdown skill specifications + standalone HTML/JS runtime.
- **Skills Found:** `SKILL.md` (Comprehensive rules for motion design, kinetic typography, easing curves).
- **Security Assessment:** Flagged High/Critical by SkillSpector because it bundles a 1MB minified `three.module.js` and standalone shell scripts. The markdown skill rules themselves are clean and safe.
- **Adoption Recommendation:** **ADOPT SKILL SPECIFICATIONS.** Extract the easing curves, timing rules, and typography principles into the Nexus Motion Graphics specialist agent.

### 4.4 Smashcut
- **Repository:** `https://github.com/legostin/smashcut`
- **Pinned Commit SHA:** `49c822aa5c68d83d2801a09469c2e69937e4b0e3`
- **License:** MIT License
- **Runtime & Manifests:** Node.js / TypeScript (`package.json`).
- **Skills Found:** 16 modular skills including `skills/studio-media-toolkit/SKILL.md`, `skills/studio-blender-3d/SKILL.md`, `skills/studio-motion-design/SKILL.md`, `skills/studio-timeline-editing/SKILL.md`.
- **Security Assessment:** **Score: 27 (Severity: MEDIUM, 0 Critical, 0 High).** Exceptionally clean skill specifications.
- **Adoption Recommendation:** **ADOPT (Core Workflow Template).** Provides the exact multi-agent studio pattern needed for decomposed video production.

### 4.5 Video Production Master
- **Repository:** `https://github.com/mikmidhun123/video-production-master`
- **Pinned Commit SHA:** `12af1003027ced1c159a9060e57b65e90ae64fae`
- **License:** MIT License
- **Architectural Role:** Authoritative master router for Google Antigravity, unifying FFmpeg, Remotion, HyperFrames, and Blender.
- **Security Assessment:** **Score: 11 (Severity: LOW, 0 Critical, 0 High).** Extremely clean and safe.
- **Adoption Recommendation:** **ADOPT AS MASTER DISPATCHER.** Serves as the blueprint for our Supervisor Agent's multimedia dispatch logic.

---

## 5. Blender & 3D Candidates

### 5.1 BlendRelay MCP
- **Repository:** `https://github.com/shefq/blendrelay-mcp`
- **Pinned Commit SHA:** `f080d89cea14907fb8ab74323a7761d0fe3810c1`
- **License:** MIT License
- **Runtime & Manifests:** Python 3.10+ (`pyproject.toml`).
- **Architectural Role:** Blender add-on and MCP server for prompt-based 3D modeling, edit-mode modifications, and viewport sketching in Blender 4.5+.
- **Tools Exposed:** `execute_blender_code`, `get_scene_info`, `inspect_mesh`, `render_viewport`.
- **Security & Sandboxing:** Connects to a running Blender instance over local JSON-RPC / socket.
- **Adoption Recommendation:** **ADOPT (Core 3D MCP Server).** Enables direct agent control of local or worker Blender instances.

### 5.2 Blender Production
- **Repository:** `https://github.com/per-simmons/blender-production`
- **Pinned Commit SHA:** `941f74d39888e4f9cad3f804ab8807a6824c1058`
- **License:** MIT License
- **Skills Found:** `SKILL.md` (Parameterized Blender Python construction, diagnostic scene probes, render benchmarking, and sequence verification).
- **Security Assessment:** **Score: 44 (Severity: MEDIUM, 0 Critical, 0 High).**
- **Adoption Recommendation:** **ADOPT (Core 3D Production Skill).** Pairs with BlendRelay MCP to provide professional 3D construction discipline.

### 5.3 Three.js & React Three Fiber
- **Three.js Repository:** `https://github.com/mrdoob/three.js` (Commit: `06f796f88e9522a6194a08fa7d125260614b4cb5`, MIT License)
- **R3F Repository:** `https://github.com/pmndrs/react-three-fiber` (Commit: `d74622ea8ed717f7212d7e19d65ff3e325508389`, MIT License)
- **Architectural Role:** WebGL rendering engine and React declarative wrapper for interactive 3D web applications.
- **Adoption Recommendation:** **ADOPT (Interactive 3D Web Family).** Used by coding agents to compile Blender `.glb` exports into responsive 3D web experiences.

---

## 6. Social Media Candidates

### 6.1 Instagram Agent (NateGold)
- **Repository:** `https://github.com/nategoldai/instagram-agent`
- **Pinned Commit SHA:** `acd7615e7ad906809cd65284d70319dd7fe4dfac`
- **License:** MIT License
- **Skills Found:** 13 skills (`skills/ig-reel/SKILL.md`, `skills/ig-caption/SKILL.md`, `skills/ig-human/SKILL.md`, `skills/ig-plan/SKILL.md`).
- **Security Assessment:** **Score: 36 (Severity: MEDIUM, 0 Critical, 1 High).** Strict human-in-the-loop philosophy: *"These skills write. You post. Nothing goes live until you say yes."*
- **Adoption Recommendation:** **ADOPT (Social Strategy & Copywriting).** Zero API key requirements; safe by design.

### 6.2 Instagram Content Studio (`instagram-agent-skill` by Jeet1309)
- **Repository:** `https://github.com/Jeet1309/instagram-agent-skill`
- **Pinned Commit SHA:** `19a005aed06fe575cb99d8d3a472dbfdf0ff6d3e`
- **License:** MIT License
- **Security Assessment:** **Score: 100 (Severity: CRITICAL).** Bundles third-party Apify scraping clients and automated DM routines.
- **Adoption Recommendation:** **SELECTIVE ADAPTATION ONLY.** Adopt its Reel beat-sheet templates; reject its automated DM and scraping scripts.

---

## 7. Audio & Voice Candidates

### 7.1 Earshot
- **Repository:** `https://github.com/Leonxlnx/earshot`
- **Pinned Commit SHA:** `7a7f7c5c70d4a763a1eca4b3666af7c77e313f97`
- **License:** MIT License
- **Runtime & Manifests:** Python 3.10+ (`pyproject.toml`).
- **Skills Found:** `skills/earshot/SKILL.md`, `skills/real-sound/SKILL.md`.
- **Architectural Role:** AI agent sound design, foley generation, audio recipe tuning, and audio critique/listening model.
- **Security Assessment:** **Score: 30 (Severity: MEDIUM, 0 Critical, 0 High).**
- **Adoption Recommendation:** **ADOPT (Audio & Sound Design Family).**

### 7.2 Voice Studio
- **Repository:** `https://github.com/voicestudiohq/voicestudio`
- **Pinned Commit SHA:** `51a0cf64aa7b2091aaab41a85b271a680410e500`
- **License:** MIT License
- **Skills Found:** `skills/voicestudio-mcp/SKILL.md`, `skills/voicestudio-cli/SKILL.md`.
- **Architectural Role:** Local and cloud-compatible text-to-speech, voice cloning, and transcription.
- **Security Assessment:** **Score: 16 (Severity: LOW, 0 Critical, 0 High).**
- **Adoption Recommendation:** **ADOPT (Voice & Narration Family).**

---

## 8. Research & Document Candidates

### 8.1 PaperOrchestra
- **Repository:** `https://github.com/Ar9av/PaperOrchestra`
- **Pinned Commit SHA:** `6a319132932ee031e2d759b0f7f5075cf77bd1cf`
- **License:** MIT License
- **Skills Found:** 9 skills (`skills/paper-orchestra/SKILL.md`, `skills/outline-agent/SKILL.md`, `skills/plotting-agent/SKILL.md`, `skills/content-refinement-agent/SKILL.md`).
- **Security Assessment:** **Score: 100 (Severity: CRITICAL).** Flagged for reading host agent cache directories (`.claude`, `.cursor`), unauthenticated LaTeX compilation calls, and multi-search API clients.
- **Adoption Recommendation:** **ADAPT UNDER SANDBOX.** Extract the multi-agent paper pipeline logic; constrain file reading to designated project inputs and run LaTeX compilation inside isolated Docker containers.


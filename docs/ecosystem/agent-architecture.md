# Nexus Agent Platform: Multi-Agent Architecture & Runtime Specification

## 1. Executive Overview

The **Nexus Agent Platform** is an enterprise-grade, extensible multi-agent execution environment designed to orchestrate complex creative, analytical, and technical workflows. While **n8n** serves as the central workflow orchestration and integration backbone (handling webhooks, persistent scheduling, API integrations, and human-in-the-loop notification dispatch), Nexus features a dedicated **Agent Runtime** responsible for autonomous decision-making, role-based delegation, dynamic capability selection, sandboxed tool execution, and stateful artifact lifecycle management.

```
+-----------------------------------------------------------------------------------+
|                               USER INTERFACE / CLIENTS                            |
|             (Web Dashboard / CLI / Chat Interfaces / REST & GraphQL APIs)         |
+-----------------------------------------------------------------------------------+
                                         |
                                         v
+-----------------------------------------------------------------------------------+
|                        n8n WORKFLOW ORCHESTRATION BACKBONE                        |
|   - Trigger Ingestion (Webhooks, Cron, Events)   - External Service Connectors    |
|   - Human-in-the-Loop Routing & Approvals        - Error Notification & Audits    |
+-----------------------------------------------------------------------------------+
                                         |
                                (Nexus Agent API)
                                         v
+-----------------------------------------------------------------------------------+
|                           NEXUS AGENT RUNTIME ENGINE                              |
|                                                                                   |
|  +-----------------------------------------------------------------------------+  |
|  |                           SUPERVISOR AGENT (ORCHESTRATOR)                   |  |
|  |  - Intent Decomposition (DAG)               - Capability Registry Matcher   |  |
|  |  - Specialist Agent Dispatcher              - Context Pruning & Tracing     |  |
|  |  - State Machine & Rollback Manager         - Consensus & Verification Jury |  |
|  +-----------------------------------------------------------------------------+  |
|         |                     |                     |                     |       |
|         v                     v                     v                     v       |
|  +--------------+    +--------------+    +--------------+    +--------------+     |
|  |  Research    |    |  Script &    |    |   3D Scene   |    |    Voice     | ... |
|  |  Specialist  |    |  Story Agent |    | (Blender/MCP)|    | Conversational|     |
|  +--------------+    +--------------+    +--------------+    +--------------+     |
|         |                     |                     |                     |       |
+---------|---------------------|---------------------|---------------------|-------+
          |                     |                     |                     |
          +---------------------+---------------------+---------------------+
                                         |
                                         v
+-----------------------------------------------------------------------------------+
|                          ISOLATED EXECUTION INFRASTRUCTURE                        |
|                                                                                   |
|  [Tier A: Control Plane]       [Tier B: Ephemeral Sandbox]   [Tier C: GPU Worker] |
|  - Postgres + pgvector         - Docker/gVisor Containers    - Blender Headless   |
|  - Redis Event Queue           - Playwright Browser Runner   - FFmpeg Transcoding |
|  - Caddy SSL Proxy             - Python/Node.js Code Sandboxes- Stable Diffusion  |
+-----------------------------------------------------------------------------------+
```

---

## 2. Co-Existence Model: n8n and Nexus Agent Runtime

A core architectural tenet of Nexus is that it is **neither a fork nor a replacement of n8n**. Instead, n8n and the Nexus Agent Runtime operate in a clear symbiotic hierarchy:

| Responsibility | n8n Orchestrator | Nexus Agent Runtime |
| :--- | :--- | :--- |
| **Primary Domain** | Deterministic business logic, API integrations, triggers, webhooks. | Non-deterministic reasoning, multi-step agent planning, tool selection. |
| **Trigger Handling** | Ingests triggers from GitHub, Telegram, Discord, Email, Webhooks. | Receives decomposed task payloads from n8n via authenticated HTTP/gRPC. |
| **Agent Execution Loop** | High-level orchestrator node calling the Nexus Runtime API. | Inner ReAct / Plan-and-Solve reasoning loop with specialized tool calls. |
| **State Persistence** | n8n execution database (workflow state, node outputs). | pgvector (long-term semantic memory), Postgres (DAG states & artifacts). |
| **Human Approvals** | Renders Slack/Email/UI approval gates with cryptographically signed tokens. | Halts execution at sensitive gates, emits approval requests, resumes on signal. |
| **Tool Execution** | Runs standard n8n integrations and external HTTP calls. | Executes dynamic MCP tools across isolated Tier B and Tier C worker nodes. |

---

## 3. The 10-Stage Supervisor Agent Lifecycle

Every complex multi-step request submitted to Nexus is governed by a **Supervisor Agent** that executes through a deterministic, 10-stage state machine.

```mermaid
stateDiagram-v2
    [*] --> Stage1_Understand
    Stage1_Understand --> Stage2_Plan: Validated Request
    Stage2_Plan --> Stage3_SelectAgents: DAG Generated
    Stage3_SelectAgents --> Stage4_SelectCapabilities: Specialist Roster Assembled
    Stage4_SelectCapabilities --> Stage5_AssignSandbox: MCP Tool Manifest Resolved
    Stage5_AssignSandbox --> Stage6_TrackExecution: Sandboxes Provisioned
    Stage6_TrackExecution --> Stage7_HandleFailures: Step Errored
    Stage7_HandleFailures --> Stage6_TrackExecution: Retry / Fallback
    Stage7_HandleFailures --> [*]: Unrecoverable Abort
    Stage6_TrackExecution --> Stage8_RequestApprovals: High-Risk Action Detected
    Stage8_RequestApprovals --> Stage6_TrackExecution: Approved
    Stage8_RequestApprovals --> [*]: Rejected by Human
    Stage6_TrackExecution --> Stage9_CollectResults: All Steps Completed
    Stage9_CollectResults --> Stage10_Deliver: Artifacts Validated by Jury
    Stage10_Deliver --> [*]: Final Package Stored & Notified
```

### Stage 1: Understand
- Ingests the initial prompt, contextual constraints, target formats, deadline, and resource budgets.
- Extracts multimodal inputs (reference images, audio briefs, brand guidelines).
- Validates prompt safety and authorization permissions against platform RBAC.

### Stage 2: Plan
- Decomposes the high-level objective into a **Directed Acyclic Graph (DAG)** of discrete subtasks.
- Identifies task dependencies, concurrency opportunities, and critical path milestones.
- Establishes explicit validation criteria (acceptance contracts) for each node in the DAG.

### Stage 3: Select Agents
- Maps each DAG task to one or more **Specialist Agents** based on required expertise.
- Assigns agent roles, system instructions, and dynamic memory contexts.
- Enforces delegation depth constraints to prevent unbounded subagent spawning.

### Stage 4: Select Capabilities
- Queries the **Capability Registry** for required tools and schemas.
- Filters available tools according to the agent's privilege level and security tier.
- Binds tool definitions (MCP, Python, HTTP) to the specialist agent's runtime context.

### Stage 5: Assign Sandbox & Resource Quotas
- Determines the required execution tier for each subtask:
  - **Tier A:** Lightweight control plane tasks (metadata, prompt transformations).
  - **Tier B:** Ephemeral sandboxes (isolated Chromium browser, Python code execution).
  - **Tier C:** Heavy GPU/compute workers (Blender Cycles render, local audio processing).
- Enforces resource limits (CPU quotas, memory caps, timeout limits).

### Stage 6: Track Execution
- Dispatches subtasks asynchronously across worker pools.
- Monitors progress, logs intermediate execution traces, and collects stdout/stderr streams.
- Manages inter-agent communication and data handoffs via immutable artifact identifiers.

### Stage 7: Handle Failures & Fallbacks
- Catches runtime exceptions, tool execution timeouts, and validation errors.
- Executes automated fallback strategies (e.g., fallback model switching, alternative tool selection).
- Triggers rollbacks to the last stable checkpoint if an unrecoverable step fails.

### Stage 8: Request Approvals
- Halts execution when reaching pre-defined **Approval Gates** (external publishing, high financial cost, critical filesystem operations).
- Emits cryptographic approval tokens via n8n notification nodes (Slack, Email, Webhook).
- Enforces tamper-proof state suspension until valid signature verification occurs.

### Stage 9: Collect & Verify Results
- Aggregates outputs, media files, and telemetry generated by specialist subagents.
- Invokes a **Reviewer/Jury Agent** to independently audit output quality, prompt compliance, and artifact integrity.
- Re-queues tasks that fail quality thresholds before proceeding to final delivery.

### Stage 10: Deliver
- Packages final deliverables (video files, 3D assets, source code, metadata manifests).
- Persists execution metadata, cost calculations, and token usage into PostgreSQL.
- Dispatches completion webhooks to n8n for user notification and downstream automation.

---

## 4. Specialist Agent Taxonomy & Roles

Nexus organizes agents into domain-specific specialist roles. Each specialist possesses a tightly scoped system prompt, dedicated capability bindings, and strict security boundaries.

| Agent Role | Primary Focus | Tools & Capability Bindings | Execution Tier |
| :--- | :--- | :--- | :--- |
| **Supervisor Agent** | Decomposition, scheduling, delegation, and state tracking. | Nexus Capability Registry, Agent Dispatcher, State Store. | Tier A (Control Plane) |
| **Research Agent** | Internet search, documentation lookup, technical fact retrieval. | Sandboxed Playwright MCP, arXiv API, Agent-Reach Container. | Tier B (Isolated Sandbox) |
| **Script & Storyboard Agent** | Narrative structure, hook design, A/V formatting, timing cues. | LLM reasoning, template engines, character sheet memory. | Tier A (Control Plane) |
| **3D Scene Agent** | Blender procedural generation, scene graphs, lighting, materials. | `blendrelay-mcp`, `blender-production`, Python bpy scripts. | Tier C (Compute Worker) |
| **Motion Graphics Agent** | Programmatic UI animation, typography, transition rendering. | `hyperframes` (Apache 2.0), Canvas/Three.js code generators. | Tier B / C (Compute) |
| **Voice & Sound Agent** | Speech synthesis, sound effect prompt generation, Foley design. | `voicestudio` MCP, `earshot` prompt engine, audio formatters. | Tier B / C (Compute) |
| **Assembly & Render Agent** | Video concatenation, audio mixing, multitrack timeline assembly. | `video-production-master`, FFmpeg hardware transcoders. | Tier C (Compute Worker) |
| **Reviewer / Jury Agent** | Quality assurance, fact-checking, audio sync, artifact audits. | Multimodal LLMs, frame sampling, structural linting tools. | Tier A (Control Plane) |
| **Social Strategy Agent** | Caption generation, hashtag strategy, multi-platform formatting. | `instagram-agent` (NateGold), metadata generators. | Tier A (Control Plane) |
| **Voice Conversational Agent** | Inbound/outbound telephony, real-time WebRTC dialogues, IVR, booking. | LiveKit/Pipecat, Twilio/Exotel, scoped MCP tools, SIP warm handoff. | Tier B (Gateway) / Tier E (APIs) |

### 4.1 Voice Conversational Agent Interaction Pattern
Unlike batch or asynchronous specialist agents, the **Voice Conversational Agent** operates under strict real-time audio constraints (glass-to-glass latency $< 800\text{ ms}$):
1. **Event-Driven Spawning:** Spawned via incoming SIP/WebRTC call webhooks or automated outbound dialing triggers from n8n workflows.
2. **Streaming Execution Loop:** Runs as an isolated streaming pipeline (Pipecat / LiveKit Agents) on Tier B, consuming audio packets and emitting synthesized speech chunks.
3. **Mid-Call Tool Handoffs:** Invokes scoped, read-only MCP tools synchronously during conversation (e.g. checking CRM records or appointment slots) with conversational acoustic fillers to mask external latency.
4. **Out-of-Band Destructive Action Gate:** Level 3 destructive actions (e.g. initiating payment or account changes) cannot be triggered by voice prompt alone; the Voice Agent dispatches an out-of-band verification token (SMS OTP or n8n approval request).
5. **Post-Call Synthesis & Handoff:** Upon call termination, the Voice Agent aggregates the call recording, generates an audited JSON transcript with PII redaction, extracts sentiment/action items, updates pgvector semantic memory, and returns execution metrics to the Supervisor and n8n.

---

## 5. Delegation Protocol & Safeguards

To prevent uncontrolled recursion, token depletion, or circular dependencies across multi-agent trees, the Nexus Runtime implements strict operational constraints:

### 5.1 Maximum Delegation Depth (`MAX_DELEGATION_DEPTH = 3`)
- **Depth 0:** Root Supervisor Agent (orchestrates high-level workflow).
- **Depth 1:** Specialist Team Lead (e.g., Video Production Specialist).
- **Depth 2:** Sub-specialist Worker (e.g., Blender Procedural Mesh Generator).
- **Depth 3:** Leaf Execution Agent (e.g., Color Palette Validator).
- Any attempt to delegate beyond Depth 3 is intercepted by the runtime and aborted with an `EXCEEDED_MAX_DELEGATION_DEPTH` exception.

### 5.2 Context Window Pruning & Summary Passing
Subagents do **not** inherit the complete conversation history of the parent agent. Instead, the runtime enforces structured context distillation:
1. **Input Distillation:** The supervisor generates a self-contained, structured task brief containing only the specific requirements, constraints, and references needed by the subagent.
2. **Intermediate Artifact Handoff:** Large payloads (e.g., 3D model files, video frames, raw HTML) are written to shared object storage (`/var/nexus/artifacts/<task_id>/`) and passed as immutable URI references, never as raw text in LLM prompts.
3. **Output Compression:** Upon task completion, the subagent emits a compact JSON summary conforming to a predefined schema. Raw debugging logs are archived to OpenTelemetry traces and stripped from conversational context.

### 5.3 Distributed Tracing & Observability
Every agent execution and tool invocation is instrumented with OpenTelemetry standards:
- `trace_id`: Unique identifier across the entire end-to-end workflow execution.
- `span_id`: Unique identifier for each individual subtask or tool execution.
- `parent_span_id`: Links subagent actions to the supervisor's scheduling span.
- `agent_id` & `agent_role`: Identifies the executing entity for precise token usage and cost accounting.

---

## 6. State Machine, Checkpoints, and Rollback

The execution of any complex workflow is treated as a transactional state machine persisted in PostgreSQL.

```
[State: INITIALIZED]
       |
       v
[State: PLANNING] ---------> [Checkpoint: PLAN_APPROVED]
       |
       v
[State: EXECUTING] --------> [Checkpoint: ASSETS_GENERATED]
       |
       v
[State: ASSEMBLING] -------> [Checkpoint: RENDER_COMPLETED]
       |
       v
[State: REVIEWING] --------> [Checkpoint: QA_PASSED]
       |
       v
[State: DELIVERED]
```

### Checkpoint and Rollback Mechanics:
1. **Immutable Artifact Versioning:** Every intermediate artifact produced (script draft, 3D mesh `.blend`, rendered MP4, audio WAV) is cryptographically hashed (SHA-256) and tagged with its originating checkpoint.
2. **Failure Isolation:** If a subtask in the `ASSEMBLING` state fails (e.g., FFmpeg audio muxing mismatch), the engine does not restart the entire workflow. It restores the `ASSETS_GENERATED` checkpoint, preserves the valid 3D renders and voiceover files, and re-executes only the failed assembly step with adjusted parameters.
3. **Dead-Letter Logging:** Persistent failures after maximum retry limits ($N=3$) transition the state machine to `FAILED_PAUSED` and dispatch an incident payload to n8n for operator inspection.


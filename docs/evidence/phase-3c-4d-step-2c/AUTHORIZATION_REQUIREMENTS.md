# Phase 3C.4D Step 2C: Step 3 Explicit Authorization Requirements

**Date:** `2026-11-28`  
**Current Triple-Lock State:** **ALL DISABLED** (`SandboxGuardrailConfig.allow_live_execution=False`, `REAL_PROVIDER_BENCHMARKS_ENABLED` unset, `NEXUS_PHASE3C4B_LIVE_AUTHORIZED` unset).

---

## 1. Mandatory Approval Record Fields (Stage B Gate)

Step 3 MUST NOT begin, and none of the three live-execution locks may be changed, unless a separate written operator authorization explicitly specifies every field below:

| Field | Required Explicit Value / Constraint |
| :--- | :--- |
| **Environment** | Named isolated non-production sandbox environment (e.g., `local-sandbox`; `production`/`staging` forbidden) |
| **Credential Mode** | Explicit `CENTRAL` (single isolated non-production key set; zero prod credentials) |
| **Exact Providers** | Named subset only (e.g., `openrouter`, `deepgram`, and approved TTS provider `cartesia` or `elevenlabs`) |
| **Exact Model(s)** | Explicitly **`openai/gpt-4o-mini`** *(and whether fallback `openai/gpt-4o` is withheld vs separately authorized; Qwen & Astra Pro excluded)* |
| **Exact Session Count** | **`1`** isolated voice session (`max_sessions=1`, `max_concurrent_sessions=1`) |
| **Maximum Request Spend (`max_request_cost_usd`)** | Explicit operator-chosen numeric USD ceiling (currently `None` fail-closed) |
| **Maximum Total Spend (`max_spend_usd`)** | Numerical USD ceiling `<= 50.00 USD` (preserving `DEFAULT_SANDBOX_MAX_SPEND_USD = 50.00`) |
| **Maximum Duration (`max_duration_sec`)** | Explicit ceiling `<= 300.0` seconds |
| **Request / Prompt Caps** | Explicit bounded `max_requests` / `max_prompts` (e.g., `<= 25` requests / `<= 15` prompts or stricter) |
| **Approved Test Purpose** | Isolated Phase 3C.4D Step 3 single-session latency, barge-in, streaming TTS, & accounting qualification |
| **Approval Timestamp & Operator Identity** | Explicit ISO-8601 timestamp and named authorizing operator |

---

## 2. Preconditions Before Lock Activation

1. Non-production `CENTRAL` credentials provisioned out-of-band without printing values.
2. Selected TTS provider (`cartesia` or `elevenlabs`) workspace-tier pricing rate verified (`OF-2C-03`).
3. Stage A zero-network preflight passes cleanly on the target sandbox environment.
4. Operator explicitly authorizes toggling `allow_live_execution=True`, `REAL_PROVIDER_BENCHMARKS_ENABLED=true`, and `NEXUS_PHASE3C4B_LIVE_AUTHORIZED=true` for the bounded Step 3 window ONLY, with immediate unset/teardown afterward.

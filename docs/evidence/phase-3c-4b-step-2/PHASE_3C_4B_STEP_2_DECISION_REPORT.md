# Phase 3C.4B Step 2 Decision Report: CENTRAL Credential Live Sandbox Qualification

**Project:** Nexus Agent Platform  
**Phase:** `3C.4B` — **Step 2** (`CENTRAL` Credential Mode Live Sandbox Qualification)  
**Date:** `2026-11-27`  
**Live Outbound Spend Incurred:** `$0.00 USD` (`0` live requests executed)

---

## 1. Gate Decisions (§11)

| Target | Decision | Rationale |
| :--- | :---: | :--- |
| **Deepgram STT** | **NO-GO** | Failed §4 preflight (`CREDENTIAL_SOURCE_UNCONFIGURED`, `UNKNOWN_PROVIDER_PRICE`, `LIVE_EXECUTION_DISABLED`). Live qualification not executed. |
| **Cartesia TTS** | **NO-GO** | Failed §4 preflight (`CREDENTIAL_SOURCE_UNCONFIGURED`, `UNKNOWN_PROVIDER_PRICE`, `LIVE_EXECUTION_DISABLED`). Live qualification not executed. |
| **ElevenLabs TTS** | **NO-GO** | Failed §4 preflight (`CREDENTIAL_SOURCE_UNCONFIGURED`, `UNKNOWN_PROVIDER_PRICE`, `LIVE_EXECUTION_DISABLED`). Live qualification not executed. |
| **OpenRouter LLM** | **NO-GO** | Failed §4 preflight (`CREDENTIAL_SOURCE_UNCONFIGURED`, `0` `__nexus_central__` rows, no approved sandbox model configured, `UNKNOWN_PROVIDER_PRICE`, `LIVE_EXECUTION_DISABLED`). Live qualification not executed. |
| **Integrated Live Pipeline** (`LiveKit -> Deepgram -> OpenRouter -> Cartesia/ElevenLabs -> LiveKit`) | **NO-GO** | Cannot execute or qualify integrated cloud voice pipeline without cleared Step 2 live provider legs. *(Non-live Phase 3C.4A SFU & Step 1 guardrails suite remains passing at `57/57`.)* |
| **Production Readiness** | **NOT CLEARED** | Live sandbox qualification did not run; staging/production/carrier traffic remains strictly unauthorized. |

---

## 2. Fail-Closed Stop Verification

Preflight halted cleanly per §4 and §9 with zero live network calls, zero secret exposure, zero fallback to `TENANT` mode, and zero modifications to source or protected Phase 3B / Phase 3C.4A files.

## 3. Prerequisites to Re-Attempt Step 2

1. Provision dedicated non-production `CENTRAL` sandbox credentials out-of-band in an approved local secret store or sandbox environment (`NEXUS_SANDBOX_{DEEPGRAM,CARTESIA,ELEVENLABS,OPENROUTER}_API_KEY` or `*_API_KEY` / encrypted `__nexus_central__` DB entry + `NEXUS_MASTER_KEY`) — without pasting secrets into chat.
2. Provision explicit bounded worst-case unit pricing (`pricing_usd_per_request`) for `deepgram`, `cartesia`, `elevenlabs`, and the explicitly selected approved OpenRouter sandbox model so `SandboxGuardrailController` can enforce pre-dispatch USD `50.00` reservations without `UNKNOWN_PROVIDER_PRICE`.
3. Enable `REAL_PROVIDER_BENCHMARKS_ENABLED=true` and `NEXUS_PHASE3C4B_LIVE_AUTHORIZED=true` strictly for the isolated sandbox qualification execution window.

**Stopped after Step 2 as instructed. Steps 3–4 were not executed.**

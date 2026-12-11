# Phase 3C.4B Step 2: Spend & Usage Reconciliation

**Date:** `2026-11-27`  
**Approved Hard Spend Ceiling:** `USD 50.00` (maximum cap, not spending target)

---

## 1. Budget & Usage Accounting

| Counter / Bucket | Approved Limit | Step 2 Actual | Notes |
| :--- | :---: | :---: | :--- |
| Estimated reserved USD | `<= 50.00` | `$0.00` | Zero live reservations permitted |
| Retained ambiguous USD | `<= 50.00` | `$0.00` | Zero ambiguous dispatches |
| Confirmed live provider spend USD | `<= 50.00` | `$0.00` | Zero outbound provider requests dispatched |
| Remaining authorized sandbox ceiling USD | `50.00` | `$50.00` | Intact / untouched |
| Live provider requests dispatched | `100` | `0` | Stopped at preflight gate |
| Live prompts dispatched | `50` | `0` | Stopped at preflight gate |
| Live sandbox sessions started | `10` | `0` | Stopped at preflight gate |
| Peak live concurrent sessions | `2` | `0` | Stopped at preflight gate |

---

## 2. Pricing Reconciliation Gap (`UNKNOWN_PROVIDER_PRICE`)

- `SandboxGuardrailController(config=SandboxGuardrailConfig())` failed closed (`UNKNOWN_PROVIDER_PRICE`) for `deepgram`, `cartesia`, `elevenlabs`, and `openrouter`.
- [pricing_catalogue.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/pricing_catalogue.py) defines token-based rates for 6 OpenRouter models, but has **no** pricing records for Deepgram STT, Cartesia TTS, or ElevenLabs TTS, and no worst-case per-request ceiling table for pre-dispatch `SandboxGuardrailController` reservations.
- Per §2 & §9 (*"Unknown provider pricing must fail closed"*, *"Stop if actual provider billing cannot be reconciled safely within the approved ceiling"*), live runs cannot start until bounded per-request unit ceilings are explicitly provisioned and verified.

# Phase 3C.4D Step 2H: Cartesia Stock Voice Shortlist

**Date:** `2026-11-28`  
**Decision Status:** **`VOICE_SELECTION_PENDING`** *(Zero verified stock Cartesia voices in repository; zero network calls made)*

---

## 1. Repository Voice Identifier Audit

| Identifier Observed in Repo | Location | Status | Finding |
| :--- | :--- | :--- | :--- |
| `a0e99841-438c-4a64-b679-ae501e7d6091` | [config.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/config.py#L37), [config.example.json](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/config.example.json#L23), [cartesia_tts.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/speech/cartesia_tts.py#L27) | **UNVERIFIED PLACEHOLDER** *(Do Not Select)* | Legacy PoC placeholder UUID; no language, accent, gender presentation, or stock non-cloned status metadata verified in repo or Startup account. |
| `sonic-english-conversational-01` | `docs/architecture/unified-runtime-api.md:89` | **UNVERIFIED EXAMPLE** *(Do Not Select)* | Architecture doc example slug, not a verified Cartesia API voice UUID. |

---

## 2. Recorded Model & API Version Drift Note (For Later Verification)

* **Phase 3C `CartesiaStreamingTTS` ([cartesia_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/cartesia_adapter.py#L61-L62)):** Configures `model_id = "sonic-3"` and `api_version = "2024-06-10"`.
* **Legacy PoC `config.py` / `config.example.json`:** Lists `model_id = "sonic-3.6"`.
* Preserved untouched in Step 2H; operator must verify `"sonic-3"` and `"2024-06-10"` compatibility in their Cartesia Startup workspace prior to live Step 3.

---

## 3. Exact Non-Secret Voice Metadata Required From Cartesia Dashboard / Public Stock Catalogue

Operator must supply 2–3 non-cloned stock candidates with all fields below verified from the Cartesia dashboard:
1. `voice_id` (exact UUID)
2. `voice_name`
3. `language` (must match `en` / `en-US`)
4. `accent` & `gender_presentation`
5. `is_cloned_voice` (MUST be **`False`** — stock catalog voice only; `consent_record_id=None`)
6. `supported_model` (confirm `"sonic-3"` compatibility) and `verified_source` + `verification_date`

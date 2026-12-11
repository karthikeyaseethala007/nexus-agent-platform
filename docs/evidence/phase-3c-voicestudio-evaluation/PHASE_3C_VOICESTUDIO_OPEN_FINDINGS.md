# Phase 3C: VoiceStudio Open Findings & Recommendations

**Evaluation Date:** 2026-11-27  
**Upstream Retrieval Provenance:**
- Repository: `https://github.com/debpalash/VoiceStudio`
- Commit SHA: `a9c0b550ea1322f97cfc052632c8f0450b153794` (`2026-11-27T08:58:03Z`, `pushed_at: 2026-11-27T12:43:08Z`)
- Latest Release Tag: `v0.5.9-beta.9` (`2026-11-23T18:26:14Z`)

---

## 1. Open Findings Summary (Must Resolve Before Promotion)

| ID | Severity | Domain | Open Finding |
| :--- | :--- | :--- | :--- |
| **F-01** | **CRITICAL** | Licensing & Legal | **Commercial Licensing Blocked Across All Bundled Catalog Models:** VoiceStudio itself is licensed `AGPL-3.0-only`, default `k2-fsa/OmniVoice` pairs Apache-2.0 code with `CC-BY-NC` weights + Boson Higgs Audio 2 + Meta Llama 3 tokenizer, and all `75` catalog entries in `backend/config/model_licenses.json` currently show `commercial_use: false` with incomplete legal evidence. PyAV `15.1.0` (FFmpeg/x264/x265) also carries unresolved codec/GPL redistribution review notes. |
| **F-02** | **CRITICAL** | Real-Time Telephony | **Streaming TTS Not Qualified for LiveKit Telephony:** Only `MLXAudioBackend` produces true token/frame streaming (serialized behind global single-slot `_native_pcm_lock`, yielding HTTP `429` or contention on concurrent calls); other backends buffer full sentences before emitting 200 ms (`CHUNK_SAMPLES = 4800`) PCM16 chunks. `/ws/tts` lacks mid-utterance JSON `"cancel"` handling (disconnect-only barge-in), and `docs/benchmarks.md` lists zero verified benchmark numbers. |
| **F-03** | **HIGH** | Security & Auth | **Loopback Trust Bypass & Missing Multi-Tenancy:** Default localhost mode grants full `LOOPBACK` privilege (`admin` + `native` + `consume`), bypassing `OMNIVOICE_API_KEY` and Share PIN checks. Voice profiles lack tenant/user isolation, HTTP MCP exposes voice creation/cloning (`clone_voice`, `design_voice`) broadly, and `X-OmniVoice-Client-Id` is client-asserted. Deployment requires strict network-namespace isolation (`OMNIVOICE_SERVER_MODE=1` + `OMNIVOICE_API_KEY`) behind an authenticating Nexus proxy and explicit tenant voice-consent controls (§9). |
| **F-04** | **HIGH** | Hardware & Concurrency | **16 GiB Unified RAM & Non-GPU Docker Constraints on Target Mac:** Host (`Apple M5`, `arm64`, `Metal 4`, `342 GiB` free disk, `macOS 27.2.1`) supports native macOS execution with limitations, but `16 GiB` RAM matches upstream's documented OOM/memory-pressure threshold (`~8s` cold load + heavy-load warnings in `docs/performance.md` / `tts_stream.py`). Docker on macOS cannot access Apple GPU (MPS/MLX). Additionally, source builds require Python `3.11`, Node `22`, and `bun@1.4.2`, whereas host PATH has Python `3.14.6`, Node `v24.18.0`, and no `bun`. |
| **F-05** | **MEDIUM** | Integration & Observability | **Unverified Runtime Behavior & Custom HTTP MCP Transport:** VoiceStudio exposes no native Prometheus telemetry (`get_live_usage()` exists internally without `/metrics`), uses HTTP Streamable `/mcp/` + `stdio` rather than Nexus Model Manager accounting hooks, and still needs a dedicated Nexus `BaseTTS`/`BaseSTT` wrapper (proposed `BaseVoiceStudioAdapter`) plus Model Manager provider mapping (`local` tier). |

---

## 2. Official Documentation vs. Unverified Assumptions Matrix

This evaluation strictly separates directly observed repository code/docs from claims that remain unverified until isolated runtime testing is approved:

| Statement / Behavior | Status | Source / Basis |
| :--- | :--- | :--- |
| App license is `AGPL-3.0-only`, commit `a9c0b550ea1322f97cfc052632c8f0450b153794`, tag `v0.5.9-beta.9`, `75` catalog models all have `commercial_use: false`. | **Verified (Source)** | Directly read `package.json` and `backend/config/model_licenses.json` (`2026-11-27`). |
| `WS /ws/tts` uses `CHUNK_SAMPLES = 4800` (200ms @ 24kHz PCM16), emits `"start"` / `"done"` (`ttfa_ms`, `rtf`, `gen_time_s`, `duration_s`), and only `MLXAudioBackend` streams natively behind `_native_pcm_lock`. | **Verified (Source)** | Directly read `backend/api/routers/tts_stream.py`. |
| Loopback bypasses `OMNIVOICE_API_KEY`; `OMNIVOICE_SERVER_MODE=1` + key required when exposed; `X-OmniVoice-Client-Id` trust and MCP tools (`generate_speech`, `clone_voice`, `describe_voice`, `design_voice`, `transcribe`, `list_voices`, `check_health`, etc.) exist. | **Verified (Source)** | Directly read upstream auth/middleware and MCP server source files. |
| Linux Docker containers on Apple Silicon cannot use MPS/MLX; packaged macOS app requires `macOS 13.3+` Apple Silicon and `~10 GB free disk`; `docs/benchmarks.md` has zero verified rows (`_none yet_`). | **Verified (Docs)** | Directly read `docs/install/docker.md`, `docs/install/macos.md`, `docs/benchmarks.md`. |
| Host machine is `Apple M5` (`arm64`, 10 CPU / 8 GPU cores, `Metal 4`), `16 GiB` RAM, `342 GiB` free disk, `macOS 27.2.1` (`26B131`), Python `3.14.6`, FFmpeg `9.0.2`, Node `v24.18.0`, Bun `NOT_INSTALLED`. | **Verified (Host OS)** | Directly observed via read-only OS/CLI checks on `2026-11-27`. |
| Actual Apple M5 Metal/MLX warm/cold TTFA (`ms`), RTF, ASR latency, sustained memory RSS, and barge-in cancellation behavior on `macOS 27.2.1`. | **Unverified (Runtime)** | VoiceStudio was not installed and zero weights/benchmarks were run under Phase 3C boundaries. |
| Packaged DMG sidecar behavior on `macOS 27.2.1` (bundled Python `3.11` / PyAV / MLX compatibility without touching host Python `3.14.6`). | **Unverified (Runtime)** | Installation intentionally withheld pending Phase 3C gate review. |
| Legal clearance of any alternative open-weight model inside VoiceStudio for commercial telephony or offline Nexus audio generation. | **Unverified (Legal)** | Requires legal/compliance review of exact target weights, upstream AGPL-3.0 network/process boundary, and FFmpeg/x264/x265 codec obligations. |

---

## 3. Recommended Next Step Options (Awaiting User Approval)

**Release Gate Posture:**  
- **Staging:** `NO-GO`  
- **Production:** `NO-GO`  
- **Host Mutations Performed in Phase 3C:** `NONE` (only evaluation markdown reports added under `docs/evidence/phase-3c-voicestudio-evaluation/`).

**Recommended Single Next Step:**  
Decide between the two viable tracks below **before** installing any software or downloading model weights:

1. **Track A (Recommended if Offline Non-Commercial / Internal R&D Audio Tooling Is Desired First):** Approve an **isolated local PoC sandbox** on this Mac (packaged native macOS sidecar or isolated `uv` Python `3.11` venv configured with `OMNIVOICE_SERVER_MODE=1`, `OMNIVOICE_API_KEY`, and strictly bound behind a dedicated Nexus adapter), run the Phase 3C Benchmark Plan (`PHASE_3C_VOICESTUDIO_BENCHMARK_PLAN.md`) on a single verified open-weight model, and collect real M5 TTFA/RTF/RAM measurements.
2. **Track B (Recommended if Commercial Real-Time Voice Telephony Is the Primary Goal):** Defer VoiceStudio integration for telephony (`CartesiaTTS` / `ElevenLabsTTS` / `DeepgramSTT` remain unchanged) until legal review clears at least one commercially licensed commercial-grade streaming model and VoiceStudio removes global single-slot `_native_pcm_lock` serialization + adds explicit WebSocket barge-in cancellation.

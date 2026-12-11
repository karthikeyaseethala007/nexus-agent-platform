# Nexus Agent Platform — Phase 3C: VoiceStudio API Compatibility Report

**Retrieval Date:** `2026-11-27`  
**Upstream Reference:** `https://github.com/debpalash/VoiceStudio` (commit `a9c0b550ea1322f97cfc052632c8f0450b153794`, `v0.5.9-beta.9`)  
**Scope:** Static source & documentation analysis of VoiceStudio's four integration surfaces (`A–D`). Runtime live execution not performed in Phase 3C.

---

## 1. Interface A: Local REST API

Inspected upstream routers: `backend/api/routers/generation.py`, `profiles.py`, `describe_voice.py`, `engines.py`, `media_tools.py`, `openai_compat.py`, `dependencies.py`.

| Capability | Upstream Endpoint(s) | Auth Gate | Request / Response Behavior |
|---|---|---|---|
| **TTS Synthesis** | `POST /generate` (`multipart/form-data` or `Form`) | `require_consumer` (unauthenticated on loopback `127.0.0.1`!) | Accepts `text`, `language`, `profile_id`, `engine`, `preset_voice`, `instruct`, `emotion`, `wav_bits` (`16`/`24`/`32`), `stream` (`false`/`true`). When `stream=false`, returns `StreamingResponse(media_type="audio/wav")` bytes + headers (`X-Audio-Id`, `X-Gen-Time`, `X-Audio-Path`, `X-Audio-Duration`). When `stream=true`, returns NDJSON (`start` -> base64 PCM16 `chunk` events -> `done` + WAV finalized to disk). |
| **Voice Listing & Profiles** | `GET /profiles`, `POST /profiles`, `GET /PUT /DELETE /profiles/{id}`, `PUT /GET /profiles/{id}/audio`, `POST/DELETE /profiles/{id}/consent`, `POST/DELETE /profiles/{id}/attestation`, `POST /profiles/{id}/lock` | `require_consumer_reads_admin_writes` (reads open to consumers; writes/deletes admin-gated over non-loopback remote HTTP, **open on loopback**!) | Stores SQLite metadata + local filesystem clips under `VOICES_DIR`. Supports `ref_audio_path`, `ref_text`, `verified_own_voice`, `consent_audio_path`, `consent_basis`. No multi-tenant `tenant_id` isolation column in core profile API. |
| **Voice Design** | `POST /design/describe` (+ `/generate` `description` / `instruct` / `design_recipe`) | Open / consumer (`describe_voice.py`) | Maps free-text voice descriptions onto engine design vocabulary (`tags` for OmniVoice or freeform for VoxCPM2). |
| **Transcription** | `POST /transcribe` (plus OpenAI `/v1/audio/transcriptions`) | Consumer (`require_consumer`) | Accepts multipart audio upload; dispatches to configured ASR backend (`WhisperX`, `Faster-Whisper`, `MLX Whisper`, `Parakeet-MLX`, `FunASR`, etc.). |
| **Engine Catalogue & Health** | `GET /health`, `GET /engines`, `GET /engines/tts`, `GET /engines/asr`, `POST .../select` | Reads open; engine switches/downloads `require_admin` | Lists installed/available engines, `max_ref_seconds`, `ref_strategy`, routing compute status, and triggers GPU eviction on switches. |
| **OpenAPI / Errors / Timeouts** | `/openapi.json`, HTTP 403 (`ModelLicenceNotAccepted`), 429 (`Retry-After`), 503 (`GpuPoolBusyError`), `generate_timeout_s(...)` | Standard FastAPI JSON `{"detail": ...}` (except `/v1/*` OpenAI envelope) | Output WAV takes are saved locally on disk with `X-Audio-Id` and accessible under `/audio/{audio_id}` / history; **files accumulate locally unless deleted/pruned**. |

---

## 2. Interface B: Streaming API (`backend/api/routers/tts_stream.py` & `POST /v1/audio/speech`)

1. **WebSocket `WS /ws/tts` (`tts_stream.py:L346-L560`):**
   - Auth: `await require_ws_access(websocket)` before `accept()` (allows loopback & `OMNIVOICE_TRUSTED_NETWORKS`, or `OMNIVOICE_API_KEY`; **Share PIN does NOT authorize WebSockets**!).
   - Wire protocol:
     - Client -> Server JSON: `{"text": "...", "voice": "profile_id", "engine": "...", "language": "..."}`
     - Server -> Client JSON: `{"type": "start", "sample_rate": sr, "channels": 1, "format": "pcm16", "engine": backend.id}`
     - Server -> Client Binary: raw PCM16 mono chunks (`CHUNK_SAMPLES = 4800` samples = `9600` bytes = `200ms` @ `24000 Hz`, configurable via `OMNIVOICE_STREAM_CHUNK`)
     - Server -> Client JSON: `{"type": "done", "duration_s": ..., "gen_time_s": ..., "ttfa_ms": ..., "rtf": ..., "samples": ..., "sample_rate": sr, "engine": backend.id}` (or `{"type": "error", "detail": ...}`)
   - **Critical Finding — Incremental vs Sentence-Chunked Generation:**
     - **ONLY `MLXAudioBackend`** (`tts_backend.py:L3369-L3372`) overrides `can_stream()` / `stream_audio()` for incremental generation — AND `_native_pcm_stream()` (`openai_compat.py:L684-L685`) acquires a **single global non-blocking mutex `_native_pcm_lock` (`max_workers=1`)**, immediately returning `HTTP 429 Retry-After: 1` if a second native stream starts concurrently!
     - **Every other backend** (including default `OmniVoiceBackend`, `VoxCPM2Backend`, `CosyVoiceBackend`, `KittenTTSBackend`, `SherpaOnnxBackend`) runs `render_stream_sentence()`: it synthesizes an **entire sentence to a full waveform**, applies mastering/normalization/AudioSeal watermarking, resamples to PCM16, and **then** slices that finished sentence into 200ms binary frames (`_ws_pcm_chunks(..., native=False)`). Therefore, WebSocket `first_audio_at` / `ttfa_ms` equals **full first-sentence synthesis latency** (plus model load if cold), NOT sub-100ms token-streaming!
   - **Cancellation & Backpressure:**
     - `ws_tts` does **not** read incoming WebSocket control frames concurrently while streaming a turn (no `{"type": "cancel"}` mid-stream handler); interruption requires **closing/disconnecting the WebSocket**, relying on `send_timeout` (`wait_for(send_bytes, timeout=send_timeout)`) for slow consumers and `diagnostic_epoch` / `CancelScope` teardown.
   - **Session IDs:** No per-request client `correlation_id` / `context_id` field is echoed in `/ws/tts` frames (unlike Cartesia's `context_id`).

2. **HTTP SSE / Raw Streaming (`POST /v1/audio/speech`, `POST /generate?stream=true`):**
   - `POST /v1/audio/speech` supports `stream_format="audio"` (default raw byte streaming) and `stream_format="sse"` emitting `data: {"type": "speech.audio.delta", "audio": "<b64>"}` -> `speech.audio.done`, with `_PrimedSpeechResponse` bounding client read stalls (`send_timeout`). Formats supported: `mp3`, `opus`, `aac`, `flac`, `wav`, `pcm` (`24 kHz 16-bit LE mono`; compressed formats require FFmpeg).

---

## 3. Interface C: MCP Integration (`backend/mcp_server.py`, `docs/mcp.md`)

- **Transport:** Mounted ASGI Streamable HTTP at `/mcp/` (and `/mcp`) plus standalone `python -m backend.mcp_server` stdio mode.
- **Documented Tools & Resources Verified in `backend/mcp_server.py`:**
  - **Safe Read / Discovery Tools:** `list_voices`, `list_personalities`, `list_languages`, `check_health`, resources `voice://{profile_id}` and `history://recent`.
  - **Generation & Design Tools:** `generate_speech`, `transcribe`, `describe_voice`.
  - **Privileged / High-Risk Profile Mutation Tools:** `clone_voice` (calls `POST /profiles` with reference audio), `design_voice` (calls `POST /design/describe` + `POST /profiles`).
  - *Note:* MCP exposes `list_voices` + `voice://{profile_id}`, `clone_voice`, `design_voice`, `describe_voice`, `generate_speech`, and `transcribe`, but **does not expose delete/update profile tools** (`PUT`/`DELETE /profiles/{id}` remain REST admin routes).
- **Auth & Privilege Subtlety (`mcp_server.py:L644-L706`):**
  - `stdio` MCP requests (`request is None`) receive full operator privilege (`mcp_caller_is_privileged == True`).
  - HTTP `/mcp/` requests without admin proof are stamped with `x-omnivoice-delegated: 1` (`DELEGATED_CALLER_HEADER`) so loopback re-entry cannot escalate to `require_admin`. **However**, `docs/mcp.md` documents that local HTTP MCP clients can still call consumption tools **including `clone_voice` and `design_voice` (`POST /profiles`)** without an admin key!
- **Nexus Policy Assignment:**
  - Ordinary Nexus Business Agents: allow ONLY `generate_speech` / `transcribe` / `list_voices` (filtered to tenant-approved voice IDs), NEVER raw `clone_voice` / `design_voice`.
  - Admin / Studio Operator Workflows: `clone_voice`, `design_voice`, profile lifecycle.
  - Offline Workflows (n8n): batch `generate_speech`, `transcribe`.

---

## 4. Interface D: OpenAI-Compatible Audio API (`backend/api/routers/openai_compat.py`)

- **Important Distinction (§4D):** This router implements **OpenAI Audio API** (`POST /v1/audio/speech`, `POST /v1/audio/transcriptions`, `POST /v1/audio/translations`, `GET /v1/models`, `GET /v1/models/{id}`, `GET /v1/audio/voices`) with `OpenAIErrorRoute` error formatting. It does **NOT** relate to Nexus's OpenRouter `/chat/completions` LLM gateway ([openrouter](file:///Users/karthikeya.s/Documents/agent/tests/test_p03_openrouter_gateway.py)) and **must remain a separate speech/audio adapter**.
- **Model/Voice Alias Behavior:** Maps OpenAI aliases (`tts-1`, `tts-1-hd`, `gpt-4o-mini-tts`; `whisper-1`, `gpt-4o-transcribe`, `gpt-4o-mini-transcribe`; `alloy`, `ash`, `coral`, etc.) to active VoiceStudio engines/defaults — convenient for OpenAI Audio SDK clients, but risky for strict Nexus billing/license pinning unless explicit engine IDs (`model="omnivoice"` etc.) are enforced and aliases disabled in Nexus wrapper!

---

## 5. Four-Interface Capability Matrix

| Criterion | A. Native REST (`/generate`, `/profiles`, `/transcribe`) | B. Streaming (`WS /ws/tts`, `/v1/audio/speech?stream_format=sse`) | C. MCP (`/mcp/`, `stdio`) | D. OpenAI Audio API (`/v1/audio/*`) |
|---|---|---|---|---|
| **TTS Audio Return** | `audio/wav` bytes (`stream=false`) or NDJSON (`stream=true`) | Binary PCM16 @ 24kHz frames (`WS`), SSE base64 or raw audio | Audio bytes / base64 or shared `output_path` (`OMNIVOICE_MCP_OUTPUT_MODE=files`) | `mp3`/`opus`/`aac`/`flac`/`wav`/`pcm` bytes or SSE |
| **True Sub-Sentence Token Streaming** | No (NDJSON is sentence/chunk-level) | **Only `MLXAudioBackend` (`max_workers=1` lock)**; others sentence-chunked | No | Only `MLXAudioBackend` when native PCM eligible |
| **Built-in Auth Default (Loopback)** | **Unauthenticated (`LOOPBACK` tier)** | **Unauthenticated (`LOOPBACK` tier)** | **Unauthenticated on stdio / loopback** | **Unauthenticated (`LOOPBACK` tier)** |
| **Voice Cloning / Profile Create** | `POST /profiles` | Read-only (uses `voice` ID) | `clone_voice`, `design_voice` (`POST /profiles`) | No (`speech`/`transcriptions` only) |
| **Tenant Isolation (`tenant_id`)** | None built-in | None built-in | `X-OmniVoice-Client-Id` (client-asserted, not tenant-enforced!) | None built-in |
| **Correlation / Idempotency IDs** | Returns `X-Audio-Id`; no client idempotency key | No client `context_id` / `request_id` on `/ws/tts` | Tool call ID at MCP framing layer only | No native idempotency key |
| **Nexus Role Fit** | Batch/offline synthesis & admin profile control | Experimental non-PSTN TTS / future qualified preview | Carefully scoped agent/admin tools behind RBAC | Easiest clean normalized audio/STT HTTP wrapper |

# Phase 3C: VoiceStudio Benchmark & Qualification Plan

**Evaluation Date:** 2026-11-27  
**Upstream Reference:** `https://github.com/debpalash/VoiceStudio` (commit `a9c0b550ea1322f97cfc052632c8f0450b153794`, release tag `v0.5.9-beta.9`)  
**Status:** Planned only — **zero benchmarks were executed** during Phase 3C, and **zero synthetic benchmark numbers are reported**.

---

## 1. Baseline Evidence Gap in Upstream Documentation

Inspection of upstream `docs/benchmarks.md` on `2026-11-27` confirmed:
- The upstream benchmark table currently records `_none yet_` (*"No verified rows yet"*).
- Upstream provides an in-repo benchmark harness (`uv run python scripts/bench_pipeline.py tts`) targeting warm short-line Real-Time Factor (RTF) and CUDA Peak VRAM (which reports `n/a` on Apple MPS, CPU, and subprocess engines).
- Upstream `docs/performance.md` notes ~`8s` lazy model weight loading on first generation on a `16 GB Apple Silicon M2` and unified-memory pressure risks, without structured P50/P95/P99 TTFA, throughput, or cancellation measurements across backends.

Because upstream publishes no verified numbers and Phase 3C prohibits local installation or weight downloads, local qualification requires executing the test matrix below in an isolated environment upon explicit approval.

---

## 2. Documented Telemetry & Interfaces to Capture

All benchmark scripts must capture VoiceStudio's native telemetry alongside OS-level resource counters:

| Interface / Tool | Documented Metrics & Signals |
| :--- | :--- |
| **`WS /ws/tts`** (`tts_stream.py`) | `"start"` JSON (`sample_rate`, `channels`, `format`, `engine`); monotonic wall-clock arrival timestamps for binary `pcm16` frames (`CHUNK_SAMPLES = 4800` default = `200 ms` @ 24 kHz mono); `"done"` JSON (`duration_s`, `gen_time_s`, `ttfa_ms`, `rtf`, `samples`, `sample_rate`, `engine`). |
| **HTTP `POST /generate`** | Response headers `X-Audio-Id`, `X-Gen-Time`, `X-Audio-Duration`, plus client-measured total HTTP round-trip latency and output duration (`duration_s`). |
| **HTTP `POST /v1/audio/speech` (OpenAI SSE)** | Time to first audio event, total completion time, plus HTTP `429` (`Retry-After: 1` when global `_native_pcm_lock` is held) and `503` (`GpuPoolBusyError`) counts. |
| **HTTP `POST /transcribe`** | Transcription wall-clock latency vs input audio duration (ASR RTF) and memory spike behavior. |
| **In-Repo Script** | `uv run python scripts/bench_pipeline.py tts` (warm short-line RTF). |
| **OS / Apple Silicon Host Monitors** | Process RSS and swap delta (`psutil` / Activity Monitor / `vm_stat`), Metal GPU memory footprint (where observable via Apple diagnostics), and macOS memory pressure / OS OOM kills (`Can't reach the local backend`). |
| **Barge-In / Cancellation Probe** | Time from client WebSocket disconnect (mid-stream) until backend inference actually stops generating and releases `_native_pcm_lock` / GPU compute. |

---

## 3. Reproducible Benchmark Test Matrix

Once an isolated VoiceStudio test instance is approved and launched (with `OMNIVOICE_SERVER_MODE=1` and `OMNIVOICE_API_KEY` enabled, and **clear-licensed weights only** if testing for commercial viability), execute every cell across both **Cold Start** (first request after idle/launch) and **Warm Steady-State** (`>= 10` measured runs after 2 warmup runs):

### 3.1 Prompt Length & Synthesis Matrix (Concurrency = 1)

| Test ID | Text Length Bucket | Endpoint / Mode | Backends to Compare |
| :--- | :--- | :--- | :--- |
| `B-TTS-S` | Short turn (`10–30 words`) | `POST /generate` & `WS /ws/tts` | `MLXAudioBackend` (true token/frame stream) vs non-streaming fallback backend |
| `B-TTS-M` | Medium turn (`50–100 words`) | `POST /generate` & `WS /ws/tts` | `MLXAudioBackend` vs default backend |
| `B-TTS-L` | Long narration (`200–500 words`) | `POST /generate` & `WS /ws/tts` | `MLXAudioBackend` vs default backend |
| `B-CLN-1` | Cloned voice (`5–10 s` reference + `30 words`) | `POST /profiles` + `POST /generate` / `WS /ws/tts` | Voice-cloning enabled path (verify cache hit vs uncached enrollment cost) |
| `B-DES-1` | Designed voice (`description prompt` + `30 words`) | `POST /design/describe` + `POST /generate` | Voice-design backend |
| `B-ASR-1` | Transcription (`10 s`, `60 s` WAV clips) | `POST /transcribe` | Local ASR engine + memory interaction when TTS engine is also loaded |

### 3.2 Concurrency & Contention Matrix (`10–30 words` & `50–100 words`)

| Test ID | Concurrent Requests | Target Focus |
| :--- | :--- | :--- |
| `B-CON-1` | `1` in-flight stream | Uncontended baseline P50 / P95 / P99 `ttfa_ms`, `rtf`, RSS, swap. |
| `B-CON-2` | `2` simultaneous streams / requests | Observe `_native_pcm_lock` serialization delay, `429 Retry-After: 1`, `503 GpuPoolBusyError`, and queueing behavior on `WS /ws/tts` vs `/v1/audio/speech`. |
| `B-CON-5` | `5` simultaneous requests | Stress test `16 GiB` unified memory pressure, swap growth, timeout rate, and OOM stability alongside baseline Nexus worker processes. |

### 3.3 Barge-In / Cancellation Test (`B-BARGE-1`)

Since `/ws/tts` currently lacks an application-level JSON `"cancel"` control message (cancellation relies on socket disconnect):
1. Open `WS /ws/tts` for a `200–500 word` prompt.
2. Receive `2` binary frames (~`400 ms` at `4800` samples/chunk), then immediately close the WebSocket from the client.
3. Immediately issue a fresh `10–30 word` request (`t = 0` at disconnect) and measure:
   - Time until backend abandons the cancelled generation vs runs to completion.
   - Added latency or `429`/`503` blocking experienced by the subsequent barge-in turn.

---

## 4. Qualification Gates (Pass/Fail Criteria)

A candidate configuration **passes** for its target Nexus tier only if all gates for that tier are met cleanly over repeated runs with zero OOM kills:

| Qualification Tier | Required Passing Thresholds |
| :--- | :--- |
| **Tier A: Offline Audio Production** (async asset generation behind Model Manager / n8n) | - `0` OOM kills or backend crashes across 20 consecutive runs (`50–100w` and `200–500w`)<br>- Predictable queuing or HTTP `429`/`503` retry behavior (no hung connections)<br>- Cleared commercial license for the tested model + dependency chain |
| **Tier B: Real-Time Conversational Telephony** (LiveKit + CarrierMediaEdge calls) | - Warm P95 `ttfa_ms <= 400 ms` for `10–30w` turns over `WS /ws/tts` (and documented chunk cadence compatible with `200 ms` or configurable `OMNIVOICE_STREAM_CHUNK`)<br>- Warm P95 `rtf < 0.5` so playback never starves<br>- Cancellation / barge-in release `< 250 ms` without stalling next turn on `_native_pcm_lock`<br>- Stable target concurrency (minimum `>= 2` parallel streams for small dev, higher for production) without `429`/`503` starvation or swap thrashing<br>- Cleared commercial license + authenticated network isolation |

Any candidate exceeding `16 GiB` host headroom (causing swap thrash or OS kill) or failing streaming TTFA/cancellation gates must remain blocked from real-time telephony.

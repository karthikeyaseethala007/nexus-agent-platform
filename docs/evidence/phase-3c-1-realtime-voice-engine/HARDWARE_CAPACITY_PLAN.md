# Nexus Agent Platform — Phase 3C.1: Hardware Capacity & Sizing Plan

**Date:** `2026-11-27`  
**Strict Accuracy Notice:** No local voice models or heavy inference workloads were installed or executed in Phase 3C.1. Section 1 states **directly observed** local host hardware specs; Sections 2–5 present **architectural planning budgets and assumptions** that must be calibrated with isolated measurements in Phase 3C.2 before production capacity commitments.

---

## 1. Verified Local Development Host Profile (Observed)

| Parameter | Observed Spec | Qualification Role |
| :--- | :--- | :--- |
| **Architecture & SoC** | `arm64`, `Apple M5` | Local dev & single-session R&D qualification ONLY |
| **CPU / GPU** | `10` CPU cores (`4` perf, `6` eff), `8` GPU cores (`Metal 4`) | Native macOS MLX / MPS execution possible; **no GPU in Linux Docker containers** |
| **Unified Memory** | `17179869184` bytes (`16 GiB`) | Tight unified CPU+GPU memory envelope; upstream docs warn of 16 GB OOM risk under multi-model load |
| **Free Disk (`/`)** | `342 GiB` available (`460 GiB` total) | Sufficient for R&D dev trees; zero weights downloaded in Phase 3C.1 |
| **OS & Base Tooling** | `macOS 27.2.1` (`26B131`), Python `3.14.6` (`.venv` pytest `9.2.0`), FFmpeg `9.0.2`, Node `v24.18.0`, Bun `NOT_INSTALLED` | Host cleanly preserves Phase 3C.1 tests (`0.29s`) |

---

## 2. CPU-Only Baseline vs. Native Apple Silicon Feasibility (§8)

- **CPU-Only Baseline (Dev / Docker Linux Emulation on Mac / Small CPU VM):**
  - Suitable ONLY for control-plane orchestration, PCM16 framing, G.711 mu-law transcoding, VAD (`Silero` small ONNX), synthetic test execution, and cloud-API STT/TTS relay (`Deepgram` / `Cartesia` / `ElevenLabs`).
  - Local neural TTS/ASR inference on CPU-only (especially `linux/amd64` emulation on Apple Silicon) is unsuited for conversational telephony (`< 400 ms` P95 TTFA target) and runs slowly relative to Metal/CUDA accelerators (exact M5 CPU RTF unmeasured).
- **Native Apple Silicon (`M5`, `16 GiB`, `Metal 4`) Feasibility:**
  - **Container Constraint:** Docker Desktop / Linux containers on macOS **cannot pass Apple Metal or MLX GPU access** into containers. Native macOS processes are mandatory to use the `8`-core M5 GPU.
  - **Single-Session Dev Feasibility:** Feasible as an **isolated development & initial 1-session benchmark host** for small quantized TTS + lightweight streaming STT/VAD, provided browser/IDE memory bloat is closed during runs.
  - **Concurrency Ceiling:** Because CPU, GPU weights, KV/feature caches, OS kernel, LiveKit/Postgres, and Python workers all compete within the same `16 GiB` unified RAM pool—and VoiceStudio's native streaming engine holds a global single-slot mutex (`_native_pcm_lock`)—`16 GiB` M5 is **not suitable for multi-call concurrent local neural hosting**.

---

## 3. Component Memory Budget (Planning Model — Unmeasured)

| Component / Tier | Planning RAM / VRAM Budget (Assumed, Per Node) | Notes |
| :--- | :--- | :--- |
| **macOS / Linux OS + System Daemons** | `~3.0 – 4.0 GiB` (macOS) / `~1.5 GiB` (Linux headless) | Baseline OS footprint |
| **Nexus Control Plane, PostgreSQL, Redis, LiveKit SFU (Dev)** | `~1.5 – 2.5 GiB` | Non-GPU control/media plane |
| **Nexus Voice Runtime + PCM Frame Buffers (`<= 64` frames/dir)** | `~150 – 300 MiB` base + `< 5 MiB` / active session | Bounded `64 x 640B`..`4KB` frames prevent buffer bloat |
| **Local Streaming VAD (`Silero`) + Audio Resampler** | `~150 – 250 MiB` | CPU-resident per worker |
| **Lightweight Local STT (e.g. small/base quantized Whisper/Moonshine)** | `~1.0 – 2.5 GiB` (unified/VRAM) | Larger `large-v3` models demand `~4–6+ GiB` |
| **Streaming Local TTS Engine (single small commercial candidate)** | `~1.5 – 4.0 GiB` (weight + Metal/CUDA workspace) | Large multi-B/GGUF models can reach `8–19 GiB`, immediately exhausting `16 GiB` host |
| **Per-Session Transient Overhead (Queues, State, Contexts)** | `~20 – 50 MiB` / session (control) + model batch/KV state | Strictly bounded via `max_input_queue_frames` / `max_output_queue_frames` |

---

## 4. Projected Session Scaling (`1`, `2`, `5`, `10` Concurrent Sessions)

| Concurrency | Apple M5 `16 GiB` Native Dev Host | Dedicated Linux GPU Inference Host (Projected Architecture) |
| :--- | :--- | :--- |
| **1 Concurrent Session** | **Feasible (Planning):** `~7–11 GiB` total host pressure (OS + Nexus + 1 small STT + 1 small TTS), leaving `~5–9 GiB` headroom. Initial qualification target environment. | **Trivial:** `1` GPU worker slot; low utilization. |
| **2 Concurrent Sessions** | **Tight / Conditional:** Fits ONLY if weights are shared read-only in one process (`~8–12 GiB`) and engine does **not** use a global single-slot `_native_pcm_lock`. Fails VoiceStudio native streaming concurrency (`max_workers=1` -> `429`). | **Feasible:** Requires dedicated non-locked batched/multi-stream TTS runtime. |
| **5 Concurrent Sessions** | **UNSUPPORTED on 16 GiB M5:** Unified memory pressure + Metal contention will push TTFA > 400 ms target and risk OS swap/OOM kill if large weights or concurrent ASR+TTS run. | **Minimum Staging Host:** Dedicated NVIDIA L4 (`24 GiB` VRAM) or A10G (`24 GiB` VRAM) with `32–64 GiB` system RAM + separate LiveKit/DB nodes. |
| **10 Concurrent Sessions** | **UNSUPPORTED on 16 GiB M5.** | **Dedicated Production Pod Sizing (Proposed):** `>= 1x` L40S (`48 GiB` VRAM) or `2x` L4 (`24 GiB` each) horizontally scaled across stateless GPU inference workers behind Nexus Model Manager, with separate dedicated CPU hosts (`8–16 vCPU`, `32 GiB` RAM) for LiveKit SFU, CarrierMediaEdge, and PostgreSQL. |

---

## 5. Dedicated Inference Host Requirements for Multi-Call Workloads

Before enabling `>= 5` concurrent calls with local/self-hosted speech models:
1. Isolate speech inference onto **dedicated Linux GPU nodes** (CUDA) separate from LiveKit SFU, CarrierMediaEdge, and PostgreSQL so GPU memory spikes or inference stalls cannot starve WebRTC packet forwarding or database lease renewals.
2. Require true multi-stream / batched streaming engines with **zero global single-slot locks** (eliminating the `_native_pcm_lock` `429` bottleneck observed in VoiceStudio).
3. Enforce Model Manager admission control bounded by per-node active stream gauges (`SpeechEngineHealth.active_streams < max_concurrent_streams`).

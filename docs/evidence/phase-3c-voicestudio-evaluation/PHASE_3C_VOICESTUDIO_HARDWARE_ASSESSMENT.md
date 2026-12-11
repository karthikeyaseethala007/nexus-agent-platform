# Phase 3C: VoiceStudio Hardware & Local Runtime Assessment

**Evaluation Date:** 2026-11-27  
**Upstream Reference:** `https://github.com/debpalash/VoiceStudio` (commit `a9c0b550ea1322f97cfc052632c8f0450b153794`, release tag `v0.5.9-beta.9`)  
**Scope:** Read-only local hardware and runtime assessment. VoiceStudio was **not** installed, model weights were **not** downloaded, and local environments were **not** modified.

---

## 1. Sanitized Machine Profile (Observed)

All measurements below were gathered with read-only OS and toolchain queries (no serial numbers, hardware UUIDs, usernames, home directory listings, or credentials collected):

| Component | Observed Value |
| :--- | :--- |
| Architecture | `arm64` (Apple Silicon) |
| CPU | `Apple M5`, `10` logical cores (`4` performance, `6` efficiency) |
| GPU / Accelerator | `Apple M5`, `8` GPU cores, `Metal 4` |
| Unified Memory (RAM) | `17179869184` bytes (`16 GiB`) |
| Root Filesystem (`/`) | `/dev/disk3s1s1` — `460Gi` total, `13Gi` used, `342Gi` available (`4%` used) |
| Operating System | `macOS 27.2.1` (`BuildVersion: 26B131`) |
| Python (host PATH) | `Python 3.14.6` (`/Library/Frameworks/Python.framework/Versions/3.14/bin/python3.14`); `python3.12` and `python3.13` not found in `PATH` |
| FFmpeg (host PATH) | `ffmpeg version 9.0.2` (built with Apple clang 21.0.0) |
| Node.js (host PATH) | `v24.18.0` |
| Bun (host PATH) | `NOT_INSTALLED` |

---

## 2. Upstream VoiceStudio Requirements (From Repository & Docs)

Per upstream VoiceStudio files retrieved on `2026-11-27`:

- **`docs/install/macos.md`:**
  - Requires `macOS 13.3 (Ventura) or newer` on **Apple Silicon**. Intel Mac (`x86_64`) local backend is unsupported because PyTorch wheels > `2.2.x` dropped Intel macOS builds.
  - Minimum `~10 GB free disk` baseline for the app, Python environment, and initial weights (additional models add multi-GB storage overhead; e.g., upstream catalog notes large weights such as `~18.93 GiB` for `Jmica/Drama-3-GGUF`).
  - Apple Silicon GPU acceleration runs automatically via Metal / MPS (or MLX on native macOS where configured).
  - Packaged macOS distribution bootstraps its own Python/FFmpeg/model runtime.
- **`docs/install/docker.md`:**
  - Container tags target `linux/amd64` (CPU / CUDA / ROCm) and `linux/arm64` (`-cuda-arm64` only).
  - Explicitly states: *"Apple Silicon: use the native macOS app. Linux containers cannot use an Apple GPU through MPS or MLX."* Running `linux/amd64` containers on Apple Silicon falls back to slow CPU emulation.
  - Docker deployments require `OMNIVOICE_SERVER_MODE=1` and `OMNIVOICE_API_KEY` because Docker NAT bypasses loopback assumptions.
- **`docs/performance.md` & `backend/api/routers/tts_stream.py`:**
  - Upstream documents `16 GB Apple Silicon M2` behavior: ~`8s` lazy weight load on first generation plus Metal kernel warmup, and explicit `16 GB` unified memory pressure warnings (`tts_stream.py:L389` notes 16 GB-Mac OOM risk under heavy loads or competing browser/application memory usage).
  - Concurrent TTS + ASR (such as dubbing) swaps TTS off to CPU while ASR runs to reduce unified-memory spikes.
- **Source Build Tooling Pins (`.python-version`, `.nvmrc`, `package.json`):**
  - `.python-version`: `3.11`
  - `.nvmrc`: `22`
  - `packageManager`: `bun@1.4.2`

---

## 3. Compatibility Classification Matrix

| Capability / Execution Path | Classification | Technical Basis |
| :--- | :--- | :--- |
| **Apple Silicon Native Execution (`arm64` + Metal)** | **Supported with limitations** | `Apple M5` (`arm64`, 10 CPU / 8 GPU cores, `Metal 4`) and `macOS 27.2.1` exceed the `macOS 13.3+` Apple Silicon baseline. GPU acceleration works natively on macOS, but `16 GiB` unified RAM puts the host right at upstream's documented OOM/pressure threshold. |
| **Disk Capacity (`342 GiB` available)** | **Supported** | Easily exceeds the `~10 GB` minimum baseline, leaving headroom for multiple model checkpoints and audio caches if later approved. |
| **16 GiB Unified Memory Under Concurrent Load** | **Supported with limitations** | Upstream explicitly documents OOM risk on 16 GB Apple Silicon Macs when large models, multiple engines (TTS + ASR), or competing host processes run simultaneously, plus single-slot serialization (`_native_pcm_lock`) on native streaming. Unsuitable for multi-call concurrency on this host. |
| **Packaged macOS App / Sidecar Path** | **Not yet verified** | Upstream docs state the macOS app bootstraps its own Python/FFmpeg/weights, avoiding host Python `3.14.6` / missing `bun` mismatches, but installation and runtime stability on `macOS 27.2.1` (`Metal 4`) were not executed under Phase 3C rules. |
| **Source-Tree / Dev Build (`uv` / Python / Node / Bun)** | **Unsupported (on current host PATH without isolated tooling)** | Current host has Python `3.14.6`, Node `v24.18.0`, and no `bun` (`NOT_INSTALLED`), whereas source pins specify Python `3.11`, Node `22`, and `bun@1.4.2`. Would require installing `bun@1.4.2` and an isolated Python `3.11` environment (e.g., via `uv`) if later approved. |
| **Local Docker Container with Apple GPU (MPS / MLX)** | **Unsupported** | Upstream `docs/install/docker.md` explicitly states Linux containers on Apple Silicon cannot access Apple GPU via MPS or MLX; `linux/amd64` emulation runs slowly on CPU. |
| **Host FFmpeg (`9.0.2`)** | **Supported with limitations** | `ffmpeg 9.0.2` is present on host PATH, though VoiceStudio Python runtime also declares PyAV `15.1.0` (bundled FFmpeg/x264/x265) and macOS packaged runtime bootstraps its own dependencies. |

---

## 4. Operational Implications for Nexus

1. **No Docker GPU Path on macOS Host:** If evaluated locally in a future phase on this Apple Silicon Mac, VoiceStudio must run as a **native macOS sidecar process** (never inside a Linux Docker container if GPU acceleration is expected), while still enforcing `OMNIVOICE_SERVER_MODE=1` and `OMNIVOICE_API_KEY` or isolated loopback controls at the Nexus boundary.
2. **Memory Ceiling (`16 GiB`) Dictates Single-Job / Offline Role:** Real-time telephony with multiple concurrent calls alongside LiveKit, PostgreSQL, Nexus workers, and LLM inference cannot safely share `16 GiB` unified memory with large local speech models. Even single-stream generation hits documented ~8 s cold-load latency on lazy load and risks memory pressure if multiple engines stay resident.
3. **Host Environment Kept Clean:** Zero changes were made to Python `3.14.6`, Node `v24.18.0`, `ffmpeg 9.0.2`, or Bun (`NOT_INSTALLED`) during Phase 3C. Any future source build requires explicit approval to provision isolated Python `3.11` and `bun@1.4.2`.

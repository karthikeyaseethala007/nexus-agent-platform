# Nexus Agent Platform — Phase 3C.2: Hardware Capacity Update

**Date:** `2026-11-27`  
**Observed Machine Constraints:** Apple M5 (`arm64`, `10` CPU / `8` GPU cores `Metal 4`, `16 GiB` unified memory, `342 GiB` available disk, `macOS 27.2.1`).

---

## 1. Evidence Classification Summary

- **Observed / Verified:** CPU-only Python control-plane, `BandLimitedAudioResampler`, `MuLawCodec`, `AudioStreamingPipeline`, `VoiceEngineMetricsExporter` (reading live process RSS via `psutil==7.2.2`), and local PostgreSQL 16.16 executed together cleanly inside `< 1.1s` test sweeps on the `16 GiB` Apple M5 host with zero memory exhaustion.
- **Not tested:** Multi-session local neural model inference, MPS/MLX GPU saturation, or `>= 5` concurrent calls (prohibited in Phase 3C.2 per §11).
- **Requires external approval:** Dedicated Linux CUDA GPU node procurement/provisioning prior to local neural multi-call load testing (`>= 5` simultaneous sessions).

---

## 2. Phase 3C.2 Hardware & Topology Guardrails (§11)

1. **M5 Remains Strictly Bounded:** Permitted for control-plane orchestration tests, cloud-provider WebSocket adapter tests, lightweight PostgreSQL RLS tests, and eventual 1-session local evaluation ONLY. Docker on macOS still has zero Apple GPU (MPS/MLX) access.
2. **Zero Model Weight Additions:** Zero neural weights or heavy inference packages were installed in `.venv` (`deepgram-sdk`, `cartesia`, `elevenlabs`, `VoiceStudio`, PyTorch weights remain unadded).
3. **Inference Node Isolation Plan Preserved:** Dedicated GPU inference host(s) (`L4` 24 GiB for initial multi-call staging; `L40S` 48 GiB or horizontally scaled `L4` pool for 10+ sessions) must run completely isolated from LiveKit SFU, CarrierMediaEdge, PostgreSQL, and the Nexus control plane so neural inference memory spikes cannot starve call state leases or WebRTC media packet forwarding.

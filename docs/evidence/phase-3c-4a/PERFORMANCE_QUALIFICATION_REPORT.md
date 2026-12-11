# Nexus Agent Platform — Phase 3C.4A: Performance Qualification Report

**Date:** `2026-11-27`  
**Attribution Rule (§7):** Measurements below strictly separate **(1) Real Local LiveKit SFU `v1.13.11` WebRTC metrics**, **(2) Injected Provider Transport timings**, and **(3) Unmeasured / External Production targets**. Cloud-provider and PSTN latency qualification remain **Not tested**.

---

## 1. Real Local SFU WebRTC Measurements (`livekit-server v1.13.11`, Apple M5 `16 GiB`)

| Metric | Category | Observed Measurement | Notes / Sample Count |
| :--- | :--- | :--- | :--- |
| **Worker WebRTC Connect** | **Real Local SFU** | `11.67 ms` (`worker_conn_ms`) | Real DTLS/ICE/Signaling to loopback SFU |
| **Client WebRTC Connect** | **Real Local SFU** | `16.22 ms` (`client_conn_ms`) | Real DTLS/ICE/Signaling to loopback SFU |
| **SFU-to-Worker Inbound Pacing** | **Real Local SFU** | `p50 = 19.986 ms`, `p95 = 20.944 ms`, `p99 = 25.477 ms` | `N = 37` frame deltas (`16000 Hz`, `20 ms`, `0` drops) |
| **Worker-to-SFU Publication Delay** | **Real Local SFU + `MediaEgressGate`** | `7.695 ms` (`livekit_publish_ms`) | Real `MediaEgressGate` -> `rtc.AudioSource.capture_frame` |
| **Client-Observed Outbound Pacing** | **Real Local SFU** | `p50 = 19.766 ms`, `p95 = 20.883 ms`, `p99 = 20.883 ms` | `N = 11` non-silent frame deltas (`24000 Hz`, `20 ms`) |
| **Turn Trigger -> Client First Audio** | **Hybrid (Mocked TTS + Real SFU)** | `74.56 ms` (`turn_to_client_audio_ms`) | Includes mocked LLM/TTS (`8.08 ms`) + Opus/SFU delivery (`~66 ms`) |
| **Client-Observed Last Old Frame (Barge-In)** | **Real Local SFU + Mocked Cancel** | `28.97 ms` (`last_old_rel_barge_ms`) | Last in-flight `440 Hz` Opus frame decoded after barge-in |
| **Client-Observed First New Frame (Barge-In)** | **Real Local SFU + Mocked TTS** | `48.16 ms` (`client_first_new_after_barge_ms`) | First `1320 Hz` Turn 2 frame received cleanly; `0` old frames afterward |
| **Disconnect Cleanup Time** | **Real Local SFU** | `7.64 ms` (`cleanup_ms`) | `w_room.disconnect()` + `host.shutdown_all()` |
| **Process CPU Delta & RSS Memory** | **Measured Host (`psutil`)** | `cpu_delta = 336.98 ms`; `rss = 290.56 -> 290.92 MiB` | `0.36 MiB` delta across full SFU multi-fault run (`284.31 MiB` Scenario A/B) |

---

## 2. Injected Provider Transport Measurements (NOT Real Cloud Providers)

| Metric | Category | Observed Mocked Value |
| :--- | :--- | :--- |
| **Audio Frame Ingestion & Pipeline** (`audio_frame_processing_ms`) | Synthetic Frame Harness | `0.278 ms` |
| **STT Delivery Delay** (`stt_delivery_ms`) | Injected `ScriptedWS` | `16.381 ms` |
| **LLM Turn Latency** (`llm_ttft_ms`) | Injected `ScriptedLLMAdapter` | `2.291 ms` |
| **TTS First Chunk** (`tts_first_chunk_ms`) | Injected `ScriptedWS` (`CartesiaStreamingTTS`) | `5.789 ms` |
| **Worker Local Barge-In** (`src_flush` + `pipe_flush` + `mock_cancel`) | Worker + Injected WS | `0.023 + 0.001 + 0.138 = 0.163 ms` |

---

## 3. Unmeasured Values

- Real cloud Deepgram/Cartesia/ElevenLabs/OpenRouter WAN RTT, real TTFA `p95`, real RTF, and PSTN Twilio/Exotel jitter remain **Unmeasured** (`REAL_PROVIDER_BENCHMARKS_ENABLED` unset/`false`).

# Nexus Agent Platform — Phase 3C.4A: Decision Report

**Date:** `2026-11-27`  
**Overall Phase 3C.4A Verdict:** **`GO` for Isolated WebRTC SFU Infrastructure / `CONDITIONAL GO` Toward Phase 3C.4B** — All 7 local SFU WebRTC qualification scenarios (A–G) plus PostgreSQL 16.16 fencing/consent, Phase 3C.1–3C.3 suites, and Phase 3B regressions passed (`37 passed in 5.23s`, zero Phase 3B modifications). Cloud speech providers remain injected doubles pending separate Phase 3C.4B authorization.

---

## 1. Required Domain Verdicts (§12)

| Domain | Verdict | Evidence Summary |
| :--- | :--- | :--- |
| **Local SFU availability** | **`GO`** | Isolated `livekit-server v1.13.11` bound to `127.0.0.1`, ephemeral port & keys, `room.auto_create: false` verified (`404` on uncreated rooms). |
| **Real WebRTC inbound media** | **`GO`** | Real `rtc.AudioSource` -> SFU -> Worker `rtc.AudioStream` (`16 kHz`, `20 ms`, `640 B`, `in_n=37` deltas `p50=19.986 ms`, `p95=20.944 ms`, `in_frames=26` -> `dg_ws`). |
| **Real WebRTC outbound media** | **`GO`** | `CartesiaStreamingTTS` -> `MediaEgressGate` -> Worker `rtc.AudioSource` -> SFU -> Client `rtc.AudioStream` (`24 kHz`, `20 ms`, `960 B`, `p50=19.766 ms`, `p95=20.883 ms`, `turn_to_client_audio_ms=74.56 ms`). |
| **Audio integrity** | **`GO`** | Byte-aligned PCM16, `8k->16k` resampling, monotonic timestamps, duplicate sequence rejection, queue saturation backpressure, and `0` stale frames verified. |
| **Client-observed barge-in** | **`CONDITIONAL GO`** *(Verified over real SFU with mocked provider WS; real cloud/PSTN RTT unmeasured)* | Worker flush/cancel completed in `0.163 ms`, last old `440 Hz` client frame at `28.97 ms`, first new `1320 Hz` client frame at `48.16 ms`, `0` old frames afterward. |
| **Disconnect/reconnect** | **`GO`** | Clean client/worker disconnect (`cleanup_ms=7.64 ms`), room deletion teardown, worker restart (`restart_count=1`), generation-2 reconnect passing & generation-1 rejected. |
| **Two-session isolation** | **`GO`** | Concurrent `tenant-A` and `tenant-B` WebRTC rooms & sessions ran simultaneously with zero transcript/audio bleed; cross-tenant agent check failed closed. |
| **PostgreSQL fencing and consent** | **`GO`** | Real PostgreSQL `16.16` `telephony_stream_reservations` lease takeover blocked `worker-1` (`MediaEgressGate.is_open == False`); revoked consent in `voice_consent_records` raised `SpeechConsentError`. |
| **Fault recovery** | **`GO`** | Room deletion, queue saturation, delayed LLM wait cancel, disconnect mid-stream, stale generation, and duplicate sequence all handled fail-closed. |
| **Local performance** | **`GO`** *(Local SFU & worker overhead; NOT cloud provider latency)* | WebRTC connect `11.67–16.22 ms`, WebRTC cadence `~20 ms` (`p95 <= 20.94 ms`), RSS `284–291 MiB` (`+0.36 MiB` delta), `cleanup_ms=7.64 ms`. |
| **Real provider qualification** | **`NO-GO until separately authorized`** | `REAL_PROVIDER_BENCHMARKS_ENABLED` unset/`false`; zero paid API calls made. |
| **Commercial licensing** | **`NO-GO until legal clearance`** | Cloud vendor DPAs/ZDR policies open; VoiceStudio excluded/restricted. |
| **Staging** | **`NO-GO`** | Requires Phase 3C.4B real-provider qualification, CarrierMediaEdge E2E integration, and authorized worker entrypoint cutover. |
| **Production** | **`NO-GO`** | Commercial deployment and production telephony remain unauthorized. |

---

## 2. Recommended Next Step

Request separate explicit authorization for **Phase 3C.4B (Gated Sandbox Cloud Provider Qualification)** using budgeted sandbox API keys and `REAL_PROVIDER_BENCHMARKS_ENABLED=true` against the local SFU harness to measure real Deepgram, Cartesia, ElevenLabs, and OpenRouter latency, RTF, and WAN barge-in cancellation before any staging planning.

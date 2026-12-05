# Voice Agent Benchmark Plan: Reproducible Latency, Quality & Resource Test Suite

## 1. Executive Summary

This document establishes the **Empirical Benchmark Plan** for validating conversational AI voice agents on the **Nexus Agent Platform**.

To ensure scientific rigor and avoid speculative performance claims, this protocol defines:
1. A **calibrated audio test bank** with standardized telephone audio, dialects, and acoustic degradation.
2. A **deterministic test harness** measuring millisecond-level timestamps across the entire conversational roundtrip.
3. Explicit target criteria, marking all unmeasured performance numbers as **`[TARGET / UNTESTED]`**.

---

## 2. Benchmark Metrics & Target Specifications

```
+-------------------------------------------------------------------------------------------------------------------------+
|                                    NEXUS VOICE BENCHMARK METRIC TARGETS                                                 |
+---------------------------------+-------------------------+-----------------------+-------------------------------------+
| Benchmark Metric                | Target Performance      | Measurement Boundary  | Current Status                      |
+---------------------------------+-------------------------+-----------------------+-------------------------------------+
| End-of-Speech to First-Audio    | **< 750 ms**            | VAD End-of-Speech     | **[TARGET / UNTESTED]**             |
| (EOS to TTFA)                   |                         | to First Audio Packet |                                     |
+---------------------------------+-------------------------+-----------------------+-------------------------------------+
| End-to-End Response Latency     | **< 950 ms**            | Audio Ingest End      | **[TARGET / UNTESTED]**             |
|                                 |                         | to Full Cadence Audio |                                     |
+---------------------------------+-------------------------+-----------------------+-------------------------------------+
| STT Word Error Rate (WER)       | **< 8.5%** (Clean 8kHz) | Ground Truth vs.      | **[TARGET / UNTESTED]**             |
|                                 | **< 14.0%** (Noisy/Drop)| Transcribed String    |                                     |
+---------------------------------+-------------------------+-----------------------+-------------------------------------+
| TTS Time-to-First-Audio (TTFA)  | **< 150 ms** (Cloud)    | First Text Token to   | **[TARGET / UNTESTED]**             |
|                                 | **< 250 ms** (Local)    | First Audio Chunk     |                                     |
+---------------------------------+-------------------------+-----------------------+-------------------------------------+
| Barge-In Response Time          | **< 120 ms**            | User Speech Onset to  | **[TARGET / UNTESTED]**             |
|                                 |                         | Output Buffer Clear   |                                     |
+---------------------------------+-------------------------+-----------------------+-------------------------------------+
| Mid-Call Tool-Call Latency      | **< 400 ms** (Cached)   | LLM Emit Tool Call to | **[TARGET / UNTESTED]**             |
|                                 | **< 800 ms** (External) | MCP Payload Ingest    |                                     |
+---------------------------------+-------------------------+-----------------------+-------------------------------------+
| Carrier Failover Recovery Time  | **< 3,000 ms**          | Carrier 5xx / Timeout | **[TARGET / UNTESTED]**             |
|                                 |                         | to Fallback Ringing   |                                     |
+---------------------------------+-------------------------+-----------------------+-------------------------------------+
| Memory Footprint per Stream     | **< 70 MB** (Gateway)   | Resident Set Size     | **[TARGET / UNTESTED]**             |
+---------------------------------+-------------------------+-----------------------+-------------------------------------+
| CPU Consumption per Stream      | **< 0.04 OCPU**         | Linux cgroup quota    | **[TARGET / UNTESTED]**             |
+---------------------------------+-------------------------+-----------------------+-------------------------------------+
| Max Concurrency per Container   | **40 Active Calls**     | 0 Packet Drops,       | **[TARGET / UNTESTED]**             |
| (2 CPU / 2 GB RAM)              |                         | Latency < 800 ms      |                                     |
+---------------------------------+-------------------------+-----------------------+-------------------------------------+
```

---

## 3. Standardized Test Audio Bank & Degradation Profiles

To eliminate testing bias, all voice agents will be benchmarked using a fixed repository of **50 reference audio files** (duration: 3–12 seconds per utterance) representing real-world telephony diversity:

### 3.1 Accent & Dialect Profiles (10 audio samples each):
1. **US General English (Neutral):** Standard North American accents across male and female speakers.
2. **Indian English (Urban):** Standard conversational Indian English with regional phonetic markers.
3. **Hindi-English Code-Mixed (Hinglish):** Fluent conversational bilingual phrases commonly encountered in Indian customer care (e.g. *"Mera order cancel karke refund initiate kar dijiye"*).
4. **UK English (Received Pronunciation & Regional):** Standard British accents.
5. **Fast / Emotional Utterances:** High-speed speech ($> 200\text{ words/min}$), distressed callers, and mumbled alphanumeric strings (account numbers, postal codes).

### 3.2 Acoustic & Telephony Degradation Simulation:
Each reference sample is processed through a deterministic FFmpeg degradation pipeline:
- **Codec Conversion:** Downsampled to 8,000Hz 8-bit mono G.711 $\mu$-law (PCMU) and A-law (PCMA).
- **Background Noise Injection:**
  - *Clean:* Baseline studio signal ($> 35\text{ dB}$ SNR).
  - *Office Background:* Chatting, keyboard clicks ($20\text{ dB}$ SNR).
  - *In-Vehicle / Street:* Traffic rumble, wind noise ($10\text{ dB}$ SNR).
- **Network Packet Loss Simulation:**
  - $0\%$ packet loss (ideal connection).
  - $2\%$ random packet loss (standard cellular).
  - $5\%$ burst packet loss (degraded cellular handover).

---

## 4. Standardized Conversational Call Scenarios

The test harness evaluates five reproducible conversational scenarios:

```mermaid
flowchart TD
    Scenario1[Scenario 1: Single-Turn Factoid] --> S1_Check[Evaluate: EOS to TTFA Latency]
    Scenario2[Scenario 2: Mid-Call MCP Tool Call] --> S2_Check[Evaluate: Tool Execution + Acoustic Filler]
    Scenario3[Scenario 3: Rapid User Interruption] --> S3_Check[Evaluate: Barge-In Buffer Clear Latency]
    Scenario4[Scenario 4: Multi-Turn State Retention] --> S4_Check[Evaluate: Context Drift & EOT Accuracy]
    Scenario5[Scenario 5: High-Concurrency Stress Test] --> S5_Check[Evaluate: CPU/RAM & Max Concurrency]
```

### Scenario 1: Single-Turn Fast Factoid
- **User Prompt:** *"What are your store hours today?"*
- **Verification Target:** Validates baseline latency without tool calls. Checks if the agent responds with sub-750ms latency.

### Scenario 2: Synchronous MCP Tool Call
- **User Prompt:** *"Can you check the shipping status of order number 98421?"*
- **Verification Target:** Measures time from LLM tool decision to MCP tool response. Asserts that the voice agent triggers an acoustic filler (*"Let me pull that order up..."*) if tool execution takes $> 400\text{ ms}$.

### Scenario 3: Aggressive Barge-In / Interruption
- **Setup:** Agent begins reciting a 25-word paragraph. At $t = 1.8\text{ seconds}$ into agent speech, the test harness injects a loud interruption: *"Wait, cancel that!"*
- **Verification Target:** Verifies that agent speech playback cuts off within $120\text{ ms}$, the outgoing audio buffer is flushed, and the agent addresses the cancellation.

### Scenario 4: Alphanumeric & Code-Mixed Accuracy
- **User Prompt:** *"My email is karthik.nexus@gmail.com and my booking code is 4-B-9-Alpha."*
- **Verification Target:** Evaluates STT precision on complex alphanumeric strings, assessing character error rate (CER).

### Scenario 5: Concurrency & Stress Ramp
- **Setup:** Harness spins up virtual callers via simultaneous WebSockets/SIP channels, ramping from 5 to 50 concurrent calls over 5 minutes.
- **Verification Target:** Monitored via Linux cgroups and Prometheus. Identifies the exact concurrency threshold where roundtrip latency exceeds $800\text{ ms}$ or packet loss occurs.

---

## 5. Automated Benchmark Test Harness Architecture

```
+-----------------------------------------------------------------------------------+
|                        NEXUS VOICE BENCHMARK HARNESS                              |
|                          (Containerized Python Test Runner)                       |
+-----------------------------------------------------------------------------------+
                                         |
                                         | (Injects 8kHz PCMU Audio Frames over WSS/SIP)
                                         v
+-----------------------------------------------------------------------------------+
|                          NEXUS VOICE GATEWAY (TIER B)                             |
|                                                                                   |
|  [Ingest Audio] -> [Silero VAD] -> [Deepgram Nova-3] -> [LLM] -> [Cartesia TTS]  |
|         |                 |                |              |             |         |
|         v                 v                v              v             v         |
|    T0: Audio End     T1: VAD EOT      T2: STT Final   T3: First Tok  T4: First Pkt|
+-----------------------------------------------------------------------------------+
                                         |
                                         | (Captures Egress Audio Chunks & Latency Logs)
                                         v
+-----------------------------------------------------------------------------------+
|                        ANALYSIS & REPORT GENERATOR                                |
|  - Calculates exact: EOS_to_TTFA = T4 - T0                                       |
|  - Compares Transcripts against Ground Truth (Levenshtein Distance -> WER)       |
|  - Exports structured JSON: `benchmark_results_<timestamp>.json`                  |
+-----------------------------------------------------------------------------------+
```

### Timing Measurement Formula:
$$\text{Latency}_{\text{EOS-to-TTFA}} = T_{\text{FirstAudioChunk}} - T_{\text{UserSpeechStop}}$$
$$\text{Latency}_{\text{BargeIn}} = T_{\text{BufferCleared}} - T_{\text{InterruptionOnset}}$$
$$\text{Word Error Rate (WER)} = \frac{S + D + I}{N} \times 100\%$$
*(where $S$ = Substitutions, $D$ = Deletions, $I$ = Insertions, $N$ = Total words in reference).*

---

## 6. Execution Roadmap & Readiness

1. **Pre-Requisite:** The test harness relies on test audio replay over loopback network interfaces and does **not** initiate billable external phone calls or require live carrier numbers.
2. **Current Baseline:** All metrics in Section 2 are currently **`[TARGET / UNTESTED]`**.
3. **Execution Gate:** This benchmark plan will be executed in **Phase 2** immediately following the deployment of the isolated Tier B container test environment.

# Phase 3C.4B Step 1: Transport Attribution Report

**Date:** `2026-11-27`  
**Status:** Verified with zero live/paid API calls (`57/57` tests passing)

---

## 1. Purpose & Invariant

Phase 3C.4B requires unambiguous distinction between simulated, injected-transport, and real-network executions across every speech engine, LLM adapter, session runtime, benchmark harness, and telemetry collector.

- **`TransportMode.MOCK` (`"MOCK"`)**: Engine `capabilities().is_mock is True` or LLM provider/adapter resolves to `MockProviderAdapter` / `ProviderType.MOCK`.
- **`TransportMode.INJECTED` (`"INJECTED"`)**: Non-mock engine using an injected WebSocket connector (anything other than `default_websocket_connector` tagged with `_is_live_ws_connector=True`), or an LLM adapter using an injected `http_transport` / `_http_client` / `mock_network_transport` / non-canonical adapter class.
- **`TransportMode.LIVE` (`"LIVE"`)**: Real speech engine wired to `default_websocket_connector` (`_is_live_ws_connector=True`), or LLM routed through canonical `src.core.model_adapters.OpenRouterAdapter` with no injected HTTP transport/client override.

Conservative rollup (`aggregate_transport_mode`): `MOCK > INJECTED > LIVE`. A multi-component voice turn never elevates `MOCK` or `INJECTED` stages to `LIVE`.

---

## 2. Modified Modules & Attribution Enforcement

| Component | File Path | Attribution Behavior |
| :--- | :--- | :--- |
| Enum & contract validation | [contracts.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/contracts.py) | Defines `TransportMode` (`MOCK`, `INJECTED`, `LIVE`), adds `transport_mode` to `SpeechUsageMetrics`, rejects `is_mock=True` with non-`MOCK` `transport_mode`. |
| Transport resolvers | [provider_adapters.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/provider_adapters.py) | Tags `default_websocket_connector._is_live_ws_connector = True`; implements `resolve_engine_transport_mode`, `resolve_llm_transport_mode`, and `aggregate_transport_mode`. |
| STT / TTS adapters | [deepgram_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/deepgram_adapter.py), [cartesia_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/cartesia_adapter.py), [elevenlabs_adapter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/elevenlabs_adapter.py) | Expose `@property def transport_mode(self) -> TransportMode` delegating to `resolve_engine_transport_mode(self)`. |
| Session & worker runtimes | [session_manager.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/session_manager.py), [livekit_worker_integration.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/livekit_worker_integration.py) | Compute `stt_transport_mode`, `tts_transport_mode`, `llm_transport_mode`, and aggregate `transport_mode`; record on `StageTimingBreakdown` and `SpeechUsageMetrics`. |
| Telemetry collectors | [observability.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/observability.py), [metrics_exporter.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/metrics_exporter.py) | Emits bounded `transport_mode` (`mock`/`injected`/`live`) Prometheus label and non-mixing `by_transport_mode` summaries in `VoiceObservabilityCollector.summary()`. |
| Benchmark runner | [benchmark_runner.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/benchmark_runner.py) | Reports `transport_mode`, `by_transport_mode`, and separates `simulated_estimated_spend_usd` from `confirmed_provider_spend_usd`. |

---

## 3. Spoofing & False-LIVE Protections

1. Injecting any custom WebSocket connector function (even named similarly or with `is_mock=False`) resolves strictly to `TransportMode.INJECTED` (`test_04_no_false_live_attribution_for_injected_or_spoofed_connectors`).
2. Constructing a class named `OpenRouterAdapter` outside `src.core.model_adapters`, or passing `http_transport`, `http_client`, or `mock_network_transport` into canonical `OpenRouterAdapter`, resolves strictly to `TransportMode.INJECTED`.
3. Passing `is_mock=True` alongside `transport_mode=TransportMode.INJECTED` or `LIVE` raises a Pydantic `ValidationError` in `SpeechUsageMetrics`.

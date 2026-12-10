"""
Nexus Real-Time Voice Engine Foundation & Phase 3C.2 Adapters.

Provides lazy PEP 562 compatibility exports. Relocated core modules
(`src.core.transport`, `src.core.openrouter_accounting`,
`src.core.qualification_guardrails`) resolve without loading legacy adapters;
legacy `src.voice_engine` exports emit `DeprecationWarning` only when accessed.
"""

from __future__ import annotations

import importlib
import warnings
from typing import Dict, Tuple

_CORE_EXPORTS: Dict[str, Tuple[str, str]] = {
    "TransportMode": ("src.core.transport", "TransportMode"),
    "GuardedChatResult": ("src.core.openrouter_accounting", "GuardedChatResult"),
    "GuardedOpenRouterAdapter": ("src.core.openrouter_accounting", "GuardedOpenRouterAdapter"),
    "GuardedOpenRouterRuntime": ("src.core.openrouter_accounting", "GuardedOpenRouterRuntime"),
    "OpenRouterBudgetPolicy": ("src.core.openrouter_accounting", "OpenRouterBudgetPolicy"),
    "OpenRouterPreDispatchEstimate": ("src.core.openrouter_accounting", "OpenRouterPreDispatchEstimate"),
    "OpenRouterRawUsage": ("src.core.openrouter_accounting", "OpenRouterRawUsage"),
    "OpenRouterSSEUsageAccumulator": ("src.core.openrouter_accounting", "OpenRouterSSEUsageAccumulator"),
    "OpenRouterSettlementLedger": ("src.core.openrouter_accounting", "OpenRouterSettlementLedger"),
    "OpenRouterSettlementRecord": ("src.core.openrouter_accounting", "OpenRouterSettlementRecord"),
    "SettlementStatus": ("src.core.openrouter_accounting", "SettlementStatus"),
    "estimate_prompt_tokens_conservative": ("src.core.openrouter_accounting", "estimate_prompt_tokens_conservative"),
    "extract_openrouter_raw_usage": ("src.core.openrouter_accounting", "extract_openrouter_raw_usage"),
    "reconcile_openrouter_cost": ("src.core.openrouter_accounting", "reconcile_openrouter_cost"),
    "validate_and_estimate_openrouter_request": ("src.core.openrouter_accounting", "validate_and_estimate_openrouter_request"),
    "DEFAULT_SANDBOX_MAX_SPEND_USD": ("src.core.qualification_guardrails", "DEFAULT_SANDBOX_MAX_SPEND_USD"),
    "GPT62_ASTRA_PRO_MODEL_ID": ("src.core.qualification_guardrails", "GPT62_ASTRA_PRO_MODEL_ID"),
    "BudgetReservation": ("src.core.qualification_guardrails", "BudgetReservation"),
    "CredentialPreflightResult": ("src.core.qualification_guardrails", "CredentialPreflightResult"),
    "GuardrailErrorCode": ("src.core.qualification_guardrails", "GuardrailErrorCode"),
    "OpenRouterModelConfigResult": ("src.core.qualification_guardrails", "OpenRouterModelConfigResult"),
    "QualificationGuardrailError": ("src.core.qualification_guardrails", "QualificationGuardrailError"),
    "ReservationOutcome": ("src.core.qualification_guardrails", "ReservationOutcome"),
    "SandboxGuardrailConfig": ("src.core.qualification_guardrails", "SandboxGuardrailConfig"),
    "SandboxGuardrailController": ("src.core.qualification_guardrails", "SandboxGuardrailController"),
    "SandboxReadinessReport": ("src.core.qualification_guardrails", "SandboxReadinessReport"),
    "VerifiedPricingBundle": ("src.core.qualification_guardrails", "VerifiedPricingBundle"),
    "assert_live_execution_authorized": ("src.core.qualification_guardrails", "assert_live_execution_authorized"),
    "audit_openrouter_contract_for_model": ("src.core.qualification_guardrails", "audit_openrouter_contract_for_model"),
    "build_verified_sandbox_pricing": ("src.core.qualification_guardrails", "build_verified_sandbox_pricing"),
    "compute_deepgram_max_request_cost_usd": ("src.core.qualification_guardrails", "compute_deepgram_max_request_cost_usd"),
    "compute_gpt62_astra_pro_bounded_ceiling_usd": ("src.core.qualification_guardrails", "compute_gpt62_astra_pro_bounded_ceiling_usd"),
    "compute_openrouter_actual_cost_with_reasoning": ("src.core.qualification_guardrails", "compute_openrouter_actual_cost_with_reasoning"),
    "compute_openrouter_max_request_cost_usd": ("src.core.qualification_guardrails", "compute_openrouter_max_request_cost_usd"),
    "evaluate_sandbox_readiness": ("src.core.qualification_guardrails", "evaluate_sandbox_readiness"),
    "register_gpt62_astra_pro_model": ("src.core.qualification_guardrails", "register_gpt62_astra_pro_model"),
    "validate_credential_mode_preflight": ("src.core.qualification_guardrails", "validate_credential_mode_preflight"),
    "validate_openrouter_model_config": ("src.core.qualification_guardrails", "validate_openrouter_model_config"),
}

_LEGACY_EXPORTS: Dict[str, Tuple[str, str]] = {
    "AudioStreamingPipeline": ("src.voice_engine.audio_streaming", "AudioStreamingPipeline"),
    "is_live_benchmark_suite_authorized": ("src.voice_engine.benchmark_runner", "is_live_benchmark_suite_authorized"),
    "is_real_provider_benchmark_enabled": ("src.voice_engine.benchmark_runner", "is_real_provider_benchmark_enabled"),
    "run_tts_qualification_benchmark": ("src.voice_engine.benchmark_runner", "run_tts_qualification_benchmark"),
    "CartesiaIncrementalTTSSession": ("src.voice_engine.cartesia_adapter", "CartesiaIncrementalTTSSession"),
    "CartesiaStreamingTTS": ("src.voice_engine.cartesia_adapter", "CartesiaStreamingTTS"),
    "ClauseChunk": ("src.voice_engine.clause_chunker", "ClauseChunk"),
    "ClauseChunkerConfig": ("src.voice_engine.clause_chunker", "ClauseChunkerConfig"),
    "ClauseChunkerStats": ("src.voice_engine.clause_chunker", "ClauseChunkerStats"),
    "ClauseSpeechChunker": ("src.voice_engine.clause_chunker", "ClauseSpeechChunker"),
    "ALLOWED_PCM_SAMPLE_RATES": ("src.voice_engine.contracts", "ALLOWED_PCM_SAMPLE_RATES"),
    "AudioEncoding": ("src.voice_engine.contracts", "AudioEncoding"),
    "AudioInputFrame": ("src.voice_engine.contracts", "AudioInputFrame"),
    "AudioOutputFrame": ("src.voice_engine.contracts", "AudioOutputFrame"),
    "CancellationContext": ("src.voice_engine.contracts", "CancellationContext"),
    "EngineOperation": ("src.voice_engine.contracts", "EngineOperation"),
    "LicenseStatus": ("src.voice_engine.contracts", "LicenseStatus"),
    "SessionLifecycleState": ("src.voice_engine.contracts", "SessionLifecycleState"),
    "SpeechEngineCapabilities": ("src.voice_engine.contracts", "SpeechEngineCapabilities"),
    "SpeechEngineHealth": ("src.voice_engine.contracts", "SpeechEngineHealth"),
    "SpeechGenerationChunk": ("src.voice_engine.contracts", "SpeechGenerationChunk"),
    "SpeechGenerationRequest": ("src.voice_engine.contracts", "SpeechGenerationRequest"),
    "SpeechRecognitionResult": ("src.voice_engine.contracts", "SpeechRecognitionResult"),
    "SpeechUsageMetrics": ("src.voice_engine.contracts", "SpeechUsageMetrics"),
    "VoiceConsentRecord": ("src.voice_engine.contracts", "VoiceConsentRecord"),
    "VoiceEngineConfig": ("src.voice_engine.contracts", "VoiceEngineConfig"),
    "VoiceSessionContext": ("src.voice_engine.contracts", "VoiceSessionContext"),
    "DeepgramStreamingSTT": ("src.voice_engine.deepgram_adapter", "DeepgramStreamingSTT"),
    "ElevenLabsIncrementalTTSSession": ("src.voice_engine.elevenlabs_adapter", "ElevenLabsIncrementalTTSSession"),
    "ElevenLabsStreamingTTS": ("src.voice_engine.elevenlabs_adapter", "ElevenLabsStreamingTTS"),
    "IncrementalTTSSession": ("src.voice_engine.interfaces", "IncrementalTTSSession"),
    "SpeechBackpressureError": ("src.voice_engine.interfaces", "SpeechBackpressureError"),
    "SpeechConsentError": ("src.voice_engine.interfaces", "SpeechConsentError"),
    "SpeechEngineError": ("src.voice_engine.interfaces", "SpeechEngineError"),
    "SpeechEngineRegistry": ("src.voice_engine.interfaces", "SpeechEngineRegistry"),
    "SpeechLicenseBlockedError": ("src.voice_engine.interfaces", "SpeechLicenseBlockedError"),
    "SpeechMockProhibitedError": ("src.voice_engine.interfaces", "SpeechMockProhibitedError"),
    "SpeechProviderFailureError": ("src.voice_engine.interfaces", "SpeechProviderFailureError"),
    "SpeechSessionOwnershipError": ("src.voice_engine.interfaces", "SpeechSessionOwnershipError"),
    "SpeechTimeoutError": ("src.voice_engine.interfaces", "SpeechTimeoutError"),
    "SpeechUnauthorizedError": ("src.voice_engine.interfaces", "SpeechUnauthorizedError"),
    "SpeechValidationError": ("src.voice_engine.interfaces", "SpeechValidationError"),
    "StreamingSTTEngine": ("src.voice_engine.interfaces", "StreamingSTTEngine"),
    "StreamingTTSEngine": ("src.voice_engine.interfaces", "StreamingTTSEngine"),
    "LiveKitVoiceEngineBridge": ("src.voice_engine.livekit_bridge", "LiveKitVoiceEngineBridge"),
    "BargeInLatencyBreakdown": ("src.voice_engine.livekit_worker_integration", "BargeInLatencyBreakdown"),
    "LiveKitVoiceEngineWorkerHost": ("src.voice_engine.livekit_worker_integration", "LiveKitVoiceEngineWorkerHost"),
    "LiveKitVoiceEngineWorkerSession": ("src.voice_engine.livekit_worker_integration", "LiveKitVoiceEngineWorkerSession"),
    "StageTimingBreakdown": ("src.voice_engine.livekit_worker_integration", "StageTimingBreakdown"),
    "WorkerSessionSpec": ("src.voice_engine.livekit_worker_integration", "WorkerSessionSpec"),
    "VoiceEngineMetricsExporter": ("src.voice_engine.metrics_exporter", "VoiceEngineMetricsExporter"),
    "get_voice_engine_metrics_exporter": ("src.voice_engine.metrics_exporter", "get_voice_engine_metrics_exporter"),
    "PercentileSummary": ("src.voice_engine.observability", "PercentileSummary"),
    "VoiceObservabilityCollector": ("src.voice_engine.observability", "VoiceObservabilityCollector"),
    "redact_transcript_for_telemetry": ("src.voice_engine.observability", "redact_transcript_for_telemetry"),
    "safe_voice_log_payload": ("src.voice_engine.observability", "safe_voice_log_payload"),
    "PCM16FrameAccumulator": ("src.voice_engine.pcm_framing", "PCM16FrameAccumulator"),
    "PostgresSessionOwnershipValidator": ("src.voice_engine.postgres_persistence", "PostgresSessionOwnershipValidator"),
    "PostgresVoiceConsentRepository": ("src.voice_engine.postgres_persistence", "PostgresVoiceConsentRepository"),
    "apply_voice_engine_migrations": ("src.voice_engine.postgres_persistence", "apply_voice_engine_migrations"),
    "ProviderWebSocketConnection": ("src.voice_engine.provider_adapters", "ProviderWebSocketConnection"),
    "aggregate_transport_mode": ("src.voice_engine.provider_adapters", "aggregate_transport_mode"),
    "register_configured_speech_engines": ("src.voice_engine.provider_adapters", "register_configured_speech_engines"),
    "resolve_engine_transport_mode": ("src.voice_engine.provider_adapters", "resolve_engine_transport_mode"),
    "resolve_llm_transport_mode": ("src.voice_engine.provider_adapters", "resolve_llm_transport_mode"),
    "NexusVoiceRuntime": ("src.voice_engine.session_manager", "NexusVoiceRuntime"),
    "VoiceConsentRegistry": ("src.voice_engine.session_manager", "VoiceConsentRegistry"),
    "VoiceSessionManager": ("src.voice_engine.session_manager", "VoiceSessionManager"),
    "DEFAULT_VOICE_QUALIFICATION_GATES": ("src.voice_engine.voice_model_qualification", "DEFAULT_VOICE_QUALIFICATION_GATES"),
    "OfflineVoiceBenchmarkHarness": ("src.voice_engine.voice_model_qualification", "OfflineVoiceBenchmarkHarness"),
    "StageLatencyFixture": ("src.voice_engine.voice_model_qualification", "StageLatencyFixture"),
    "SyntheticStreamTurnSpec": ("src.voice_engine.voice_model_qualification", "SyntheticStreamTurnSpec"),
    "VoiceCandidateAssessment": ("src.voice_engine.voice_model_qualification", "VoiceCandidateAssessment"),
    "VoiceGateEvaluationResult": ("src.voice_engine.voice_model_qualification", "VoiceGateEvaluationResult"),
    "VoiceLLMBenchmarkReport": ("src.voice_engine.voice_model_qualification", "VoiceLLMBenchmarkReport"),
    "VoiceQualificationGates": ("src.voice_engine.voice_model_qualification", "VoiceQualificationGates"),
    "VoiceSpokenDelta": ("src.voice_engine.voice_model_qualification", "VoiceSpokenDelta"),
    "VoiceStreamingTurnAdapter": ("src.voice_engine.voice_model_qualification", "VoiceStreamingTurnAdapter"),
    "VoiceStreamingTurnMetrics": ("src.voice_engine.voice_model_qualification", "VoiceStreamingTurnMetrics"),
    "assess_repository_voice_candidates": ("src.voice_engine.voice_model_qualification", "assess_repository_voice_candidates"),
    "evaluate_voice_qualification_gates": ("src.voice_engine.voice_model_qualification", "evaluate_voice_qualification_gates"),
    "VoiceStudioAdapterConfig": ("src.voice_engine.voicestudio_adapter", "VoiceStudioAdapterConfig"),
    "VoiceStudioCompatibilityAdapter": ("src.voice_engine.voicestudio_adapter", "VoiceStudioCompatibilityAdapter"),
    "VoiceStudioOperation": ("src.voice_engine.voicestudio_adapter", "VoiceStudioOperation"),
}

_LEGACY_SUBMODULES = frozenset(
    {
        "audio_streaming",
        "benchmark_runner",
        "cartesia_adapter",
        "clause_chunker",
        "contracts",
        "deepgram_adapter",
        "elevenlabs_adapter",
        "interfaces",
        "livekit_bridge",
        "livekit_worker_integration",
        "metrics_exporter",
        "observability",
        "pcm_framing",
        "postgres_persistence",
        "provider_adapters",
        "session_manager",
        "voice_model_qualification",
        "voicestudio_adapter",
    }
)

__all__ = sorted(list(_CORE_EXPORTS.keys()) + list(_LEGACY_EXPORTS.keys()))


def __getattr__(name: str):
    if name in _CORE_EXPORTS:
        module_name, attr_name = _CORE_EXPORTS[name]
        module = importlib.import_module(module_name)
        value = getattr(module, attr_name)
        globals()[name] = value
        return value

    if name in _LEGACY_EXPORTS:
        module_name, attr_name = _LEGACY_EXPORTS[name]
        warnings.warn(
            f"`src.voice_engine.{name}` is a legacy voice_engine export and is deprecated; "
            "use canonical `src.core` / `src.speech` modules instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        module = importlib.import_module(module_name)
        value = getattr(module, attr_name)
        globals()[name] = value
        return value

    if name in _LEGACY_SUBMODULES:
        warnings.warn(
            f"`src.voice_engine.{name}` is a legacy voice_engine submodule and is deprecated.",
            DeprecationWarning,
            stacklevel=2,
        )
        module = importlib.import_module(f"src.voice_engine.{name}")
        globals()[name] = module
        return module

    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    return sorted(set(globals().keys()) | set(__all__))

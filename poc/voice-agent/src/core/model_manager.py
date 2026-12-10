"""
Nexus Model Manager: Core Provider-Independent Abstraction and Routing Engine
Phase 3A.2.2 Implementation

Provides normalized provider interfaces, dynamic capability routing, safe fallback cascades,
duplicate tool execution prevention, tenant policy enforcement, and token cost accounting.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import random
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional, Set, Type
from pydantic import BaseModel, Field, ValidationError

try:
    from src.core.model_persistence import (
        AmbiguousToolExecutionError as PersistenceAmbiguousToolExecutionError,
        InvalidStateTransitionError as PersistenceInvalidStateTransitionError,
    )
except ImportError:
    PersistenceAmbiguousToolExecutionError = Exception
    PersistenceInvalidStateTransitionError = Exception

logger = logging.getLogger("nexus.model_manager")


# ---------------------------------------------------------------------------
# Enums and Value Objects
# ---------------------------------------------------------------------------

class ModelLifecycle(str, Enum):
    ACTIVE = "active"
    PREVIEW = "preview"
    DEPRECATED = "deprecated"
    RETIRED = "retired"


class ModelTier(str, Enum):
    MAIN_AGENT = "tier_main_agent"
    ADVANCED_REASONING = "tier_reasoning"
    ESCALATION = "tier_escalation"
    FAST_ECONOMICAL = "tier_fast_economical"
    ALT_REASONING = "tier_alt_reasoning"
    ALT_ECONOMICAL = "tier_alt_economical"
    EMBEDDING = "tier_embedding"


class ProviderType(str, Enum):
    OPENROUTER = "openrouter"
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    MOONSHOT = "moonshot"
    ALIBABA = "alibaba"
    MOCK = "mock"


class ExecutionMode(str, Enum):
    LIVE_ONLY = "LIVE_ONLY"
    MOCK_ALLOWED = "MOCK_ALLOWED"


class CredentialMode(str, Enum):
    CENTRAL = "CENTRAL"
    TENANT = "TENANT"


# ---------------------------------------------------------------------------
# Unified Domain Models
# ---------------------------------------------------------------------------

@dataclass
class ToolCall:
    id: str
    name: str
    arguments: Dict[str, Any]


@dataclass
class ToolDefinition:
    name: str
    description: str
    parameters: Dict[str, Any]
    is_side_effecting: bool = False  # If True, must never be duplicated on retry/fallback


@dataclass
class TokenUsage:
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    usage_present: bool = True
    usage_malformed: bool = False
    raw_usage: Optional[Dict[str, Any]] = None


@dataclass
class UsageRecord:
    tenant_id: str
    model_id: str
    provider: str
    prompt_tokens: int
    cached_tokens: int
    completion_tokens: int
    total_tokens: int
    total_cost_usd: float
    agent_id: Optional[str] = None
    credential_mode: Optional[str] = None
    request_id: Optional[str] = None
    timestamp: float = field(default_factory=time.time)


@dataclass
class StreamChunk:
    delta_text: str = ""
    tool_calls: List[ToolCall] = field(default_factory=list)
    finish_reason: Optional[str] = None
    usage: Optional[TokenUsage] = None
    reasoning_details: Optional[Any] = None
    request_id: Optional[str] = None


@dataclass
class ChatRequest:
    messages: List[Dict[str, Any]]
    model_id: Optional[str] = None
    tier: Optional[ModelTier] = None
    tenant_id: str = "default_tenant"
    agent_id: Optional[str] = None
    credential_mode: Optional[str] = None  # Explicit "CENTRAL" or "TENANT"
    request_id: Optional[str] = None
    temperature: float = 0.7
    max_tokens: int = 1024
    tools: List[ToolDefinition] = field(default_factory=list)
    response_schema: Optional[Type[BaseModel]] = None
    reasoning_effort: Optional[str] = None  # "low", "medium", "high"
    is_voice: bool = False  # Flags voice conversational turn
    is_batch: bool = False
    is_us_region: bool = False
    executed_tool_call_ids: Set[str] = field(default_factory=set)  # Idempotency tracking
    session_id: Optional[str] = None
    budget_policy: Optional[Any] = None


@dataclass
class ChatResponse:
    content: str
    model_id: str
    provider: str
    tool_calls: List[ToolCall] = field(default_factory=list)
    structured_data: Optional[BaseModel] = None
    usage: TokenUsage = field(default_factory=TokenUsage)
    cost_usd: float = 0.0
    latency_ms: float = 0.0
    reasoning_details: Optional[Any] = None
    response_id: Optional[str] = None
    request_id: Optional[str] = None
    credential_mode: Optional[str] = None


# ---------------------------------------------------------------------------
# Model Metadata & Pricing Spec
# ---------------------------------------------------------------------------

@dataclass
class ModelPricing:
    input_usd_per_m: float
    cached_input_usd_per_m: float
    output_usd_per_m: float
    batch_discount: float = 0.50
    us_region_multiplier: float = 1.0
    official_pricing_url: str = ""
    verification_date: str = "2026-11-22"


@dataclass
class ModelMetadata:
    model_id: str
    provider: ProviderType
    display_name: str
    lifecycle: ModelLifecycle
    context_window: int
    max_output_tokens: int
    pricing: ModelPricing
    supports_streaming: bool = True
    supports_tools: bool = True
    supports_structured_output: bool = True
    supports_multimodal: bool = False
    supports_reasoning_effort: bool = False
    is_voice_certified: bool = False  # Requires empirical voice testing
    region_restrictions: List[str] = field(default_factory=list)
    input_modalities: List[str] = field(default_factory=lambda: ["text"])
    output_modalities: List[str] = field(default_factory=lambda: ["text"])
    is_available: bool = True


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class ModelManagerError(Exception):
    """Base exception for Model Manager operations."""
    pass


class ModelNotFoundError(ModelManagerError):
    pass


class CapabilityNotSupportedError(ModelManagerError):
    pass


class StructuredOutputValidationError(ModelManagerError):
    pass


class VoiceTierPolicyViolationError(ModelManagerError):
    pass


class TenantProviderPolicyViolationError(ModelManagerError):
    pass


class TenantCredentialIsolationError(ModelManagerError):
    pass


class CredentialModeError(TenantCredentialIsolationError):
    """Raised when CENTRAL/TENANT credential mode selection or quota/key resolution fails."""
    pass


class ProviderNotConfiguredError(ModelManagerError):
    """Raised when no adapter is registered for a provider or mock is forbidden in LIVE_ONLY."""
    pass


class GatewayFallbackPolicyError(ModelManagerError):
    """Raised when a fallback candidate violates OpenRouter gateway routing policy (DEC-008)."""
    pass


class DuplicateToolExecutionError(ModelManagerError):
    pass


class ConflictingToolExecutionError(DuplicateToolExecutionError):
    """Raised when execution ID matches an existing record but arguments or tool name conflict."""
    pass


class ConcurrentToolExecutionError(DuplicateToolExecutionError):
    """Raised when another worker is currently executing the same tool execution ID."""
    pass


class AmbiguousToolExecutionError(DuplicateToolExecutionError, PersistenceAmbiguousToolExecutionError):
    """Raised when an execution is in UNKNOWN state and requires reconciliation before retry."""
    pass


class InvalidStateTransitionError(ModelManagerError, PersistenceInvalidStateTransitionError):
    """Raised when an invalid state transition is attempted on a tool execution."""
    pass


class ProviderTimeoutError(ModelManagerError):
    pass


class ProviderRateLimitError(ModelManagerError):
    pass


class ProviderResponseError(ModelManagerError):
    pass


class AllProvidersUnavailableError(ModelManagerError):
    pass


# ---------------------------------------------------------------------------
# Provider Adapters
# ---------------------------------------------------------------------------

class BaseProviderAdapter:
    def __init__(self, provider_type: ProviderType):
        self.provider_type = provider_type

    def normalize_request(self, request: ChatRequest, model_meta: ModelMetadata) -> Dict[str, Any]:
        raise NotImplementedError

    def normalize_response(self, raw_response: Dict[str, Any], model_meta: ModelMetadata) -> ChatResponse:
        raise NotImplementedError

    async def execute_chat(self, request: ChatRequest, model_meta: ModelMetadata, credential: str) -> ChatResponse:
        raise NotImplementedError

    async def execute_stream(
        self, request: ChatRequest, model_meta: ModelMetadata, credential: str
    ) -> AsyncGenerator[StreamChunk, None]:
        raise NotImplementedError


class MockProviderAdapter(BaseProviderAdapter):
    """Mock adapter for reproducible local unit and integration testing."""

    def __init__(self):
        super().__init__(ProviderType.MOCK)
        self.fail_with_timeout = False
        self.fail_with_rate_limit = False
        self.fail_with_invalid_json = False
        self.fail_with_500 = False
        self.simulated_latency_sec = 0.0
        self.custom_reply_text = "Mock response content"
        self.custom_tool_calls: List[ToolCall] = []

    def normalize_request(self, request: ChatRequest, model_meta: ModelMetadata) -> Dict[str, Any]:
        return {
            "model": model_meta.model_id,
            "messages": request.messages,
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
            "tools": [{"name": t.name, "description": t.description} for t in request.tools],
        }

    def normalize_response(self, raw_response: Dict[str, Any], model_meta: ModelMetadata) -> ChatResponse:
        return ChatResponse(
            content=raw_response.get("content", ""),
            model_id=model_meta.model_id,
            provider=model_meta.provider.value,
            tool_calls=raw_response.get("tool_calls", []),
            usage=TokenUsage(
                prompt_tokens=raw_response.get("prompt_tokens", 100),
                cached_tokens=raw_response.get("cached_tokens", 20),
                completion_tokens=raw_response.get("completion_tokens", 50),
                total_tokens=raw_response.get("total_tokens", 150),
            ),
        )

    async def execute_chat(self, request: ChatRequest, model_meta: ModelMetadata, credential: str) -> ChatResponse:
        if self.fail_with_timeout:
            await asyncio.sleep(0.05)
            raise ProviderTimeoutError(f"Simulated timeout connecting to {model_meta.model_id}")
        if self.fail_with_rate_limit:
            raise ProviderRateLimitError(f"Simulated HTTP 429 Rate Limit for {model_meta.model_id}")
        if self.fail_with_500:
            raise ProviderResponseError(f"Simulated HTTP 500 Internal Server Error from {model_meta.model_id}")
        if self.fail_with_invalid_json:
            raise ProviderResponseError("Malformed JSON response from mock provider")

        if self.simulated_latency_sec > 0:
            await asyncio.sleep(self.simulated_latency_sec)

        return ChatResponse(
            content=self.custom_reply_text,
            model_id=model_meta.model_id,
            provider=model_meta.provider.value,
            tool_calls=list(self.custom_tool_calls),
            usage=TokenUsage(prompt_tokens=120, cached_tokens=40, completion_tokens=30, total_tokens=150),
        )

    async def execute_stream(
        self, request: ChatRequest, model_meta: ModelMetadata, credential: str
    ) -> AsyncGenerator[StreamChunk, None]:
        if self.fail_with_timeout:
            raise ProviderTimeoutError(f"Simulated stream timeout on {model_meta.model_id}")
        if self.fail_with_rate_limit:
            raise ProviderRateLimitError(f"Simulated stream 429 on {model_meta.model_id}")

        words = self.custom_reply_text.split(" ")
        for i, word in enumerate(words):
            chunk_text = word if i == 0 else " " + word
            yield StreamChunk(delta_text=chunk_text)
            await asyncio.sleep(0.001)

        if self.custom_tool_calls:
            yield StreamChunk(delta_text="", tool_calls=self.custom_tool_calls)

        yield StreamChunk(
            delta_text="",
            finish_reason="stop",
            usage=TokenUsage(prompt_tokens=120, cached_tokens=40, completion_tokens=len(words), total_tokens=120 + len(words)),
        )


# ---------------------------------------------------------------------------
# Model Manager Core
# ---------------------------------------------------------------------------

class ModelManager:
    """Central provider-neutral Model Manager managing OpenRouter routing, credential modes, fallbacks, and governance."""

    def __init__(
        self,
        persistence: Optional[Any] = None,
        pricing_catalogue: Optional[Any] = None,
        execution_mode: Optional[ExecutionMode] = None,
        central_openrouter_key_resolver: Optional[Callable[[], str]] = None,
        require_persistence: bool = False,
        allow_direct_provider_fallback: bool = False,
        register_default_openrouter: bool = True,
        openrouter_base_url: Optional[str] = None,
        openrouter_http_transport: Optional[Any] = None,
        budget_policy: Optional[Any] = None,
        guardrail_controller: Optional[Any] = None,
        settlement_ledger: Optional[Any] = None,
        require_budget_enforcement: bool = False,
    ):
        import os

        self.catalog: Dict[str, ModelMetadata] = {}
        self.tier_mappings: Dict[ModelTier, str] = {}
        env = os.environ.get("ENVIRONMENT", "").strip().lower()
        nexus_env = os.environ.get("NEXUS_ENV", "").strip().lower()
        is_strict = env in ("production", "prod", "staging") or nexus_env in ("production", "prod", "staging")
        if is_strict and execution_mode == ExecutionMode.MOCK_ALLOWED:
            raise ModelManagerError("MOCK_ALLOWED execution mode is prohibited in staging/production.")
        if execution_mode is not None:
            self.execution_mode = execution_mode
        elif is_strict:
            self.execution_mode = ExecutionMode.LIVE_ONLY
        else:
            raw_mode = os.environ.get("NEXUS_MODEL_EXECUTION_MODE", "MOCK_ALLOWED").strip().upper()
            self.execution_mode = ExecutionMode(raw_mode) if raw_mode in ("LIVE_ONLY", "MOCK_ALLOWED") else ExecutionMode.LIVE_ONLY

        self.adapters: Dict[ProviderType, BaseProviderAdapter] = {}
        if self.execution_mode == ExecutionMode.MOCK_ALLOWED:
            self.adapters[ProviderType.MOCK] = MockProviderAdapter()

        if register_default_openrouter:
            from src.core.model_adapters import OpenRouterAdapter
            self.adapters[ProviderType.OPENROUTER] = OpenRouterAdapter(
                base_url=openrouter_base_url or os.environ.get("OPENROUTER_BASE_URL", OpenRouterAdapter.DEFAULT_BASE_URL),
                http_transport=openrouter_http_transport,
                app_referer=os.environ.get("OPENROUTER_SITE_URL", "https://nexusagent.io"),
                app_title=os.environ.get("OPENROUTER_APP_NAME", "Nexus Agent Platform"),
            )

        self.tenant_allowlists: Dict[str, Set[str]] = {}  # tenant_id -> set of allowed model_ids
        self.tenant_credentials: Dict[str, Dict[str, str]] = {}  # tenant_id -> {provider: api_key}
        self.tenant_credential_modes: Dict[str, str] = {}  # tenant_id -> "CENTRAL" | "TENANT"
        self.tenant_allowed_credential_modes: Dict[str, Set[str]] = {}  # optional tenant permitted modes
        self.tenant_quotas_usd: Dict[str, float] = {}  # tenant_id -> max USD spend under CENTRAL mode
        self.usage_records: List[UsageRecord] = []
        self._recorded_request_ids: Set[Tuple[str, str]] = set()
        self._in_memory_executed_tools: Set[str] = set()
        self.tool_audit_log: List[Dict[str, Any]] = []
        self.persistence = persistence
        self.pricing_catalogue = pricing_catalogue
        self._central_openrouter_key_resolver = central_openrouter_key_resolver
        self.allow_direct_provider_fallback = allow_direct_provider_fallback
        self.budget_policy = budget_policy
        self.guardrail_controller = guardrail_controller
        self.settlement_ledger = settlement_ledger
        self.require_budget_enforcement = True if is_strict else bool(require_budget_enforcement)

        if is_strict or require_persistence:
            if self.persistence is None:
                raise ModelManagerError("Persistent PostgresModelRepository is required in staging/production mode.")
            required_durable_methods = (
                "create_openrouter_budget_reservation",
                "settle_openrouter_budget_reservation",
                "get_openrouter_held_spend_usd",
            )
            if not all(hasattr(self.persistence, m) for m in required_durable_methods):
                raise ModelManagerError(
                    "Durable OpenRouter budget persistence is required in staging/production mode "
                    "(in-memory-only accounting is prohibited)."
                )

        self._load_default_catalog()

    def _load_default_catalog(self):
        """Initializes catalog with verified model identifiers from Phase 3A.2.2."""
        # 1. OpenAI Candidates
        self.register_model(ModelMetadata(
            model_id="gpt-6.1-sol",
            provider=ProviderType.OPENAI,
            display_name="GPT-6.1 Sol",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=128000,
            max_output_tokens=16384,
            pricing=ModelPricing(
                input_usd_per_m=2.00,
                cached_input_usd_per_m=0.10,
                output_usd_per_m=10.00,
                official_pricing_url="https://openai.com/api/pricing/",
            ),
            supports_reasoning_effort=True,
            is_voice_certified=False,
        ))

        self.register_model(ModelMetadata(
            model_id="gpt-6-astra",
            provider=ProviderType.OPENAI,
            display_name="GPT-6 Astra",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=128000,
            max_output_tokens=32768,
            pricing=ModelPricing(
                input_usd_per_m=10.00,
                cached_input_usd_per_m=1.00,
                output_usd_per_m=50.00,
                official_pricing_url="https://openai.com/api/pricing/",
            ),
            supports_reasoning_effort=True,
            is_voice_certified=False,
        ))

        self.register_model(ModelMetadata(
            model_id="gpt-6-luna",
            provider=ProviderType.OPENAI,
            display_name="GPT-6 Luna",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=128000,
            max_output_tokens=8192,
            pricing=ModelPricing(
                input_usd_per_m=0.10,
                cached_input_usd_per_m=0.01,
                output_usd_per_m=0.50,
                official_pricing_url="https://openai.com/api/pricing/",
            ),
            supports_reasoning_effort=False,
            is_voice_certified=True,  # Low latency tier
        ))

        # 2. Anthropic Candidates
        self.register_model(ModelMetadata(
            model_id="claude-opus-5",
            provider=ProviderType.ANTHROPIC,
            display_name="Claude Opus 5",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=1000000,
            max_output_tokens=128000,
            pricing=ModelPricing(
                input_usd_per_m=5.00,
                cached_input_usd_per_m=0.50,
                output_usd_per_m=25.00,
                us_region_multiplier=1.1,
                official_pricing_url="https://www.anthropic.com/pricing",
            ),
            supports_reasoning_effort=True,
            is_voice_certified=False,
        ))

        self.register_model(ModelMetadata(
            model_id="claude-sonnet-5",
            provider=ProviderType.ANTHROPIC,
            display_name="Claude Sonnet 5",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=1000000,
            max_output_tokens=64000,
            pricing=ModelPricing(
                input_usd_per_m=2.00,
                cached_input_usd_per_m=0.20,
                output_usd_per_m=10.00,
                us_region_multiplier=1.1,
                official_pricing_url="https://www.anthropic.com/pricing",
            ),
            supports_reasoning_effort=True,
            is_voice_certified=False,
        ))

        self.register_model(ModelMetadata(
            model_id="claude-haiku-4-5-20251001",
            provider=ProviderType.ANTHROPIC,
            display_name="Claude Haiku 4.5",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=200000,
            max_output_tokens=64000,
            pricing=ModelPricing(
                input_usd_per_m=1.00,
                cached_input_usd_per_m=0.10,
                output_usd_per_m=5.00,
                us_region_multiplier=1.1,
                official_pricing_url="https://www.anthropic.com/pricing",
            ),
            supports_reasoning_effort=False,
            is_voice_certified=True,  # Fast low latency tier
        ))

        # 3. Moonshot Candidate
        self.register_model(ModelMetadata(
            model_id="kimi-k3",
            provider=ProviderType.MOONSHOT,
            display_name="Kimi K3",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=1048576,
            max_output_tokens=65536,
            pricing=ModelPricing(
                input_usd_per_m=3.00,
                cached_input_usd_per_m=0.30,
                output_usd_per_m=15.00,
                official_pricing_url="https://platform.moonshot.cn/pricing",
            ),
            supports_reasoning_effort=True,
            is_voice_certified=False,
        ))

        # 4. Alibaba Candidates
        self.register_model(ModelMetadata(
            model_id="qwen3.8-max",
            provider=ProviderType.ALIBABA,
            display_name="Qwen 3.8 Max",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=1000000,
            max_output_tokens=16384,
            pricing=ModelPricing(
                input_usd_per_m=1.65,
                cached_input_usd_per_m=0.165,
                output_usd_per_m=4.95,
                official_pricing_url="https://www.alibabacloud.com/help/en/model-studio/developer-reference/what-is-qwen-llm",
            ),
            supports_reasoning_effort=True,
            is_voice_certified=False,
        ))

        self.register_model(ModelMetadata(
            model_id="qwen3.8-flash",
            provider=ProviderType.ALIBABA,
            display_name="Qwen 3.8 Flash",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=1000000,
            max_output_tokens=16384,
            pricing=ModelPricing(
                input_usd_per_m=0.15,
                cached_input_usd_per_m=0.015,
                output_usd_per_m=0.47,
                official_pricing_url="https://www.alibabacloud.com/help/en/model-studio/developer-reference/what-is-qwen-llm",
            ),
            supports_reasoning_effort=False,
            is_voice_certified=True,
        ))

        self.register_model(ModelMetadata(
            model_id="qwen3.8-27b",
            provider=ProviderType.ALIBABA,
            display_name="Qwen 3.8 27B (Open Weights)",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=1000000,
            max_output_tokens=16384,
            pricing=ModelPricing(
                input_usd_per_m=0.25,
                cached_input_usd_per_m=0.05,
                output_usd_per_m=0.50,
                official_pricing_url="https://huggingface.co/Qwen/Qwen3.8-27B",
            ),
            supports_reasoning_effort=True,
            is_voice_certified=False,  # Explicitly NOT voice-ready without empirical testing
        ))

        # 0. OpenRouter Primary Gateway Models (Default Routing per DEC-008)
        self.register_model(ModelMetadata(
            model_id="openai/gpt-4o",
            provider=ProviderType.OPENROUTER,
            display_name="GPT-4o (OpenRouter)",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=128000,
            max_output_tokens=16384,
            pricing=ModelPricing(
                input_usd_per_m=2.50,
                cached_input_usd_per_m=1.25,
                output_usd_per_m=10.00,
                official_pricing_url="https://openrouter.ai/api/v1/models",
            ),
            supports_reasoning_effort=False,
            is_voice_certified=True,
        ))
        self.register_model(ModelMetadata(
            model_id="openai/gpt-4o-mini",
            provider=ProviderType.OPENROUTER,
            display_name="GPT-4o Mini (OpenRouter)",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=128000,
            max_output_tokens=16384,
            pricing=ModelPricing(
                input_usd_per_m=0.15,
                cached_input_usd_per_m=0.075,
                output_usd_per_m=0.60,
                official_pricing_url="https://openrouter.ai/api/v1/models",
            ),
            supports_reasoning_effort=False,
            is_voice_certified=True,
        ))
        self.register_model(ModelMetadata(
            model_id="anthropic/claude-opus-4.5",
            provider=ProviderType.OPENROUTER,
            display_name="Claude Opus 4.5 (OpenRouter)",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=200000,
            max_output_tokens=32768,
            pricing=ModelPricing(
                input_usd_per_m=5.00,
                cached_input_usd_per_m=0.50,
                output_usd_per_m=25.00,
                official_pricing_url="https://openrouter.ai/api/v1/models",
            ),
            supports_reasoning_effort=True,
            is_voice_certified=False,
        ))
        self.register_model(ModelMetadata(
            model_id="anthropic/claude-sonnet-4.5",
            provider=ProviderType.OPENROUTER,
            display_name="Claude Sonnet 4.5 (OpenRouter)",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=200000,
            max_output_tokens=32768,
            pricing=ModelPricing(
                input_usd_per_m=3.00,
                cached_input_usd_per_m=0.30,
                output_usd_per_m=15.00,
                official_pricing_url="https://openrouter.ai/api/v1/models",
            ),
            supports_reasoning_effort=True,
            is_voice_certified=False,
        ))
        self.register_model(ModelMetadata(
            model_id="moonshotai/kimi-k2",
            provider=ProviderType.OPENROUTER,
            display_name="Kimi K2 (OpenRouter)",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=1048576,
            max_output_tokens=32768,
            pricing=ModelPricing(
                input_usd_per_m=3.00,
                cached_input_usd_per_m=0.30,
                output_usd_per_m=15.00,
                official_pricing_url="https://openrouter.ai/api/v1/models",
            ),
            supports_reasoning_effort=True,
            is_voice_certified=False,
        ))
        self.register_model(ModelMetadata(
            model_id="qwen/qwen3-235b-a22b",
            provider=ProviderType.OPENROUTER,
            display_name="Qwen 3 235B (OpenRouter)",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=131072,
            max_output_tokens=16384,
            pricing=ModelPricing(
                input_usd_per_m=0.20,
                cached_input_usd_per_m=0.05,
                output_usd_per_m=0.60,
                official_pricing_url="https://openrouter.ai/api/v1/models",
            ),
            supports_reasoning_effort=False,
            is_voice_certified=True,
        ))

        # Initial Tier Mappings -> Route through OpenRouter Primary Gateway (DEC-008)
        self.tier_mappings[ModelTier.MAIN_AGENT] = "openai/gpt-4o"
        self.tier_mappings[ModelTier.ADVANCED_REASONING] = "anthropic/claude-opus-4.5"
        self.tier_mappings[ModelTier.ESCALATION] = "anthropic/claude-sonnet-4.5"
        self.tier_mappings[ModelTier.FAST_ECONOMICAL] = "openai/gpt-4o-mini"
        self.tier_mappings[ModelTier.ALT_REASONING] = "moonshotai/kimi-k2"
        self.tier_mappings[ModelTier.ALT_ECONOMICAL] = "qwen/qwen3-235b-a22b"

    def register_model(self, metadata: ModelMetadata):
        self.catalog[metadata.model_id] = metadata

    def register_adapter(self, provider: ProviderType, adapter: BaseProviderAdapter):
        if self.execution_mode == ExecutionMode.LIVE_ONLY and (
            provider == ProviderType.MOCK or isinstance(adapter, MockProviderAdapter)
        ):
            raise ProviderNotConfiguredError("MockProviderAdapter cannot be registered in LIVE_ONLY mode.")
        self.adapters[provider] = adapter

    def set_tenant_allowlist(self, tenant_id: str, allowed_models: Set[str]):
        self.tenant_allowlists[tenant_id] = allowed_models

    def set_tenant_credential(self, tenant_id: str, provider: str, credential: str):
        if tenant_id not in self.tenant_credentials:
            self.tenant_credentials[tenant_id] = {}
        self.tenant_credentials[tenant_id][provider] = credential

    def set_tenant_credential_mode(self, tenant_id: str, mode: str):
        clean = mode.strip().upper()
        if clean not in (CredentialMode.CENTRAL.value, CredentialMode.TENANT.value):
            raise CredentialModeError(f"Unsupported credential mode '{mode}'. Expected 'CENTRAL' or 'TENANT'.")
        self.tenant_credential_modes[tenant_id] = clean

    def set_tenant_allowed_credential_modes(self, tenant_id: str, allowed_modes: Set[str]):
        normalized = {str(m).strip().upper() for m in allowed_modes if str(m).strip()}
        for m in normalized:
            if m not in (CredentialMode.CENTRAL.value, CredentialMode.TENANT.value):
                raise CredentialModeError(f"Unsupported credential mode '{m}'. Expected 'CENTRAL' or 'TENANT'.")
        self.tenant_allowed_credential_modes[tenant_id] = normalized

    def set_tenant_quota_usd(self, tenant_id: str, max_usd: float):
        if max_usd <= 0:
            raise ValueError("Quota ceiling must be positive.")
        self.tenant_quotas_usd[tenant_id] = float(max_usd)

    def resolve_model_id(self, request: ChatRequest) -> str:
        """Resolves target model ID from request, applying tier mappings or defaults."""
        if request.model_id:
            return request.model_id
        if request.tier and request.tier in self.tier_mappings:
            return self.tier_mappings[request.tier]
        if request.is_voice:
            return self.tier_mappings[ModelTier.FAST_ECONOMICAL]
        return self.tier_mappings[ModelTier.MAIN_AGENT]

    def calculate_cost(self, model_meta: ModelMetadata, usage: TokenUsage, is_batch: bool = False, is_us_region: bool = False) -> float:
        """
        Calculates exact USD expense.
        Delegates strictly to PricingCatalogue when configured without swallowing exceptions.
        Applies standard non-double-counted cached-token math: (prompt_tokens - cached_tokens) * in_rate + cached_tokens * cache_rate.
        """
        if self.pricing_catalogue:
            from src.core.pricing_catalogue import ProcessingMode
            mode = ProcessingMode.BATCH_50 if is_batch else ProcessingMode.STANDARD_REALTIME
            region = "us-only" if is_us_region else "global"
            return self.pricing_catalogue.calculate_call_cost(
                provider=model_meta.provider.value,
                model_id=model_meta.model_id,
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                cached_tokens=usage.cached_tokens,
                region=region,
                processing_mode=mode,
            )

        p = model_meta.pricing
        uncached_prompt = max(0, usage.prompt_tokens - usage.cached_tokens)
        in_cost = (uncached_prompt / 1_000_000.0) * p.input_usd_per_m
        cache_cost = (usage.cached_tokens / 1_000_000.0) * p.cached_input_usd_per_m
        out_cost = (usage.completion_tokens / 1_000_000.0) * p.output_usd_per_m
        total = in_cost + cache_cost + out_cost

        if is_batch:
            total *= p.batch_discount
        if is_us_region:
            total *= p.us_region_multiplier
        return round(total, 6)

    def validate_request_governance(self, request: ChatRequest, model_meta: ModelMetadata):
        """Enforces availability, tenant allowlist, model lifecycle, voice restrictions, and capability support."""
        if not model_meta.is_available:
            raise ModelManagerError(f"Model '{model_meta.model_id}' is currently marked unavailable.")
        if model_meta.lifecycle == ModelLifecycle.RETIRED:
            raise ModelManagerError(f"Model {model_meta.model_id} is retired and cannot be invoked.")

        # 2. Tenant Provider/Model Allowlist
        if request.tenant_id in self.tenant_allowlists:
            allowed = self.tenant_allowlists[request.tenant_id]
            if model_meta.model_id not in allowed:
                raise TenantProviderPolicyViolationError(
                    f"Tenant '{request.tenant_id}' is not authorized to invoke model '{model_meta.model_id}'"
                )

        # 3. Voice-Tier Policy
        if request.is_voice and not model_meta.is_voice_certified:
            raise VoiceTierPolicyViolationError(
                f"Model '{model_meta.model_id}' is not certified for real-time voice interactions (requires is_voice_certified=True)"
            )

        # 4. Capability Enforcement
        if request.reasoning_effort and not model_meta.supports_reasoning_effort:
            raise CapabilityNotSupportedError(
                f"Model '{model_meta.model_id}' does not support reasoning_effort configuration."
            )
        if request.tools and not model_meta.supports_tools:
            raise CapabilityNotSupportedError(
                f"Model '{model_meta.model_id}' does not support tool calling."
            )
        if request.response_schema and not model_meta.supports_structured_output:
            raise CapabilityNotSupportedError(
                f"Model '{model_meta.model_id}' does not support structured JSON schema output."
            )

    def get_tenant_credential(self, tenant_id: str, provider: ProviderType) -> str:
        """Retrieves tenant-isolated credential under RLS."""
        if self.persistence:
            try:
                db_cred = self.persistence.get_tenant_credential(tenant_id, provider.value)
                if db_cred:
                    return db_cred
            except Exception as e:
                raise TenantCredentialIsolationError(
                    f"Encrypted credential retrieval failed for tenant '{tenant_id}' provider '{provider.value}': {type(e).__name__}"
                ) from e

        tenant_creds = self.tenant_credentials.get(tenant_id, {})
        cred = tenant_creds.get(provider.value)
        if not cred:
            if provider == ProviderType.MOCK and self.execution_mode == ExecutionMode.MOCK_ALLOWED:
                return "mock_secret_key"
            raise TenantCredentialIsolationError(
                f"No isolated credential found for tenant '{tenant_id}' and provider '{provider.value}'"
            )
        return cred

    def resolve_credential_with_mode(
        self, request: ChatRequest, model_meta: ModelMetadata
    ) -> Tuple[str, str]:
        """
        DEC-009 explicit credential mode resolver (`CENTRAL` vs `TENANT`).
        - Zero silent switching between modes.
        - Enforces tenant quotas under CENTRAL mode.
        - Never falls back to CENTRAL if TENANT mode key is absent or invalid.
        """
        if model_meta.provider != ProviderType.OPENROUTER:
            raw = self.get_tenant_credential(request.tenant_id, model_meta.provider)
            return raw, CredentialMode.TENANT.value

        explicit_mode = request.credential_mode or self.tenant_credential_modes.get(request.tenant_id)
        if not explicit_mode and self.persistence and hasattr(self.persistence, "list_model_configs"):
            configs = self.persistence.list_model_configs(request.tenant_id)
            for cfg in configs:
                if cfg.get("model_id") == model_meta.model_id:
                    explicit_mode = cfg.get("credential_mode")
                    break

        if not explicit_mode:
            raise CredentialModeError(
                f"Explicit OpenRouter credential_mode ('CENTRAL' or 'TENANT') is required for tenant '{request.tenant_id}'."
            )

        mode = str(explicit_mode).strip().upper()
        if mode not in (CredentialMode.CENTRAL.value, CredentialMode.TENANT.value):
            raise CredentialModeError(f"Invalid credential_mode '{explicit_mode}'; must be 'CENTRAL' or 'TENANT'.")

        allowed_modes = self.tenant_allowed_credential_modes.get(request.tenant_id)
        if allowed_modes is not None and mode not in allowed_modes:
            raise CredentialModeError(
                f"Credential mode '{mode}' is not permitted for tenant '{request.tenant_id}'."
            )

        if mode == CredentialMode.CENTRAL.value:
            # Enforce tenant budget quota ceiling before granting central credential
            quota = self.tenant_quotas_usd.get(request.tenant_id)
            if quota is not None:
                spent = sum(
                    r.total_cost_usd
                    for r in self.usage_records
                    if r.tenant_id == request.tenant_id and r.credential_mode == CredentialMode.CENTRAL.value
                )
                if self.persistence and hasattr(self.persistence, "query_tenant_usage"):
                    spent = max(
                        spent,
                        sum(
                            float(row.get("cost_usd", 0.0))
                            for row in self.persistence.query_tenant_usage(request.tenant_id)
                            if row.get("credential_mode") == CredentialMode.CENTRAL.value
                        ),
                    )
                if spent >= quota:
                    raise CredentialModeError(
                        f"Tenant '{request.tenant_id}' exhausted CENTRAL OpenRouter budget quota (${quota:.4f})."
                    )

            central_key: Optional[str] = None
            if self._central_openrouter_key_resolver is not None:
                central_key = self._central_openrouter_key_resolver()
            elif self.persistence is not None and hasattr(self.persistence, "get_central_openrouter_credential"):
                central_key = self.persistence.get_central_openrouter_credential(
                    requesting_tenant_id=request.tenant_id,
                    reason=f"inference:{model_meta.model_id}",
                )
            if not central_key or not str(central_key).strip():
                raise CredentialModeError(
                    "Central OpenRouter credential is not configured in encrypted protected storage (failing closed)."
                )
            return str(central_key).strip(), CredentialMode.CENTRAL.value

        # TENANT mode: strict tenant-owned encrypted credential only; zero fallback to CENTRAL
        try:
            tenant_key = self.get_tenant_credential(request.tenant_id, ProviderType.OPENROUTER)
        except Exception as exc:
            raise CredentialModeError(
                f"Tenant '{request.tenant_id}' configured for TENANT OpenRouter mode lacks a valid encrypted key "
                "(no central key fallback permitted)."
            ) from exc
        if not tenant_key or not tenant_key.strip():
            raise CredentialModeError("Tenant OpenRouter credential is empty.")
        return tenant_key.strip(), CredentialMode.TENANT.value

    def _select_adapter_fail_closed(self, model_meta: ModelMetadata) -> BaseProviderAdapter:
        """
        Strict fail-closed adapter resolution:
        - NEVER silently falls back to MockProviderAdapter.
        - Rejects MockProviderAdapter in LIVE_ONLY mode.
        """
        adapter = self.adapters.get(model_meta.provider)
        if adapter is None:
            raise ProviderNotConfiguredError(
                f"No adapter registered for provider '{model_meta.provider.value}' (model '{model_meta.model_id}'). "
                "Silent mock fallback is strictly prohibited."
            )
        if self.execution_mode == ExecutionMode.LIVE_ONLY and isinstance(adapter, MockProviderAdapter):
            raise ProviderNotConfiguredError(
                f"MockProviderAdapter cannot execute for model '{model_meta.model_id}' in LIVE_ONLY mode."
            )
        return adapter

    async def execute_chat_with_fallback(
        self, request: ChatRequest, fallback_candidates: Optional[List[str]] = None
    ) -> ChatResponse:
        """
        Executes chat completion with explicit fallback allowlist, strict credential modes,
        duplicate tool prevention, structured output verification, and attributable billing.
        """
        primary_model_id = self.resolve_model_id(request)
        if primary_model_id not in self.catalog:
            raise ModelNotFoundError(f"Primary model '{primary_model_id}' is not registered in catalogue.")
        primary_provider = self.catalog[primary_model_id].provider

        candidate_ids = [primary_model_id]
        if fallback_candidates:
            for fb in fallback_candidates:
                if fb not in candidate_ids:
                    if fb in self.catalog and primary_provider == ProviderType.OPENROUTER:
                        fb_prov = self.catalog[fb].provider
                        if fb_prov != ProviderType.OPENROUTER and not self.allow_direct_provider_fallback:
                            raise GatewayFallbackPolicyError(
                                f"Direct provider fallback '{fb}' ({fb_prov.value}) rejected when primary is OpenRouter (DEC-008)."
                            )
                    candidate_ids.append(fb)

        effective_req_id = request.request_id or f"req-{uuid.uuid4().hex[:16]}"
        effective_policy = request.budget_policy or self.budget_policy
        enforce_budget = (
            self.require_budget_enforcement
            or (effective_policy is not None)
            or (self.guardrail_controller is not None)
        )
        reservation = None
        if enforce_budget:
            from src.core.openrouter_accounting import (
                OpenRouterRawUsage,
                OpenRouterSettlementLedger,
                SettlementStatus,
                validate_and_estimate_openrouter_request,
            )
            from src.core.qualification_guardrails import (
                GuardrailErrorCode,
                QualificationGuardrailError,
                ReservationOutcome,
            )
            from src.core.transport import TransportMode

            if effective_policy is None or self.guardrail_controller is None:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                    "Budget enforcement is active, but budget_policy or guardrail_controller is missing (failing closed).",
                )
            if self.settlement_ledger is None:
                self.settlement_ledger = OpenRouterSettlementLedger()
            if not getattr(effective_policy, "allow_model_substitution", False) and len(candidate_ids) > 1:
                raise GatewayFallbackPolicyError(
                    f"Model substitution via fallback_candidates is prohibited by budget policy for '{primary_model_id}'."
                )

        last_error = None
        start_time = time.time()

        for model_id in candidate_ids:
            if model_id not in self.catalog:
                continue
            model_meta = self.catalog[model_id]

            try:
                self.validate_request_governance(request, model_meta)
                adapter = self._select_adapter_fail_closed(model_meta)
                credential, cred_mode = self.resolve_credential_with_mode(request, model_meta)

                if enforce_budget:
                    try:
                        _, _, _, estimate = validate_and_estimate_openrouter_request(
                            model_manager=self,
                            request=request,
                            guardrail_controller=self.guardrail_controller,
                            policy=effective_policy,
                        )
                        transport_mode = (
                            TransportMode.INJECTED
                            if (getattr(adapter, "http_transport", None) is not None or getattr(adapter, "mock_network_transport", None) is not None or getattr(adapter, "_http_client", None) is not None)
                            else TransportMode.LIVE
                        )
                        reservation = self.guardrail_controller.reserve_request(
                            provider=model_meta.provider.value,
                            transport_mode=transport_mode,
                            explicit_estimated_cost_usd=estimate.estimated_worst_case_cost_usd,
                            is_prompt=True,
                        )
                        if self.persistence and hasattr(self.persistence, "create_openrouter_budget_reservation"):
                            ctrl_cfg = getattr(self.guardrail_controller, "config", None)
                            max_total_spend = getattr(ctrl_cfg, "max_spend_usd", None)
                            self.persistence.create_openrouter_budget_reservation(
                                tenant_id=request.tenant_id,
                                session_id=getattr(request, "session_id", None) or "unknown-session",
                                provider=model_meta.provider.value,
                                model_id=model_meta.model_id,
                                credential_mode=cred_mode,
                                request_id=effective_req_id,
                                reserved_amount_usd=float(estimate.estimated_worst_case_cost_usd),
                                currency="USD",
                                pricing_tier=getattr(estimate, "pricing_tier", None),
                                max_total_spend_usd=float(max_total_spend) if max_total_spend is not None else None,
                            )
                    except Exception as pre_exc:
                        if reservation is not None:
                            self.guardrail_controller.settle_reservation(
                                reservation.reservation_id,
                                outcome=ReservationOutcome.FAILED_BEFORE_DISPATCH,
                            )
                            reservation = None
                        self.settlement_ledger.record_rejected_pre_dispatch(
                            tenant_id=request.tenant_id,
                            request_id=effective_req_id,
                            model_id=model_meta.model_id,
                            credential_mode=cred_mode,
                            streaming=False,
                            reason=f"{type(pre_exc).__name__}: {pre_exc}",
                        )
                        raise

                try:
                    response = await adapter.execute_chat(request, model_meta, credential)
                except BaseException as exec_exc:
                    if enforce_budget and reservation is not None:
                        ambig_usage = OpenRouterRawUsage(
                            request_id=effective_req_id,
                            usage_present=False,
                            prompt_tokens=None,
                            completion_tokens=None,
                            reasoning_tokens=None,
                            cached_tokens=None,
                            cache_write_tokens=None,
                            total_tokens=None,
                            billable_output_tokens=None,
                            reasoning_included_in_completion=None,
                            is_valid=False,
                            validation_error=f"Provider execution interrupted ({type(exec_exc).__name__})",
                        )
                        self.settlement_ledger.finalize_settlement(
                            tenant_id=request.tenant_id,
                            request_id=effective_req_id,
                            model_id=model_meta.model_id,
                            credential_mode=cred_mode,
                            streaming=False,
                            raw_usage=ambig_usage,
                            pricing_catalogue=self.pricing_catalogue,
                            guardrail_controller=self.guardrail_controller,
                            reservation=reservation,
                        )
                        if self.persistence and hasattr(self.persistence, "settle_openrouter_budget_reservation"):
                            self.persistence.settle_openrouter_budget_reservation(
                                tenant_id=request.tenant_id,
                                request_id=effective_req_id,
                                target_status="UNKNOWN",
                                confirmed_cost_usd=None,
                                settlement_reason=f"Provider execution interrupted ({type(exec_exc).__name__})",
                                raw_usage_json=None,
                            )
                    raise

                response.latency_ms = (time.time() - start_time) * 1000.0
                response.credential_mode = cred_mode
                response.request_id = response.request_id or effective_req_id

                if enforce_budget and reservation is not None:
                    u = response.usage
                    is_valid_usage = bool(u.usage_present and not u.usage_malformed)
                    raw_u_dict = u.raw_usage if isinstance(u.raw_usage, dict) else {}
                    p_details = raw_u_dict.get("prompt_tokens_details") or {}
                    c_details = raw_u_dict.get("completion_tokens_details") or {}
                    r_tokens = c_details.get("reasoning_tokens") if isinstance(c_details, dict) else None
                    cw_tokens = p_details.get("cache_write_tokens") if isinstance(p_details, dict) else None
                    raw_usage_obj = OpenRouterRawUsage(
                        request_id=effective_req_id,
                        usage_present=bool(u.usage_present),
                        prompt_tokens=u.prompt_tokens if is_valid_usage else None,
                        completion_tokens=u.completion_tokens if is_valid_usage else None,
                        reasoning_tokens=int(r_tokens) if isinstance(r_tokens, int) and not isinstance(r_tokens, bool) else None,
                        cached_tokens=u.cached_tokens if is_valid_usage else None,
                        cache_write_tokens=int(cw_tokens) if isinstance(cw_tokens, int) and not isinstance(cw_tokens, bool) else None,
                        total_tokens=u.total_tokens if is_valid_usage else None,
                        billable_output_tokens=u.completion_tokens if is_valid_usage else None,
                        reasoning_included_in_completion=True if r_tokens is not None else None,
                        is_valid=is_valid_usage,
                        validation_error=None if is_valid_usage else (
                            "OpenRouter response malformed usage" if u.usage_malformed else "OpenRouter response missing usage"
                        ),
                    )
                    settlement_rec = self.settlement_ledger.finalize_settlement(
                        tenant_id=request.tenant_id,
                        request_id=effective_req_id,
                        model_id=model_meta.model_id,
                        credential_mode=cred_mode,
                        streaming=False,
                        raw_usage=raw_usage_obj,
                        pricing_catalogue=self.pricing_catalogue,
                        guardrail_controller=self.guardrail_controller,
                        reservation=reservation,
                        preserved_reasoning_details_count=len(response.reasoning_details) if isinstance(response.reasoning_details, list) else (1 if response.reasoning_details else 0),
                        preserved_tool_call_ids=tuple(tc.id for tc in (response.tool_calls or []) if tc.id),
                    )
                    if self.persistence and hasattr(self.persistence, "settle_openrouter_budget_reservation"):
                        settled_ok = (
                            is_valid_usage
                            and getattr(settlement_rec, "status", None) == SettlementStatus.SETTLED
                            and settlement_rec.confirmed_cost_usd is not None
                        )
                        self.persistence.settle_openrouter_budget_reservation(
                            tenant_id=request.tenant_id,
                            request_id=effective_req_id,
                            target_status="SETTLED" if settled_ok else "UNKNOWN",
                            confirmed_cost_usd=float(settlement_rec.confirmed_cost_usd) if settled_ok else None,
                            settlement_reason=(
                                "SETTLED"
                                if settled_ok
                                else (
                                    getattr(settlement_rec, "settlement_reason", None)
                                    or raw_usage_obj.validation_error
                                    or "OpenRouter usage missing or malformed"
                                )
                            ),
                            raw_usage_json=json.dumps(raw_u_dict, default=str) if raw_u_dict else None,
                        )
                    if not is_valid_usage:
                        raise ProviderResponseError(
                            raw_usage_obj.validation_error or "OpenRouter usage missing or malformed; refusing zero settlement."
                        )
                    if settlement_rec.confirmed_cost_usd is not None:
                        response.cost_usd = float(settlement_rec.confirmed_cost_usd)

                # Tool Call Normalization & Duplicate Prevention
                if response.tool_calls:
                    for tc in response.tool_calls:
                        if tc.id in request.executed_tool_call_ids:
                            raise DuplicateToolExecutionError(
                                f"Duplicate execution prevented for tool call '{tc.id}' ({tc.name})"
                            )
                        if self.persistence:
                            reg_name = tc.name[4:] if tc.name.startswith("n8n:") else tc.name
                            reg_ok = self.persistence.register_tool_execution(
                                request.tenant_id,
                                tc.id,
                                reg_name,
                                tc.arguments,
                                session_id=request.session_id,
                                agent_id=request.agent_id,
                            )
                            if not reg_ok:
                                raise DuplicateToolExecutionError(
                                    f"Duplicate execution prevented by durable persistence for tool call '{tc.id}' ({tc.name})"
                                )

                # Structured Output Validation
                if request.response_schema and response.content:
                    try:
                        parsed_json = json.loads(response.content)
                        validated_obj = request.response_schema.model_validate(parsed_json)
                        response.structured_data = validated_obj
                    except (json.JSONDecodeError, ValidationError) as ve:
                        raise StructuredOutputValidationError(
                            f"Model output failed schema validation for {request.response_schema.__name__}: {str(ve)}"
                        )

                if self.execution_mode == ExecutionMode.LIVE_ONLY and model_meta.provider == ProviderType.OPENROUTER:
                    u = getattr(response, "usage", None)
                    if (
                        u is None
                        or getattr(u, "usage_malformed", False)
                        or (
                            int(getattr(u, "total_tokens", 0) or 0) <= 0
                            and int(getattr(u, "prompt_tokens", 0) or 0) <= 0
                            and int(getattr(u, "completion_tokens", 0) or 0) <= 0
                            and (response.content or response.tool_calls)
                        )
                    ):
                        raise ProviderResponseError(
                            "OpenRouter response missing/malformed/zero usage in LIVE_ONLY mode; refusing zero-cost usage record."
                        )

                # Cost Accounting (only billed on valid model response; no duplicate request billing)
                cost = self.calculate_cost(
                    model_meta,
                    response.usage,
                    is_batch=request.is_batch,
                    is_us_region=request.is_us_region,
                )
                response.cost_usd = cost

                dedup_key = (request.tenant_id, effective_req_id)
                if dedup_key not in self._recorded_request_ids:
                    self._recorded_request_ids.add(dedup_key)
                    record = UsageRecord(
                        tenant_id=request.tenant_id,
                        model_id=model_meta.model_id,
                        provider=model_meta.provider.value,
                        prompt_tokens=response.usage.prompt_tokens,
                        cached_tokens=response.usage.cached_tokens,
                        completion_tokens=response.usage.completion_tokens,
                        total_tokens=response.usage.total_tokens,
                        total_cost_usd=cost,
                        agent_id=request.agent_id,
                        credential_mode=cred_mode,
                        request_id=effective_req_id,
                    )
                    self.usage_records.append(record)

                    if self.persistence:
                        self.persistence.record_usage(
                            tenant_id=request.tenant_id,
                            model_id=model_meta.model_id,
                            provider=model_meta.provider.value,
                            prompt_tokens=response.usage.prompt_tokens,
                            cached_tokens=response.usage.cached_tokens,
                            completion_tokens=response.usage.completion_tokens,
                            cost_usd=cost,
                            agent_id=request.agent_id,
                            credential_mode=cred_mode,
                            request_id=effective_req_id,
                        )

                return response

            except (ProviderTimeoutError, ProviderRateLimitError, ProviderResponseError) as pe:
                if enforce_budget and not getattr(effective_policy, "allow_model_substitution", False):
                    raise
                logger.warning(f"Provider error on {model_id}: {pe}. Evaluating approved fallback.")
                last_error = pe
                continue
            except (
                VoiceTierPolicyViolationError,
                TenantProviderPolicyViolationError,
                CapabilityNotSupportedError,
                TenantCredentialIsolationError,
                ProviderNotConfiguredError,
                GatewayFallbackPolicyError,
                DuplicateToolExecutionError,
                StructuredOutputValidationError,
            ) as ge:
                raise ge

        raise AllProvidersUnavailableError(
            f"All candidate models exhausted {candidate_ids}. Last error: {str(last_error)}"
        )

    async def execute_stream(
        self, request: ChatRequest
    ) -> AsyncGenerator[StreamChunk, None]:
        """Executes SSE stream through fail-closed adapter, budget reservation/settlement, & DEC-009 credential resolution."""
        effective_req_id = request.request_id or f"req-{uuid.uuid4().hex[:16]}"
        effective_policy = request.budget_policy or self.budget_policy
        enforce_budget = (
            self.require_budget_enforcement
            or (effective_policy is not None)
            or (self.guardrail_controller is not None)
        )
        reservation = None
        if enforce_budget:
            from src.core.openrouter_accounting import (
                OpenRouterRawUsage,
                OpenRouterSettlementLedger,
                SettlementStatus,
                validate_and_estimate_openrouter_request,
            )
            from src.core.qualification_guardrails import (
                GuardrailErrorCode,
                QualificationGuardrailError,
                ReservationOutcome,
            )
            from src.core.transport import TransportMode

            if effective_policy is None or self.guardrail_controller is None:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                    "Budget enforcement is active, but budget_policy or guardrail_controller is missing (failing closed).",
                )
            if self.settlement_ledger is None:
                self.settlement_ledger = OpenRouterSettlementLedger()

        model_id = self.resolve_model_id(request)
        if model_id not in self.catalog:
            raise ModelNotFoundError(f"Model '{model_id}' not found in catalog.")
        model_meta = self.catalog[model_id]
        if not model_meta.supports_streaming:
            raise CapabilityNotSupportedError(f"Model '{model_id}' does not support streaming.")

        self.validate_request_governance(request, model_meta)
        adapter = self._select_adapter_fail_closed(model_meta)
        credential, cred_mode = self.resolve_credential_with_mode(request, model_meta)

        if enforce_budget:
            try:
                _, _, _, estimate = validate_and_estimate_openrouter_request(
                    model_manager=self,
                    request=request,
                    guardrail_controller=self.guardrail_controller,
                    policy=effective_policy,
                )
                transport_mode = (
                    TransportMode.INJECTED
                    if (
                        getattr(adapter, "http_transport", None) is not None
                        or getattr(adapter, "mock_network_transport", None) is not None
                        or getattr(adapter, "_http_client", None) is not None
                    )
                    else TransportMode.LIVE
                )
                reservation = self.guardrail_controller.reserve_request(
                    provider=model_meta.provider.value,
                    transport_mode=transport_mode,
                    explicit_estimated_cost_usd=estimate.estimated_worst_case_cost_usd,
                    is_prompt=True,
                )
                if self.persistence and hasattr(self.persistence, "create_openrouter_budget_reservation"):
                    ctrl_cfg = getattr(self.guardrail_controller, "config", None)
                    max_total_spend = getattr(ctrl_cfg, "max_spend_usd", None)
                    self.persistence.create_openrouter_budget_reservation(
                        tenant_id=request.tenant_id,
                        session_id=getattr(request, "session_id", None) or "unknown-session",
                        provider=model_meta.provider.value,
                        model_id=model_meta.model_id,
                        credential_mode=cred_mode,
                        request_id=effective_req_id,
                        reserved_amount_usd=float(estimate.estimated_worst_case_cost_usd),
                        currency="USD",
                        pricing_tier=getattr(estimate, "pricing_tier", None),
                        max_total_spend_usd=float(max_total_spend) if max_total_spend is not None else None,
                    )
            except Exception as pre_exc:
                if reservation is not None:
                    self.guardrail_controller.settle_reservation(
                        reservation.reservation_id,
                        outcome=ReservationOutcome.FAILED_BEFORE_DISPATCH,
                    )
                    reservation = None
                self.settlement_ledger.record_rejected_pre_dispatch(
                    tenant_id=request.tenant_id,
                    request_id=effective_req_id,
                    model_id=model_meta.model_id,
                    credential_mode=cred_mode,
                    streaming=True,
                    reason=f"{type(pre_exc).__name__}: {pre_exc}",
                )
                raise

        last_usage: Optional[TokenUsage] = None
        completed_cleanly = False
        settled = False
        interrupted_reason: Optional[str] = None
        try:
            async for chunk in adapter.execute_stream(request, model_meta, credential):
                if chunk.usage is not None and (chunk.usage.usage_present or chunk.usage.usage_malformed):
                    last_usage = chunk.usage
                yield chunk
            completed_cleanly = True
        except BaseException as exec_exc:
            interrupted_reason = f"Provider stream interrupted ({type(exec_exc).__name__})"
            raise
        finally:
            if enforce_budget and reservation is not None and not settled:
                settled = True
                if not completed_cleanly:
                    reason = interrupted_reason or "Provider stream closed before completion"
                    ambig_usage = OpenRouterRawUsage(
                        request_id=effective_req_id,
                        usage_present=False,
                        prompt_tokens=None,
                        completion_tokens=None,
                        reasoning_tokens=None,
                        cached_tokens=None,
                        cache_write_tokens=None,
                        total_tokens=None,
                        billable_output_tokens=None,
                        reasoning_included_in_completion=None,
                        is_valid=False,
                        validation_error=reason,
                    )
                    self.settlement_ledger.finalize_settlement(
                        tenant_id=request.tenant_id,
                        request_id=effective_req_id,
                        model_id=model_meta.model_id,
                        credential_mode=cred_mode,
                        streaming=True,
                        raw_usage=ambig_usage,
                        pricing_catalogue=self.pricing_catalogue,
                        guardrail_controller=self.guardrail_controller,
                        reservation=reservation,
                    )
                    if self.persistence and hasattr(self.persistence, "settle_openrouter_budget_reservation"):
                        self.persistence.settle_openrouter_budget_reservation(
                            tenant_id=request.tenant_id,
                            request_id=effective_req_id,
                            target_status="UNKNOWN",
                            confirmed_cost_usd=None,
                            settlement_reason=reason,
                            raw_usage_json=None,
                        )
                else:
                    u = last_usage or TokenUsage(usage_present=False)
                    is_valid_usage = bool(u.usage_present and not u.usage_malformed)
                    raw_u_dict = u.raw_usage if isinstance(u.raw_usage, dict) else {}
                    p_details = raw_u_dict.get("prompt_tokens_details") or {}
                    c_details = raw_u_dict.get("completion_tokens_details") or {}
                    r_tokens = c_details.get("reasoning_tokens") if isinstance(c_details, dict) else None
                    cw_tokens = p_details.get("cache_write_tokens") if isinstance(p_details, dict) else None
                    raw_usage_obj = OpenRouterRawUsage(
                        request_id=effective_req_id,
                        usage_present=bool(u.usage_present),
                        prompt_tokens=u.prompt_tokens if is_valid_usage else None,
                        completion_tokens=u.completion_tokens if is_valid_usage else None,
                        reasoning_tokens=int(r_tokens) if isinstance(r_tokens, int) and not isinstance(r_tokens, bool) else None,
                        cached_tokens=u.cached_tokens if is_valid_usage else None,
                        cache_write_tokens=int(cw_tokens) if isinstance(cw_tokens, int) and not isinstance(cw_tokens, bool) else None,
                        total_tokens=u.total_tokens if is_valid_usage else None,
                        billable_output_tokens=u.completion_tokens if is_valid_usage else None,
                        reasoning_included_in_completion=True if r_tokens is not None else None,
                        is_valid=is_valid_usage,
                        validation_error=None if is_valid_usage else (
                            "OpenRouter stream malformed usage" if u.usage_malformed else "OpenRouter stream missing usage"
                        ),
                    )
                    settlement_rec = self.settlement_ledger.finalize_settlement(
                        tenant_id=request.tenant_id,
                        request_id=effective_req_id,
                        model_id=model_meta.model_id,
                        credential_mode=cred_mode,
                        streaming=True,
                        raw_usage=raw_usage_obj,
                        pricing_catalogue=self.pricing_catalogue,
                        guardrail_controller=self.guardrail_controller,
                        reservation=reservation,
                    )
                    if self.persistence and hasattr(self.persistence, "settle_openrouter_budget_reservation"):
                        settled_ok = (
                            is_valid_usage
                            and getattr(settlement_rec, "status", None) == SettlementStatus.SETTLED
                            and settlement_rec.confirmed_cost_usd is not None
                        )
                        self.persistence.settle_openrouter_budget_reservation(
                            tenant_id=request.tenant_id,
                            request_id=effective_req_id,
                            target_status="SETTLED" if settled_ok else "UNKNOWN",
                            confirmed_cost_usd=float(settlement_rec.confirmed_cost_usd) if settled_ok else None,
                            settlement_reason=(
                                "SETTLED"
                                if settled_ok
                                else (
                                    getattr(settlement_rec, "settlement_reason", None)
                                    or raw_usage_obj.validation_error
                                    or "OpenRouter stream usage missing or malformed"
                                )
                            ),
                            raw_usage_json=json.dumps(raw_u_dict, default=str) if raw_u_dict else None,
                        )
                    if not is_valid_usage:
                        raise ProviderResponseError(
                            raw_usage_obj.validation_error or "OpenRouter stream usage missing or malformed; refusing zero settlement."
                        )

    async def execute_tool_call(
        self,
        tenant_id: str,
        tool_call: ToolCall,
        tool_callable: Callable[..., Any],
        requires_human_approval: bool = False,
        timeout_sec: float = 30.0,
        requested_by: Optional[str] = None,
        request_token: Optional[str] = None,
        approval_ttl_sec: Optional[float] = None,
        pre_dispatch_hook: Optional[Callable[[], Any]] = None,
        session_id: Optional[str] = None,
        agent_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Executes a single tool call through the durable state machine.
        Fails closed if execution_mode=LIVE_ONLY lacks durable persistence.
        """
        loop = asyncio.get_running_loop()
        if not self.persistence:
            if self.execution_mode == ExecutionMode.LIVE_ONLY:
                raise ModelManagerError("Persistent PostgresModelRepository is required to execute tools in LIVE_ONLY mode.")
            # Pure in-memory execution path for testing
            if tool_call.id in self._in_memory_executed_tools:
                raise DuplicateToolExecutionError(
                    f"Duplicate execution prevented for tool call '{tool_call.id}' ({tool_call.name})"
                )
            self._in_memory_executed_tools.add(tool_call.id)
            if requires_human_approval:
                return {"status": "PENDING_APPROVAL", "tool_execution_id": tool_call.id}
            try:
                if asyncio.iscoroutinefunction(tool_callable):
                    res = await asyncio.wait_for(tool_callable(**tool_call.arguments), timeout=timeout_sec)
                else:
                    res = await asyncio.wait_for(
                        loop.run_in_executor(None, lambda: tool_callable(**tool_call.arguments)),
                        timeout=timeout_sec,
                    )
                payload = {"result": res} if not isinstance(res, dict) else res
                return {"status": "COMMITTED", "result": payload, "deduplicated": False}
            except asyncio.CancelledError:
                logger.warning(f"In-memory tool execution '{tool_call.id}' cancelled during flight.")
                raise
            except (asyncio.TimeoutError, TimeoutError) as te:
                raise AmbiguousToolExecutionError(f"Tool execution '{tool_call.id}' timed out after {timeout_sec}s: {te}") from te

        # 1. Register execution intent (PENDING or PENDING_APPROVAL)
        is_new = self.persistence.register_tool_execution(
            tenant_id=tenant_id,
            tool_execution_id=tool_call.id,
            tool_name=tool_call.name,
            arguments=tool_call.arguments,
            requires_human_approval=requires_human_approval,
            requested_by=requested_by,
            request_token=request_token,
            approval_ttl_sec=approval_ttl_sec,
            session_id=session_id,
            agent_id=agent_id,
        )

        if not is_new:
            # Already executed and COMMITTED: fetch result and return deduplicated
            existing = self.persistence.get_tool_execution(tenant_id, tool_call.id)
            if existing and existing[0] == "COMMITTED":
                return {"status": "COMMITTED", "result": existing[1], "deduplicated": True}
            raise DuplicateToolExecutionError(
                f"Tool call '{tool_execution_id if hasattr(tool_call, 'execution_id') else tool_call.id}' "
                "was previously registered and cannot be re-executed."
            )

        if requires_human_approval:
            return {"status": "PENDING_APPROVAL", "tool_execution_id": tool_call.id}

        # Optional pre-dispatch checkpoint (allows callers/tests to cancel safely before dispatch)
        if pre_dispatch_hook is not None:
            try:
                hook_res = pre_dispatch_hook()
                if asyncio.iscoroutine(hook_res):
                    await hook_res
            except asyncio.CancelledError:
                self.persistence.cancel_pending_tool_execution(
                    tenant_id,
                    tool_call.id,
                    reason="Cancelled prior to external dispatch",
                )
                raise

        # 2. Claim execution with fencing nonce: PENDING -> EXECUTING
        execution_nonce = self.persistence.start_tool_execution_fenced(tenant_id, tool_call.id)
        committed = False
        timed_out_or_cancelled = False

        def _attach_late_observer(fut: asyncio.Future) -> None:
            def _on_done(completed_fut: asyncio.Future) -> None:
                if not timed_out_or_cancelled:
                    return
                try:
                    if completed_fut.cancelled():
                        note = f"Late executor future cancelled (nonce={execution_nonce})."
                    elif completed_fut.exception() is not None:
                        note = f"Late executor thread raised after timeout/cancel (nonce={execution_nonce}): {completed_fut.exception()}"
                    else:
                        note = f"Late executor thread completed after timeout/cancel (nonce={execution_nonce}); commit suppressed."
                    self.persistence.record_late_execution_evidence(
                        tenant_id=tenant_id,
                        tool_execution_id=tool_call.id,
                        expected_nonce=execution_nonce,
                        evidence=note,
                    )
                except Exception as obs_err:
                    logger.debug(f"Late executor observer skipped for '{tool_call.id}': {obs_err}")
            fut.add_done_callback(_on_done)

        # 3. Invoke tool callable with guarded outcome and explicit cancellation safety
        try:
            if asyncio.iscoroutinefunction(tool_callable):
                result = await asyncio.wait_for(tool_callable(**tool_call.arguments), timeout=timeout_sec)
            else:
                exec_future = loop.run_in_executor(None, lambda: tool_callable(**tool_call.arguments))
                _attach_late_observer(exec_future)
                result = await asyncio.wait_for(asyncio.shield(exec_future), timeout=timeout_sec)

            payload = {"result": result} if not isinstance(result, dict) else result
            # 4. Guarded Fenced Commit: EXECUTING -> COMMITTED
            self.persistence.commit_tool_execution(
                tenant_id,
                tool_call.id,
                payload,
                expected_nonce=execution_nonce,
            )
            committed = True
            return {"status": "COMMITTED", "result": payload, "deduplicated": False}

        except asyncio.CancelledError:
            timed_out_or_cancelled = True
            if not committed:
                err_msg = (
                    f"Async task cancelled during or after tool dispatch for '{tool_call.id}' "
                    f"(nonce={execution_nonce}); downstream outcome ambiguous and requires reconciliation."
                )
                logger.warning(err_msg)
                try:
                    self.persistence.fail_tool_execution(
                        tenant_id,
                        tool_call.id,
                        err_msg,
                        is_ambiguous=True,
                        expected_nonce=execution_nonce,
                    )
                except PersistenceInvalidStateTransitionError:
                    # Execution already transitioned (e.g. already COMMITTED or reconciled); do not overwrite.
                    pass
            raise

        except (asyncio.TimeoutError, TimeoutError) as te:
            timed_out_or_cancelled = True
            err_msg = f"Tool execution '{tool_call.id}' timed out after {timeout_sec}s (nonce={execution_nonce})"
            logger.error(f"Ambiguous timeout during tool execution: {err_msg}")
            self.persistence.fail_tool_execution(
                tenant_id,
                tool_call.id,
                err_msg,
                is_ambiguous=True,
                expected_nonce=execution_nonce,
            )
            raise AmbiguousToolExecutionError(err_msg) from te

        except Exception as exc:
            # Determinate failure: EXECUTING -> FAILED (if still EXECUTING under this nonce)
            err_msg = str(exc)
            logger.warning(f"Tool execution '{tool_call.id}' failed: {err_msg}")
            try:
                self.persistence.fail_tool_execution(
                    tenant_id,
                    tool_call.id,
                    err_msg,
                    is_ambiguous=False,
                    expected_nonce=execution_nonce,
                )
            except PersistenceInvalidStateTransitionError:
                pass
            raise

    async def execute_authorized_tool_call(
        self,
        *,
        agent_config: Any,
        session_id: str,
        tool_call: ToolCall,
        mcp_bridge: Optional[Any] = None,
        n8n_bridge: Optional[Any] = None,
        audit_sink: Optional[List[Dict[str, Any]]] = None,
        user_confirmed: bool = False,
        out_of_band_verified: bool = False,
        requires_human_approval: Optional[bool] = None,
        timeout_sec: float = 30.0,
        requested_by: Optional[str] = None,
        request_token: Optional[str] = None,
        approval_ttl_sec: Optional[float] = None,
        strict_mode: bool = False,
    ) -> Dict[str, Any]:
        """
        Server-side authorized tool execution entrypoint connecting ModelManager
        to AuthorizedAgentConfig, MCPToolBridge, and N8NWorkflowBridge.
        """
        clean_tenant = str(getattr(agent_config, "tenant_id", "") or "").strip()
        clean_agent = str(getattr(agent_config, "agent_id", "") or "").strip()
        clean_session = (session_id or "").strip()
        effective_strict = bool(strict_mode or self.execution_mode == ExecutionMode.LIVE_ONLY)

        def _record_audit(
            decision: str,
            outcome: str,
            detail: Optional[str] = None,
            *,
            risk_level: Optional[str] = None,
            approval_policy_id: Optional[str] = None,
        ) -> None:
            evt = {
                "timestamp": time.time(),
                "tenant_id": clean_tenant,
                "agent_id": clean_agent,
                "session_id": clean_session,
                "tool_call_id": getattr(tool_call, "id", ""),
                "tool_name": getattr(tool_call, "name", ""),
                "authorization_decision": decision,
                "execution_outcome": outcome,
            }
            if requested_by:
                evt["actor_id"] = requested_by
            if risk_level:
                evt["risk_level"] = risk_level
            if approval_policy_id:
                evt["approval_policy_id"] = approval_policy_id
            if detail:
                evt["detail"] = detail
            self.tool_audit_log.append(evt)
            if audit_sink is not None:
                audit_sink.append(evt)

        if not clean_tenant or not clean_agent or not clean_session:
            _record_audit("DENY", "INVALID_CONTEXT", "Missing tenant_id, agent_id, or session_id.")
            raise ModelManagerError("Non-empty tenant_id, agent_id, and session_id are required.")

        if effective_strict and clean_tenant.lower() in ("default_tenant", "tenant-default", "unknown"):
            _record_audit("DENY", "INVALID_TENANT", f"Forbidden tenant '{clean_tenant}' in strict mode.")
            raise ModelManagerError(f"Tenant '{clean_tenant}' is prohibited in strict/LIVE_ONLY mode.")

        args = tool_call.arguments if isinstance(tool_call.arguments, dict) else {}
        reserved = {
            "tenant_id",
            "agent_id",
            "user_confirmed",
            "out_of_band_verified",
            "approval_token",
            "requires_human_approval",
            "workflow_id",
            "risk_level",
            "approval_policy_id",
        }
        injected = sorted(k for k in args.keys() if k in reserved)
        if injected:
            _record_audit("DENY", "FORBIDDEN_ARGUMENT_OVERRIDE", f"Attempted override of {injected}")
            return {
                "status": "DENIED",
                "error_code": "FORBIDDEN_ARGUMENT_OVERRIDE",
                "message": f"Model arguments cannot override server-side identity/approval fields: {injected}",
            }

        tool_name = (tool_call.name or "").strip()

        # Route n8n workflow dispatches (`n8n:<workflow_name>` or listed in n8n_workflows / n8n_workflow_policies)
        n8n_workflows = set(getattr(agent_config, "n8n_workflows", ()) or ())
        policies_map = getattr(agent_config, "n8n_workflow_policies", None) or {}
        is_n8n = tool_name.startswith("n8n:") or ((tool_name in n8n_workflows or tool_name in policies_map) and n8n_bridge is not None)
        if is_n8n:
            action_name = tool_name[4:] if tool_name.startswith("n8n:") else tool_name
            if effective_strict and not policies_map:
                _record_audit("DENY", "N8N_POLICY_MISSING", "Authoritative n8n_workflow_policies required in strict/LIVE_ONLY mode.")
                return {
                    "status": "DENIED",
                    "error_code": "N8N_POLICY_MISSING",
                    "message": "Authoritative n8n workflow policy is required in strict/LIVE_ONLY mode.",
                }

            if policies_map:
                if action_name not in policies_map or (n8n_workflows and action_name not in n8n_workflows):
                    _record_audit("DENY", "WORKFLOW_NOT_AUTHORIZED", f"Workflow '{action_name}' not in authoritative policy.")
                    return {
                        "status": "DENIED",
                        "error_code": "WORKFLOW_NOT_AUTHORIZED",
                        "message": f"n8n workflow '{action_name}' is not authorized for agent '{clean_agent}'.",
                    }
                policy = policies_map[action_name]
            else:
                if action_name not in n8n_workflows:
                    _record_audit("DENY", "WORKFLOW_NOT_AUTHORIZED", f"Workflow '{action_name}' not in allowlist.")
                    return {
                        "status": "DENIED",
                        "error_code": "WORKFLOW_NOT_AUTHORIZED",
                        "message": f"n8n workflow '{action_name}' is not authorized for agent '{clean_agent}'.",
                    }
                from src.core.agent_config import N8NWorkflowPolicy
                policy = N8NWorkflowPolicy(workflow_id=action_name, enabled=True, risk_level="low", requires_human_approval=False)

            policy_risk = str(getattr(policy, "risk_level", "low")).lower()
            policy_id = getattr(policy, "approval_policy_id", None)

            if not getattr(policy, "enabled", True):
                _record_audit(
                    "DENY",
                    "WORKFLOW_DISABLED",
                    f"Workflow '{action_name}' is disabled by policy.",
                    risk_level=policy_risk,
                    approval_policy_id=policy_id,
                )
                return {
                    "status": "DENIED",
                    "error_code": "WORKFLOW_DISABLED",
                    "message": f"n8n workflow '{action_name}' is disabled for agent '{clean_agent}'.",
                }
            if getattr(policy, "tenant_id", None) is not None and policy.tenant_id != clean_tenant:
                _record_audit(
                    "DENY",
                    "WORKFLOW_TENANT_MISMATCH",
                    f"Workflow '{action_name}' belongs to tenant '{policy.tenant_id}', not '{clean_tenant}'.",
                    risk_level=policy_risk,
                    approval_policy_id=policy_id,
                )
                return {
                    "status": "DENIED",
                    "error_code": "WORKFLOW_TENANT_MISMATCH",
                    "message": f"n8n workflow '{action_name}' is not owned by tenant '{clean_tenant}'.",
                }
            if getattr(policy, "agent_id", None) is not None and policy.agent_id != clean_agent:
                _record_audit(
                    "DENY",
                    "WORKFLOW_AGENT_MISMATCH",
                    f"Workflow '{action_name}' belongs to agent '{policy.agent_id}', not '{clean_agent}'.",
                    risk_level=policy_risk,
                    approval_policy_id=policy_id,
                )
                return {
                    "status": "DENIED",
                    "error_code": "WORKFLOW_AGENT_MISMATCH",
                    "message": f"n8n workflow '{action_name}' is not owned by agent '{clean_agent}'.",
                }

            if n8n_bridge is None:
                _record_audit("DENY", "N8N_BRIDGE_UNCONFIGURED", "N8NWorkflowBridge is not configured.")
                raise ModelManagerError("N8NWorkflowBridge is required to dispatch authorized n8n workflows.")
            if effective_strict and getattr(n8n_bridge, "mock_mode", False):
                _record_audit("DENY", "N8N_MOCK_PROHIBITED", "mock_mode=True prohibited in strict mode.")
                raise ModelManagerError("N8NWorkflowBridge mock_mode=True is prohibited in strict/LIVE_ONLY mode.")

            configured_url = getattr(agent_config, "n8n_webhook_url", None)
            bridge_url = getattr(n8n_bridge, "webhook_url", None)
            if configured_url and bridge_url != configured_url:
                _record_audit("DENY", "N8N_WEBHOOK_URL_MISMATCH", "Bridge webhook URL does not match AuthorizedAgentConfig.")
                raise ModelManagerError("N8NWorkflowBridge webhook_url does not match AuthorizedAgentConfig.n8n_webhook_url.")
            if effective_strict and not bridge_url:
                _record_audit("DENY", "N8N_WEBHOOK_URL_MISSING", "Trusted n8n_webhook_url is required.")
                raise ModelManagerError("Trusted n8n webhook URL is required in strict/LIVE_ONLY mode.")

            policy_requires_approval = bool(
                getattr(policy, "requires_human_approval", False)
                or policy_risk in ("high", "destructive_financial")
            )
            # Caller may request stricter approval, never weaker than server-side policy
            effective_requires_approval = bool(policy_requires_approval or requires_human_approval)
            effective_ttl = approval_ttl_sec if approval_ttl_sec is not None else getattr(policy, "approval_ttl_sec", None)

            async def _dispatch_n8n(**kwargs: Any) -> Dict[str, Any]:
                res = await n8n_bridge._execute_with_retry(
                    action_name=action_name,
                    payload=kwargs,
                    session_id=clean_session,
                    tenant_id=clean_tenant,
                    agent_id=clean_agent,
                )
                if isinstance(res, dict):
                    if (
                        res.get("status") == "unknown_reconciliation_required"
                        or res.get("reconciliation_required") is True
                    ):
                        raise TimeoutError(res.get("error") or "n8n dispatch timed out; reconciliation required.")
                    if str(res.get("status") or "").lower() == "failed":
                        raise ModelManagerError(res.get("error") or "n8n workflow dispatch failed.")
                return res

            try:
                exec_res = await self.execute_tool_call(
                    tenant_id=clean_tenant,
                    tool_call=ToolCall(id=tool_call.id, name=action_name, arguments=args),
                    tool_callable=_dispatch_n8n,
                    requires_human_approval=effective_requires_approval,
                    timeout_sec=timeout_sec,
                    requested_by=requested_by,
                    request_token=request_token,
                    approval_ttl_sec=effective_ttl,
                    session_id=clean_session,
                    agent_id=clean_agent,
                )
                _record_audit(
                    "APPROVAL_REQUIRED" if effective_requires_approval else "ALLOW",
                    exec_res.get("status", "COMMITTED"),
                    risk_level=policy_risk,
                    approval_policy_id=policy_id,
                )
                return exec_res
            except Exception as exc:
                _record_audit(
                    "APPROVAL_REQUIRED" if effective_requires_approval else "ALLOW",
                    f"ERROR:{type(exc).__name__}",
                    risk_level=policy_risk,
                    approval_policy_id=policy_id,
                )
                raise

        # Route MCP tool calls through MCPToolBridge with authoritative AgentConfig allowlist
        raw_enabled = getattr(agent_config, "enabled_tools", None)
        allowed_mcp = set(raw_enabled) if raw_enabled is not None else set()
        if tool_name not in allowed_mcp:
            _record_audit("DENY", "TOOL_NOT_ENABLED", f"Tool '{tool_name}' not in AgentConfig.enabled_tools.")
            return {
                "status": "DENIED",
                "error_code": "TOOL_NOT_ENABLED",
                "message": f"Tool '{tool_name}' is not enabled for agent '{clean_agent}' under tenant '{clean_tenant}'.",
            }
        if mcp_bridge is None:
            _record_audit("DENY", "MCP_BRIDGE_UNCONFIGURED", "MCPToolBridge is not configured.")
            raise ModelManagerError("MCPToolBridge is required to execute authorized MCP tools.")

        # Determine human approval requirement from authoritative manifest if not explicitly provided
        need_approval = bool(requires_human_approval)
        server_ids = getattr(agent_config, "mcp_servers", None) or None
        if not need_approval:
            reg = getattr(mcp_bridge, "registry", None)
            entry = reg.resolve_tool(tenant_id=clean_tenant, tool_name=tool_name, server_ids=server_ids) if reg is not None else None
            manifest = entry.get("manifest", entry) if entry is not None else None
            if manifest is None:
                from src.tools.sample_tools import SAMPLE_TOOL_MANIFESTS
                manifest = SAMPLE_TOOL_MANIFESTS.get(tool_name)
            if manifest and (
                manifest.get("requires_out_of_band_auth")
                or str(manifest.get("risk_level", "")).lower() in ("high", "destructive_financial")
            ):
                if not (user_confirmed and out_of_band_verified):
                    need_approval = True

        async def _dispatch_mcp(**kwargs: Any) -> Dict[str, Any]:
            return await mcp_bridge.execute_tool(
                tool_name=tool_name,
                arguments=kwargs,
                tenant_id=clean_tenant,
                agent_id=clean_agent,
                user_confirmed=user_confirmed,
                out_of_band_verified=out_of_band_verified,
                server_ids=server_ids,
            )

        try:
            exec_res = await self.execute_tool_call(
                tenant_id=clean_tenant,
                tool_call=tool_call,
                tool_callable=_dispatch_mcp,
                requires_human_approval=need_approval,
                timeout_sec=timeout_sec,
                requested_by=requested_by,
                request_token=request_token,
                approval_ttl_sec=approval_ttl_sec,
                session_id=clean_session,
                agent_id=clean_agent,
            )
            _record_audit("ALLOW" if not need_approval else "APPROVAL_REQUIRED", exec_res.get("status", "COMMITTED"))
            return exec_res
        except Exception as exc:
            _record_audit("ALLOW", f"ERROR:{type(exc).__name__}")
            raise

    async def execute_approved_tool_execution(
        self,
        *,
        tenant_id: str,
        tool_execution_id: str,
        continuation_requested_by: str,
        mcp_bridge: Optional[Any] = None,
        n8n_bridge: Optional[Any] = None,
        timeout_sec: float = 30.0,
        strict_mode: bool = False,
    ) -> Dict[str, Any]:
        """
        Safely continues an approved PENDING tool execution using only server-stored
        encrypted arguments, revalidating session ownership, agent config, and current
        MCP/n8n policies before claiming the execution with start_tool_execution_fenced.
        """
        clean_tenant = (tenant_id or "").strip()
        clean_exec_id = (tool_execution_id or "").strip()
        clean_actor = (continuation_requested_by or "").strip()
        effective_strict = bool(strict_mode or self.execution_mode == ExecutionMode.LIVE_ONLY)

        if not self.persistence or not hasattr(self.persistence, "claim_approved_tool_execution"):
            raise ModelManagerError("Persistent PostgresModelRepository is required for approval continuation.")
        if not clean_tenant or not clean_exec_id or not clean_actor:
            raise ModelManagerError("tenant_id, tool_execution_id, and continuation_requested_by are required.")

        def _audit(
            decision: str,
            outcome: str,
            *,
            agent_id: str = "",
            session_id: str = "",
            tool_name: str = "",
            requested_by: Optional[str] = None,
            approved_by: Optional[str] = None,
            detail: Optional[str] = None,
        ) -> None:
            evt = {
                "timestamp": time.time(),
                "tenant_id": clean_tenant,
                "agent_id": agent_id,
                "session_id": session_id,
                "tool_call_id": clean_exec_id,
                "tool_name": tool_name,
                "actor_id": clean_actor,
                "requested_by": requested_by,
                "approved_by": approved_by,
                "continuation_requested_by": clean_actor,
                "authorization_decision": decision,
                "execution_outcome": outcome,
            }
            if detail:
                evt["detail"] = detail
            self.tool_audit_log.append(evt)

        def _authorize_inside_claim_tx(
            ownership: Optional[Dict[str, Any]],
            agent_record: Optional[Dict[str, Any]],
            model_configs: List[Dict[str, Any]],
            prep: Dict[str, Any],
        ) -> Dict[str, Any]:
            t_name = prep["tool_name"]
            s_id = prep["session_id"]
            a_id = prep["agent_id"]
            req_by = prep.get("requested_by")
            app_by = prep.get("approved_by")

            def _tx_audit(decision: str, outcome: str) -> None:
                _audit(
                    decision,
                    outcome,
                    agent_id=a_id,
                    session_id=s_id,
                    tool_name=t_name,
                    requested_by=req_by,
                    approved_by=app_by,
                )

            # Validate locked session ownership & lifecycle
            if ownership is None:
                _tx_audit("DENY", "SESSION_NOT_FOUND")
                raise ModelManagerError(f"Session '{s_id}' not found for tenant '{clean_tenant}'.")
            if str(ownership.get("agent_id") or "") != a_id:
                _tx_audit("DENY", "SESSION_AGENT_MISMATCH")
                raise ModelManagerError(f"Session '{s_id}' is not bound to agent '{a_id}'.")
            if str(ownership.get("lifecycle_state") or "") not in ("RESERVED", "ACTIVE"):
                _tx_audit("DENY", "SESSION_INACTIVE")
                raise ModelManagerError(
                    f"Session '{s_id}' is in state '{ownership.get('lifecycle_state')}' and cannot execute tools."
                )

            # Resolve current authorized agent config from locked control_agents + control_model_configs rows
            from src.core.agent_config import resolve_authorized_agent_config
            agent_config = resolve_authorized_agent_config(
                tenant_id=clean_tenant,
                agent_id=a_id,
                model_repo=self.persistence,
                model_manager=self,
                strict_mode=effective_strict,
                require_voice_certified=False,
                agent_record=agent_record,
                model_configs=model_configs,
            )

            # Revalidate current MCP tool allowlists or n8n workflow policies
            n8n_workflows = set(getattr(agent_config, "n8n_workflows", ()) or ())
            policies_map = getattr(agent_config, "n8n_workflow_policies", None) or {}
            action_name = t_name[4:] if t_name.startswith("n8n:") else t_name
            is_n8n = t_name.startswith("n8n:") or ((action_name in n8n_workflows or action_name in policies_map) and n8n_bridge is not None)

            if is_n8n:
                if effective_strict and not policies_map:
                    _tx_audit("DENY", "N8N_POLICY_MISSING")
                    raise ModelManagerError("Authoritative n8n workflow policy is required in strict/LIVE_ONLY mode.")
                if policies_map:
                    if action_name not in policies_map or (n8n_workflows and action_name not in n8n_workflows):
                        _tx_audit("DENY", "WORKFLOW_NOT_AUTHORIZED")
                        raise ModelManagerError(f"n8n workflow '{action_name}' is not authorized for agent '{a_id}'.")
                    policy = policies_map[action_name]
                    if not getattr(policy, "enabled", True):
                        _tx_audit("DENY", "WORKFLOW_DISABLED")
                        raise ModelManagerError(f"n8n workflow '{action_name}' is disabled for agent '{a_id}'.")
                    if getattr(policy, "tenant_id", None) is not None and policy.tenant_id != clean_tenant:
                        _tx_audit("DENY", "WORKFLOW_TENANT_MISMATCH")
                        raise ModelManagerError(f"n8n workflow '{action_name}' is not owned by tenant '{clean_tenant}'.")
                    if getattr(policy, "agent_id", None) is not None and policy.agent_id != a_id:
                        _tx_audit("DENY", "WORKFLOW_AGENT_MISMATCH")
                        raise ModelManagerError(f"n8n workflow '{action_name}' is not owned by agent '{a_id}'.")
                elif action_name not in n8n_workflows:
                    _tx_audit("DENY", "WORKFLOW_NOT_AUTHORIZED")
                    raise ModelManagerError(f"n8n workflow '{action_name}' is not authorized for agent '{a_id}'.")

                if n8n_bridge is None:
                    _tx_audit("DENY", "N8N_BRIDGE_UNCONFIGURED")
                    raise ModelManagerError("N8NWorkflowBridge is required to dispatch authorized n8n workflows.")
                if effective_strict and getattr(n8n_bridge, "mock_mode", False):
                    _tx_audit("DENY", "N8N_MOCK_PROHIBITED")
                    raise ModelManagerError("N8NWorkflowBridge mock_mode=True is prohibited in strict/LIVE_ONLY mode.")
                configured_url = getattr(agent_config, "n8n_webhook_url", None)
                bridge_url = getattr(n8n_bridge, "webhook_url", None)
                if configured_url and bridge_url != configured_url:
                    _tx_audit("DENY", "N8N_WEBHOOK_URL_MISMATCH")
                    raise ModelManagerError("N8NWorkflowBridge webhook_url does not match AuthorizedAgentConfig.n8n_webhook_url.")
                if effective_strict and not bridge_url:
                    _tx_audit("DENY", "N8N_WEBHOOK_URL_MISSING")
                    raise ModelManagerError("Trusted n8n webhook URL is required in strict/LIVE_ONLY mode.")
                if policies_map:
                    pol_risk = str(getattr(policy, "risk_level", "low")).lower()
                    cur_req_app = bool(
                        getattr(policy, "requires_human_approval", False)
                        or pol_risk in ("high", "destructive_financial")
                    )
                    if cur_req_app and (not prep.get("requires_human_approval") or not app_by):
                        _tx_audit("DENY", "APPROVAL_POLICY_CHANGED")
                        raise ModelManagerError(
                            f"n8n workflow '{action_name}' requires human approval under current policy; continuation denied."
                        )
                return {"is_n8n": True, "action_name": action_name, "server_ids": None}

            raw_enabled = getattr(agent_config, "enabled_tools", None)
            allowed_mcp = set(raw_enabled) if raw_enabled is not None else set()
            if t_name not in allowed_mcp:
                _tx_audit("DENY", "TOOL_NOT_ENABLED")
                raise ModelManagerError(f"Tool '{t_name}' is not enabled for agent '{a_id}'.")
            if mcp_bridge is None:
                _tx_audit("DENY", "MCP_BRIDGE_UNCONFIGURED")
                raise ModelManagerError("MCPToolBridge is required to execute authorized MCP tools.")
            server_ids = getattr(agent_config, "mcp_servers", None) or None
            reg = getattr(mcp_bridge, "registry", None)
            entry = reg.resolve_tool(tenant_id=clean_tenant, tool_name=t_name, server_ids=server_ids) if reg is not None else None
            manifest = entry.get("manifest", entry) if entry is not None else None
            if manifest and (
                manifest.get("requires_out_of_band_auth")
                or str(manifest.get("risk_level", "")).lower() in ("high", "destructive_financial")
            ):
                if not prep.get("requires_human_approval") or not app_by:
                    _tx_audit("DENY", "APPROVAL_POLICY_CHANGED")
                    raise ModelManagerError(
                        f"MCP tool '{t_name}' requires human approval under current policy; continuation denied."
                    )
            return {"is_n8n": False, "action_name": t_name, "server_ids": server_ids}

        # 1-9. Single atomic PostgreSQL transaction: lock tool_execution -> session -> agent,
        # decrypt & verify args, revalidate authorization, and commit EXECUTING + execution_nonce
        claim = self.persistence.claim_approved_tool_execution(
            tenant_id=clean_tenant,
            tool_execution_id=clean_exec_id,
            continuation_requested_by=clean_actor,
            authorize_fn=_authorize_inside_claim_tx,
        )
        tool_name = claim["tool_name"]
        args = claim["arguments"]
        session_id = claim["session_id"]
        agent_id = claim["agent_id"]
        requested_by = claim.get("requested_by")
        approved_by = claim.get("approved_by")
        was_human_approved = bool(claim.get("requires_human_approval"))
        attempt_nonce = claim["execution_nonce"]
        auth_meta = claim["authorized"]

        if auth_meta["is_n8n"]:
            action_name = auth_meta["action_name"]

            async def _dispatch() -> Dict[str, Any]:
                res = await n8n_bridge._execute_with_retry(
                    action_name=action_name,
                    payload=args,
                    session_id=session_id,
                    tenant_id=clean_tenant,
                    agent_id=agent_id,
                    idempotency_key=f"n8n-{clean_exec_id}",
                )
                if isinstance(res, dict):
                    if (
                        res.get("status") == "unknown_reconciliation_required"
                        or res.get("reconciliation_required") is True
                    ):
                        raise TimeoutError(res.get("error") or "n8n dispatch timed out; reconciliation required.")
                    if str(res.get("status") or "").lower() == "failed":
                        raise ModelManagerError(res.get("error") or "n8n workflow dispatch failed.")
                return res
        else:
            server_ids = auth_meta["server_ids"]

            async def _dispatch() -> Dict[str, Any]:
                return await mcp_bridge.execute_tool(
                    tool_name=tool_name,
                    arguments=args,
                    tenant_id=clean_tenant,
                    agent_id=agent_id,
                    user_confirmed=was_human_approved,
                    out_of_band_verified=was_human_approved,
                    server_ids=server_ids,
                )

        # 10-13. Dispatch verified stored arguments OUTSIDE any database transaction and persist outcome with fencing nonce
        try:
            raw_res = await asyncio.wait_for(_dispatch(), timeout=timeout_sec)
            if isinstance(raw_res, dict):
                if (
                    raw_res.get("status") == "unknown_reconciliation_required"
                    or raw_res.get("reconciliation_required") is True
                    or raw_res.get("error_code") == "EXECUTION_TIMEOUT"
                ):
                    raise TimeoutError(raw_res.get("error") or raw_res.get("message") or "Tool dispatch outcome unknown; reconciliation required.")
                if str(raw_res.get("status") or "").lower() in ("failed", "error", "blocked"):
                    raise ModelManagerError(raw_res.get("error") or raw_res.get("message") or "Tool dispatch failed.")
            payload = {"result": raw_res} if not isinstance(raw_res, dict) else raw_res
        except (asyncio.CancelledError, asyncio.TimeoutError, TimeoutError) as exc:
            err_msg = f"Ambiguous timeout/cancellation during approved continuation: {type(exc).__name__}"
            try:
                self.persistence.fail_tool_execution(
                    clean_tenant,
                    clean_exec_id,
                    err_msg,
                    is_ambiguous=True,
                    expected_nonce=attempt_nonce,
                )
            except Exception:
                pass
            _audit("ALLOW", "UNKNOWN", agent_id=agent_id, session_id=session_id, tool_name=tool_name, requested_by=requested_by, approved_by=approved_by)
            if isinstance(exc, asyncio.CancelledError):
                raise
            return {
                "status": "UNKNOWN",
                "reconciliation_required": True,
                "tool_execution_id": clean_exec_id,
                "tool_name": tool_name,
                "message": "Execution outcome is UNKNOWN; reconciliation required before retrying.",
                "requested_by": requested_by,
                "approved_by": approved_by,
                "continuation_requested_by": clean_actor,
            }
        except Exception as exc:
            err_msg = f"Tool continuation failed ({type(exc).__name__})"
            try:
                self.persistence.fail_tool_execution(
                    clean_tenant,
                    clean_exec_id,
                    err_msg,
                    is_ambiguous=False,
                    expected_nonce=attempt_nonce,
                )
            except Exception:
                pass
            _audit("ALLOW", f"FAILED:{type(exc).__name__}", agent_id=agent_id, session_id=session_id, tool_name=tool_name, requested_by=requested_by, approved_by=approved_by)
            return {
                "status": "FAILED",
                "tool_execution_id": clean_exec_id,
                "tool_name": tool_name,
                "error_code": type(exc).__name__,
                "message": err_msg,
                "requested_by": requested_by,
                "approved_by": approved_by,
                "continuation_requested_by": clean_actor,
            }

        try:
            self.persistence.commit_tool_execution(
                clean_tenant,
                clean_exec_id,
                payload,
                expected_nonce=attempt_nonce,
            )
            _audit("ALLOW", "COMMITTED", agent_id=agent_id, session_id=session_id, tool_name=tool_name, requested_by=requested_by, approved_by=approved_by)
            return {
                "status": "COMMITTED",
                "tool_execution_id": clean_exec_id,
                "tool_name": tool_name,
                "result": payload,
                "requested_by": requested_by,
                "approved_by": approved_by,
                "continuation_requested_by": clean_actor,
            }
        except Exception as commit_exc:
            err_msg = f"External dispatch succeeded but durable commit failed ({type(commit_exc).__name__}); reconciliation required."
            try:
                self.persistence.fail_tool_execution(
                    clean_tenant,
                    clean_exec_id,
                    err_msg,
                    is_ambiguous=True,
                    expected_nonce=attempt_nonce,
                )
            except Exception:
                pass
            _audit("ALLOW", "UNKNOWN_COMMIT_FAILURE", agent_id=agent_id, session_id=session_id, tool_name=tool_name, requested_by=requested_by, approved_by=approved_by)
            return {
                "status": "UNKNOWN",
                "reconciliation_required": True,
                "tool_execution_id": clean_exec_id,
                "tool_name": tool_name,
                "message": "External execution completed but durable commit failed; reconciliation required before retrying.",
                "requested_by": requested_by,
                "approved_by": approved_by,
                "continuation_requested_by": clean_actor,
            }

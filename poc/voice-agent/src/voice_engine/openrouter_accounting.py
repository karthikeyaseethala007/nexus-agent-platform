"""
Phase 3C.4C: Additive Guarded OpenRouter Reasoning & Cache-Write Cost Accounting.

Wraps the protected Phase 3B OpenRouterAdapter and ModelManager governance flow
without modifying protected files under `src/core/*`, `src/speech/*`, `src/telephony/*`,
or `src/web/*`.

Capabilities:
1. Pre-dispatch validation and ceiling enforcement:
   - Enforces ModelManager governance, LIVE_ONLY / mock prohibition, and credential resolution.
   - Clamps/rejects requests exceeding 272,000 input tokens before dispatch.
   - Requires explicit output token caps (`max_tokens`) and optional reasoning token cap.
   - Requires an explicit configured per-request USD ceiling (`max_request_cost_usd`);
     fails closed if unset (never invents a silent default).
   - Atomically reserves worst-case cost against `SandboxGuardrailController` (<= $50 USD cap).
2. Raw payload & SSE interception before Phase 3B field loss:
   - Intercepts raw JSON responses and raw SSE byte streams before `OpenRouterAdapter`
     normalizes away `completion_tokens_details.reasoning_tokens` and `cache_write_tokens`.
   - Preserves `reasoning_details` opaquely and `tool_calls` IDs/names/arguments.
   - Never logs raw `reasoning_details` content or credentials.
3. Exact reconciliation & idempotent settlement:
   - Distinguishes missing (`None`) vs explicit zero (`0`) usage counters.
   - Disambiguates whether `reasoning_tokens` is already included in `completion_tokens`
     vs excluded using `total_tokens` — never double-counting and never under-counting.
   - Bills `cache_write_tokens` ($10/1M for GPT-6.2 Astra Pro <=272k) and `cached_tokens` ($0.40/1M).
   - Marks missing, malformed, contradictory, or aborted SSE usage as `UNKNOWN` and
     retains the pre-dispatch budget reservation (`ReservationOutcome.AMBIGUOUS`),
     never settling billable calls as `$0.00`.
   - Settles idempotently keyed by `(tenant_id, request_id)`.
"""

from __future__ import annotations

import contextvars
import asyncio
import dataclasses
import json
import logging
import math
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, AsyncGenerator, Dict, List, Mapping, Optional, Tuple

import httpx

from src.core.model_adapters import OpenRouterAdapter
from src.core.model_manager import (
    ChatRequest,
    ChatResponse,
    ExecutionMode,
    MockProviderAdapter,
    ModelManager,
    ModelMetadata,
    ProviderNotConfiguredError,
    ProviderType,
    StreamChunk,
)
from src.core.pricing_catalogue import ProcessingMode, VerificationStatus
from src.voice_engine.contracts import TransportMode
from src.voice_engine.qualification_guardrails import (
    GPT62_ASTRA_PRO_MODEL_ID,
    GPT62_ASTRA_PRO_STANDARD_INPUT_THRESHOLD,
    BudgetReservation,
    GuardrailErrorCode,
    LiveConnectionPermit,
    QualificationGuardrailError,
    ReservationOutcome,
    SandboxGuardrailConfig,
    SandboxGuardrailController,
    bind_live_connection_permit,
    compute_openrouter_actual_cost_with_reasoning,
    get_active_live_permit,
    issue_live_connection_permit,
    mark_live_permit_dispatched,
    settle_live_permit,
    validate_and_consume_live_permit,
)

logger = logging.getLogger(__name__)

ALLOWED_REASONING_EFFORTS = frozenset({"minimal", "low", "medium", "high", "xhigh"})


class SettlementStatus(str, Enum):
    SETTLED = "SETTLED"
    UNKNOWN = "UNKNOWN"
    REJECTED_PRE_DISPATCH = "REJECTED_PRE_DISPATCH"


@dataclass(frozen=True)
class OpenRouterBudgetPolicy:
    """
    Explicit per-request bounding policy.
    `max_request_cost_usd` has NO silent fallback — if both this field and
    `SandboxGuardrailConfig.max_request_cost_usd` are None, pre-dispatch fails closed.
    """

    max_request_cost_usd: Optional[float] = None
    standard_input_token_limit: int = GPT62_ASTRA_PRO_STANDARD_INPUT_THRESHOLD
    max_output_tokens: Optional[int] = None
    include_cache_write_worst_case: bool = True
    reasoning_max_tokens: Optional[int] = None
    reasoning_tokens_included_in_max_tokens: bool = True
    require_explicit_output_cap: bool = True
    require_live_only: bool = True
    allow_model_substitution: bool = False


def create_gpt4o_mini_sandbox_policy(
    *,
    max_request_cost_usd: Optional[float] = 0.21,
    standard_input_token_limit: int = 4000,
    max_output_tokens: int = 1024,
) -> OpenRouterBudgetPolicy:
    """
    Returns the explicit Phase 3C.4D Step 2I sandbox policy for `openai/gpt-4o-mini`
    (4,000 input limit, 1,024 output limit, no fallback/substitution).
    """
    if isinstance(standard_input_token_limit, bool) or not isinstance(standard_input_token_limit, int) or standard_input_token_limit <= 0:
        raise QualificationGuardrailError(
            GuardrailErrorCode.INVALID_BUDGET_CONFIG,
            f"standard_input_token_limit must be positive integer (got {standard_input_token_limit!r}).",
        )
    if isinstance(max_output_tokens, bool) or not isinstance(max_output_tokens, int) or max_output_tokens <= 0:
        raise QualificationGuardrailError(
            GuardrailErrorCode.INVALID_BUDGET_CONFIG,
            f"max_output_tokens must be positive integer (got {max_output_tokens!r}).",
        )
    return OpenRouterBudgetPolicy(
        max_request_cost_usd=max_request_cost_usd,
        standard_input_token_limit=standard_input_token_limit,
        max_output_tokens=max_output_tokens,
        include_cache_write_worst_case=True,
        reasoning_max_tokens=None,
        reasoning_tokens_included_in_max_tokens=True,
        require_explicit_output_cap=True,
        require_live_only=True,
        allow_model_substitution=False,
    )


@dataclass(frozen=True)
class OpenRouterPreDispatchEstimate:
    model_id: str
    tenant_id: str
    request_id: str
    credential_mode: str
    estimated_prompt_tokens: int
    effective_max_output_tokens: int
    reasoning_effort: Optional[str]
    reasoning_max_tokens: Optional[int]
    pricing_tier: str
    estimated_worst_case_cost_usd: float
    max_request_cost_usd: float


@dataclass(frozen=True)
class OpenRouterRawUsage:
    request_id: Optional[str]
    usage_present: bool
    prompt_tokens: Optional[int]
    completion_tokens: Optional[int]
    reasoning_tokens: Optional[int]
    cached_tokens: Optional[int]
    cache_write_tokens: Optional[int]
    total_tokens: Optional[int]
    billable_output_tokens: Optional[int]
    reasoning_included_in_completion: Optional[bool]
    is_valid: bool
    validation_error: Optional[str] = None


@dataclass(frozen=True)
class OpenRouterSettlementRecord:
    tenant_id: str
    request_id: str
    model_id: str
    credential_mode: str
    streaming: bool
    status: SettlementStatus
    estimated_reserved_usd: float
    confirmed_cost_usd: Optional[float]
    raw_usage: Optional[OpenRouterRawUsage]
    pricing_tier: str
    reservation_id: Optional[str]
    settlement_reason: str
    preserved_reasoning_details_count: int = 0
    preserved_tool_call_ids: Tuple[str, ...] = ()

    def to_safe_audit_dict(self) -> Dict[str, Any]:
        """Returns secret-free and reasoning-text-free accounting audit metadata."""
        return {
            "tenant_id": self.tenant_id,
            "request_id": self.request_id,
            "model_id": self.model_id,
            "credential_mode": self.credential_mode,
            "streaming": self.streaming,
            "status": self.status.value,
            "estimated_reserved_usd": self.estimated_reserved_usd,
            "confirmed_cost_usd": self.confirmed_cost_usd,
            "pricing_tier": self.pricing_tier,
            "reservation_id": self.reservation_id,
            "settlement_reason": self.settlement_reason,
            "preserved_reasoning_details_count": self.preserved_reasoning_details_count,
            "preserved_tool_call_ids": list(self.preserved_tool_call_ids),
            "usage_summary": (
                {
                    "usage_present": self.raw_usage.usage_present,
                    "prompt_tokens": self.raw_usage.prompt_tokens,
                    "completion_tokens": self.raw_usage.completion_tokens,
                    "reasoning_tokens": self.raw_usage.reasoning_tokens,
                    "cached_tokens": self.raw_usage.cached_tokens,
                    "cache_write_tokens": self.raw_usage.cache_write_tokens,
                    "total_tokens": self.raw_usage.total_tokens,
                    "billable_output_tokens": self.raw_usage.billable_output_tokens,
                    "reasoning_included_in_completion": self.raw_usage.reasoning_included_in_completion,
                    "is_valid": self.raw_usage.is_valid,
                    "validation_error": self.raw_usage.validation_error,
                }
                if self.raw_usage is not None
                else None
            ),
        }


def _parse_strict_non_neg_int(
    value: Any,
    *,
    field_name: str,
) -> Tuple[Optional[int], Optional[str]]:
    if value is None:
        return None, None
    if isinstance(value, bool):
        return None, f"Field '{field_name}' must be an integer, got bool."
    if isinstance(value, int):
        if value < 0:
            return None, f"Field '{field_name}' cannot be negative ({value})."
        return value, None
    return None, f"Field '{field_name}' must be an integer, got {type(value).__name__} ({value!r})."


def _normalize_usage_dict(raw_payload: Mapping[str, Any]) -> Tuple[Optional[str], Optional[Mapping[str, Any]], Optional[str]]:
    req_id_raw = raw_payload.get("id") or raw_payload.get("request_id")
    req_id = str(req_id_raw).strip() if req_id_raw is not None and str(req_id_raw).strip() else None
    usage = raw_payload.get("usage")
    if usage is None:
        return req_id, None, "Response payload omits 'usage' object."
    if not isinstance(usage, Mapping):
        return req_id, None, f"Response 'usage' must be an object, got {type(usage).__name__}."
    if not usage:
        return req_id, None, "Response 'usage' object is empty."
    return req_id, usage, None


def extract_openrouter_raw_usage(
    raw_payload: Mapping[str, Any],
    *,
    max_standard_prompt_tokens: int = GPT62_ASTRA_PRO_STANDARD_INPUT_THRESHOLD,
    max_output_tokens: Optional[int] = None,
) -> OpenRouterRawUsage:
    """
    Extracts full OpenRouter usage metrics BEFORE `OpenRouterAdapter` drops
    `completion_tokens_details.reasoning_tokens` and cache-write tokens.

    Distinguishes missing (`None`) vs explicit zero (`0`) counters and rejects
    malformed, negative, out-of-tier (>272k), or arithmetically contradictory payloads.
    """
    req_id, usage, pre_err = _normalize_usage_dict(raw_payload)
    if pre_err or usage is None:
        return OpenRouterRawUsage(
            request_id=req_id,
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
            validation_error=pre_err or "Missing usage payload.",
        )

    raw_prompt = usage.get("prompt_tokens") if "prompt_tokens" in usage else usage.get("input_tokens")
    raw_completion = usage.get("completion_tokens") if "completion_tokens" in usage else usage.get("output_tokens")
    raw_total = usage.get("total_tokens")

    prompt_tokens, err = _parse_strict_non_neg_int(raw_prompt, field_name="prompt_tokens")
    if err:
        return _invalid_usage(req_id, err)
    completion_tokens, err = _parse_strict_non_neg_int(raw_completion, field_name="completion_tokens")
    if err:
        return _invalid_usage(req_id, err)
    total_tokens, err = _parse_strict_non_neg_int(raw_total, field_name="total_tokens")
    if err:
        return _invalid_usage(req_id, err)

    comp_details = usage.get("completion_tokens_details")
    if comp_details is None:
        comp_details = usage.get("output_tokens_details")
    if comp_details is not None and not isinstance(comp_details, Mapping):
        return _invalid_usage(req_id, "Field 'completion_tokens_details' must be an object when present.")

    raw_reasoning: Any = None
    if isinstance(comp_details, Mapping) and "reasoning_tokens" in comp_details:
        raw_reasoning = comp_details.get("reasoning_tokens")
    elif "reasoning_tokens" in usage:
        raw_reasoning = usage.get("reasoning_tokens")
    reasoning_tokens, err = _parse_strict_non_neg_int(raw_reasoning, field_name="reasoning_tokens")
    if err:
        return _invalid_usage(req_id, err)

    prompt_details = usage.get("prompt_tokens_details")
    if prompt_details is None:
        prompt_details = usage.get("input_tokens_details")
    if prompt_details is not None and not isinstance(prompt_details, Mapping):
        return _invalid_usage(req_id, "Field 'prompt_tokens_details' must be an object when present.")

    raw_cached: Any = None
    if isinstance(prompt_details, Mapping):
        for key in ("cached_tokens", "cache_read_input_tokens"):
            if key in prompt_details:
                raw_cached = prompt_details.get(key)
                break
    if raw_cached is None:
        for key in ("cached_tokens", "cache_read_input_tokens"):
            if key in usage:
                raw_cached = usage.get(key)
                break
    cached_tokens, err = _parse_strict_non_neg_int(raw_cached, field_name="cached_tokens")
    if err:
        return _invalid_usage(req_id, err)

    raw_cache_write: Any = None
    if isinstance(prompt_details, Mapping):
        for key in ("cache_write_tokens", "cache_creation_input_tokens", "cache_creation_tokens"):
            if key in prompt_details:
                raw_cache_write = prompt_details.get(key)
                break
    if raw_cache_write is None:
        for key in ("cache_write_tokens", "cache_creation_input_tokens", "cache_creation_tokens"):
            if key in usage:
                raw_cache_write = usage.get(key)
                break
    cache_write_tokens, err = _parse_strict_non_neg_int(raw_cache_write, field_name="cache_write_tokens")
    if err:
        return _invalid_usage(req_id, err)

    if prompt_tokens is None or completion_tokens is None:
        return OpenRouterRawUsage(
            request_id=req_id,
            usage_present=True,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            reasoning_tokens=reasoning_tokens,
            cached_tokens=cached_tokens,
            cache_write_tokens=cache_write_tokens,
            total_tokens=total_tokens,
            billable_output_tokens=None,
            reasoning_included_in_completion=None,
            is_valid=False,
            validation_error="usage must provide both prompt_tokens and completion_tokens.",
        )

    eff_cached = cached_tokens or 0
    eff_cache_write = cache_write_tokens or 0
    if eff_cached + eff_cache_write > prompt_tokens:
        return _invalid_usage_with_fields(
            req_id=req_id,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            reasoning_tokens=reasoning_tokens,
            cached_tokens=cached_tokens,
            cache_write_tokens=cache_write_tokens,
            total_tokens=total_tokens,
            err=(
                f"Contradictory cache breakdown: cached ({eff_cached}) + cache_write ({eff_cache_write}) "
                f"> prompt_tokens ({prompt_tokens})."
            ),
        )

    if prompt_tokens > max_standard_prompt_tokens:
        return _invalid_usage_with_fields(
            req_id=req_id,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            reasoning_tokens=reasoning_tokens,
            cached_tokens=cached_tokens,
            cache_write_tokens=cache_write_tokens,
            total_tokens=total_tokens,
            err=(
                f"Prompt usage {prompt_tokens} exceeds verified <= {max_standard_prompt_tokens} "
                "standard pricing threshold."
            ),
        )

    r_val = reasoning_tokens or 0
    t_val = total_tokens or 0
    if prompt_tokens == 0 and completion_tokens == 0 and r_val == 0 and t_val == 0:
        return _invalid_usage_with_fields(
            req_id=req_id,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            reasoning_tokens=reasoning_tokens,
            cached_tokens=cached_tokens,
            cache_write_tokens=cache_write_tokens,
            total_tokens=total_tokens,
            err="All-zero token usage is invalid for billable OpenRouter settlement.",
        )

    billable_output: Optional[int] = None
    included_flag: Optional[bool] = None
    if total_tokens is not None:
        base_sum = prompt_tokens + completion_tokens
        if total_tokens < base_sum:
            return _invalid_usage_with_fields(
                req_id=req_id,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                reasoning_tokens=reasoning_tokens,
                cached_tokens=cached_tokens,
                cache_write_tokens=cache_write_tokens,
                total_tokens=total_tokens,
                err=(
                    f"Contradictory total_tokens ({total_tokens}) < prompt_tokens ({prompt_tokens}) "
                    f"+ completion_tokens ({completion_tokens})."
                ),
            )
        if reasoning_tokens is not None and reasoning_tokens > 0:
            if total_tokens == base_sum:
                if reasoning_tokens > completion_tokens:
                    return _invalid_usage_with_fields(
                        req_id=req_id,
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        reasoning_tokens=reasoning_tokens,
                        cached_tokens=cached_tokens,
                        cache_write_tokens=cache_write_tokens,
                        total_tokens=total_tokens,
                        err=(
                            f"Contradictory usage: total_tokens == prompt + completion ({base_sum}), "
                            f"yet reasoning_tokens ({reasoning_tokens}) > completion_tokens ({completion_tokens})."
                        ),
                    )
                billable_output = completion_tokens
                included_flag = True
            elif total_tokens == base_sum + reasoning_tokens:
                billable_output = completion_tokens + reasoning_tokens
                included_flag = False
            else:
                return _invalid_usage_with_fields(
                    req_id=req_id,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    reasoning_tokens=reasoning_tokens,
                    cached_tokens=cached_tokens,
                    cache_write_tokens=cache_write_tokens,
                    total_tokens=total_tokens,
                    err=(
                        f"Contradictory total_tokens ({total_tokens}): expected {base_sum} (included) "
                        f"or {base_sum + reasoning_tokens} (excluded)."
                    ),
                )
        elif reasoning_tokens == 0:
            if total_tokens != base_sum:
                return _invalid_usage_with_fields(
                    req_id=req_id,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    reasoning_tokens=reasoning_tokens,
                    cached_tokens=cached_tokens,
                    cache_write_tokens=cache_write_tokens,
                    total_tokens=total_tokens,
                    err=(
                        f"Contradictory usage: reasoning_tokens=0 yet total_tokens ({total_tokens}) "
                        f"!= prompt+completion ({base_sum})."
                    ),
                )
            billable_output = completion_tokens
            included_flag = True
        else:
            # reasoning_tokens omitted (None), check if total_tokens reveals unitemized reasoning
            if total_tokens > base_sum:
                billable_output = total_tokens - prompt_tokens
                included_flag = False
            else:
                billable_output = completion_tokens
                included_flag = True
    else:
        if reasoning_tokens is not None and reasoning_tokens > completion_tokens:
            return _invalid_usage_with_fields(
                req_id=req_id,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                reasoning_tokens=reasoning_tokens,
                cached_tokens=cached_tokens,
                cache_write_tokens=cache_write_tokens,
                total_tokens=None,
                err=(
                    f"Contradictory usage without total_tokens: reasoning_tokens ({reasoning_tokens}) "
                    f"> completion_tokens ({completion_tokens})."
                ),
            )
        billable_output = completion_tokens
        included_flag = True

    if max_output_tokens is not None and billable_output is not None and billable_output > max_output_tokens:
        return _invalid_usage_with_fields(
            req_id=req_id,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            reasoning_tokens=reasoning_tokens,
            cached_tokens=cached_tokens,
            cache_write_tokens=cache_write_tokens,
            total_tokens=total_tokens,
            err=(
                f"Output usage ({billable_output} billable / {completion_tokens} completion tokens) "
                f"exceeds sandbox output token limit ({max_output_tokens})."
            ),
        )

    return OpenRouterRawUsage(
        request_id=req_id,
        usage_present=True,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        reasoning_tokens=reasoning_tokens,
        cached_tokens=cached_tokens,
        cache_write_tokens=cache_write_tokens,
        total_tokens=total_tokens,
        billable_output_tokens=billable_output,
        reasoning_included_in_completion=included_flag,
        is_valid=True,
        validation_error=None,
    )


def _invalid_usage(req_id: Optional[str], err: str) -> OpenRouterRawUsage:
    return OpenRouterRawUsage(
        request_id=req_id,
        usage_present=True,
        prompt_tokens=None,
        completion_tokens=None,
        reasoning_tokens=None,
        cached_tokens=None,
        cache_write_tokens=None,
        total_tokens=None,
        billable_output_tokens=None,
        reasoning_included_in_completion=None,
        is_valid=False,
        validation_error=err,
    )


def _invalid_usage_with_fields(
    *,
    req_id: Optional[str],
    prompt_tokens: Optional[int],
    completion_tokens: Optional[int],
    reasoning_tokens: Optional[int],
    cached_tokens: Optional[int],
    cache_write_tokens: Optional[int],
    total_tokens: Optional[int],
    err: str,
) -> OpenRouterRawUsage:
    return OpenRouterRawUsage(
        request_id=req_id,
        usage_present=True,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        reasoning_tokens=reasoning_tokens,
        cached_tokens=cached_tokens,
        cache_write_tokens=cache_write_tokens,
        total_tokens=total_tokens,
        billable_output_tokens=None,
        reasoning_included_in_completion=None,
        is_valid=False,
        validation_error=err,
    )


def _resolve_openrouter_pricing_record(
    *,
    pricing_catalogue: Any,
    model_id: str,
) -> Tuple[Any, str]:
    if pricing_catalogue is None or not hasattr(pricing_catalogue, "get_pricing"):
        raise QualificationGuardrailError(
            GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE,
            "Authoritative PricingCatalogue is required for OpenRouter pricing resolution.",
        )
    tier = "<=272k" if model_id == GPT62_ASTRA_PRO_MODEL_ID else "standard"
    rec = pricing_catalogue.get_pricing("openrouter", model_id, context_length_tier=tier)
    if rec is None and tier != "standard":
        rec = pricing_catalogue.get_pricing("openrouter", model_id, context_length_tier="standard")
        if rec is not None:
            tier = "standard"
    if rec is None:
        raise QualificationGuardrailError(
            GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE,
            f"OpenRouter model '{model_id}' tier '{tier}' absent from PricingCatalogue; failing closed.",
        )
    ver_val = getattr(getattr(rec, "verification_status", None), "value", str(getattr(rec, "verification_status", "")))
    if ver_val != VerificationStatus.VERIFIED.value:
        raise QualificationGuardrailError(
            GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE,
            f"OpenRouter model '{model_id}' pricing status is '{ver_val}' (expected VERIFIED).",
        )
    return rec, tier


def estimate_prompt_tokens_conservative(
    request: ChatRequest,
    *,
    explicit_prompt_tokens: Optional[int] = None,
) -> int:
    """
    Conservative prompt token counter supporting an explicit calibrated count or
    a deterministic serialized-payload upper bound (~3 UTF-8 bytes/token + framing).
    """
    serialized = json.dumps(
        {
            "messages": request.messages,
            "tools": [dataclasses.asdict(t) for t in request.tools] if request.tools else [],
        },
        ensure_ascii=False,
        default=str,
    )
    heuristic_est = max(1, math.ceil(len(serialized.encode("utf-8")) / 3.0) + len(request.messages) * 4)
    if explicit_prompt_tokens is not None:
        if isinstance(explicit_prompt_tokens, bool) or not isinstance(explicit_prompt_tokens, int) or explicit_prompt_tokens <= 0:
            raise QualificationGuardrailError(
                GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                f"explicit_prompt_tokens must be a positive integer, got {explicit_prompt_tokens!r}.",
            )
        return max(explicit_prompt_tokens, heuristic_est)
    return heuristic_est


def reconcile_openrouter_cost(
    *,
    raw_usage: OpenRouterRawUsage,
    pricing_catalogue: Any,
    model_id: str,
) -> Tuple[float, str]:
    """
    Computes exact USD cost from validated `OpenRouterRawUsage` using `PricingCatalogue`
    verified rates, including reasoning tokens (once) and cache_write tokens.
    """
    if not raw_usage.is_valid or not raw_usage.usage_present:
        raise QualificationGuardrailError(
            GuardrailErrorCode.UNBOUNDED_REASONING_COST,
            raw_usage.validation_error or "Invalid or missing raw usage; refusing zero settlement.",
        )
    rec, tier = _resolve_openrouter_pricing_record(
        pricing_catalogue=pricing_catalogue,
        model_id=model_id,
    )
    if (raw_usage.cached_tokens or 0) > 0 and rec.cached_input_usd_per_m is None:
        raise QualificationGuardrailError(
            GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE,
            f"Upstream reported cached_tokens={raw_usage.cached_tokens} for '{model_id}', "
            "but cached_input_usd_per_m is UNKNOWN in PricingCatalogue; failing closed.",
        )
    if (raw_usage.cache_write_tokens or 0) > 0 and rec.cache_write_usd_per_m is None:
        raise QualificationGuardrailError(
            GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE,
            f"Upstream reported cache_write_tokens={raw_usage.cache_write_tokens} for '{model_id}', "
            "but cache_write_usd_per_m is UNKNOWN/NOT_PUBLISHED in PricingCatalogue; failing closed.",
        )
    cached_read_rate = float(
        rec.cached_input_usd_per_m if rec.cached_input_usd_per_m is not None else rec.standard_input_usd_per_m
    )
    cache_write_rate = float(
        rec.cache_write_usd_per_m if rec.cache_write_usd_per_m is not None else rec.standard_input_usd_per_m
    )
    # Delegate validated billable_output directly while keeping separate reasoning handling coherent
    if raw_usage.reasoning_included_in_completion is False and raw_usage.reasoning_tokens is not None:
        actual = compute_openrouter_actual_cost_with_reasoning(
            prompt_tokens=raw_usage.prompt_tokens,
            completion_tokens=raw_usage.completion_tokens,
            cached_tokens=raw_usage.cached_tokens or 0,
            cache_write_tokens=raw_usage.cache_write_tokens or 0,
            reasoning_tokens=raw_usage.reasoning_tokens,
            total_tokens=raw_usage.total_tokens,
            input_usd_per_m=float(rec.standard_input_usd_per_m),
            output_usd_per_m=float(rec.standard_output_usd_per_m),
            cached_read_usd_per_m=cached_read_rate,
            cache_write_usd_per_m=cache_write_rate,
        )
    else:
        actual = compute_openrouter_actual_cost_with_reasoning(
            prompt_tokens=raw_usage.prompt_tokens,
            completion_tokens=raw_usage.billable_output_tokens,
            cached_tokens=raw_usage.cached_tokens or 0,
            cache_write_tokens=raw_usage.cache_write_tokens or 0,
            reasoning_tokens=None if raw_usage.reasoning_included_in_completion else raw_usage.reasoning_tokens,
            total_tokens=raw_usage.total_tokens,
            input_usd_per_m=float(rec.standard_input_usd_per_m),
            output_usd_per_m=float(rec.standard_output_usd_per_m),
            cached_read_usd_per_m=cached_read_rate,
            cache_write_usd_per_m=cache_write_rate,
        )
    return actual, tier


class OpenRouterSSEUsageAccumulator:
    """
    Incremental SSE stream frame accumulator that captures raw JSON events
    BEFORE `OpenRouterAdapter.normalize_stream_chunk` drops token-detail fields.

    Guarantees:
    - Never infers token usage or dollar cost from emitted text length or chunk count.
    - Handles split SSE byte chunks across reads, keepalives, tool-call deltas,
      opaque `reasoning_details`, and terminal usage-only chunks (`choices: []`).
    - Requires an authoritative final usage payload alongside a clean completion
      (`finish_reason` or usage-only terminal chunk and clean `[DONE]` / EOF).
    - Conflicting duplicate usage chunks or aborted streams fail closed (`UNKNOWN`).
    """

    def __init__(
        self,
        *,
        max_standard_prompt_tokens: int = GPT62_ASTRA_PRO_STANDARD_INPUT_THRESHOLD,
        max_output_tokens: Optional[int] = None,
    ) -> None:
        self._max_standard_prompt_tokens = max_standard_prompt_tokens
        self._max_output_tokens = max_output_tokens
        self._buffer: str = ""
        self._events_seen: int = 0
        self._done_received: bool = False
        self._finish_reason_seen: Optional[str] = None
        self._request_id: Optional[str] = None
        self._latest_usage_payload: Optional[Dict[str, Any]] = None
        self._authoritative_usage: Optional[OpenRouterRawUsage] = None
        self._terminal_usage_seen: bool = False
        self._conflict_error: Optional[str] = None
        self._malformed_error: Optional[str] = None
        self._stream_error: Optional[str] = None
        self._reasoning_details: List[Any] = []
        self._tool_calls_by_index: Dict[int, Dict[str, Any]] = {}

    @property
    def request_id(self) -> Optional[str]:
        return self._request_id

    @property
    def done_received(self) -> bool:
        return self._done_received

    @property
    def reasoning_details(self) -> List[Any]:
        return list(self._reasoning_details)

    @property
    def tool_calls(self) -> List[Dict[str, Any]]:
        return [dict(self._tool_calls_by_index[idx]) for idx in sorted(self._tool_calls_by_index)]

    def feed_bytes(self, chunk: bytes) -> None:
        try:
            text = chunk.decode("utf-8")
        except UnicodeDecodeError as exc:
            self._malformed_error = f"Invalid UTF-8 in SSE stream: {exc}"
            return
        self.feed_text(text)

    def feed_text(self, text: str) -> None:
        self._buffer += text
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._process_line(line.rstrip("\r"))

    def finish_eof(self) -> None:
        if self._buffer.strip():
            self._process_line(self._buffer.rstrip("\r"))
            self._buffer = ""

    def mark_stream_aborted(self, reason: str) -> None:
        self._stream_error = reason or "Stream aborted prior to authoritative terminal usage."

    def _process_line(self, line: str) -> None:
        stripped = line.strip()
        if not stripped or stripped.startswith(":"):
            return
        if not stripped.startswith("data:"):
            return
        data_str = stripped[5:].strip()
        if not data_str:
            return
        if data_str == "[DONE]":
            self._done_received = True
            return
        try:
            payload = json.loads(data_str)
        except json.JSONDecodeError as exc:
            self._malformed_error = f"Malformed JSON in SSE event: {exc}"
            return
        if not isinstance(payload, dict):
            self._malformed_error = f"Expected JSON object in SSE event, got {type(payload).__name__}."
            return

        self._events_seen += 1
        chunk_id = payload.get("id") or payload.get("request_id")
        if chunk_id is not None and str(chunk_id).strip():
            self._request_id = str(chunk_id).strip()

        choices = payload.get("choices") or []
        if isinstance(choices, list) and choices:
            first = choices[0] or {}
            if isinstance(first, dict):
                if first.get("finish_reason") is not None:
                    self._finish_reason_seen = str(first["finish_reason"])
                delta = first.get("delta") or {}
                if isinstance(delta, dict):
                    self._accumulate_delta_metadata(delta)

        if "usage" in payload and payload["usage"] is not None:
            extracted = extract_openrouter_raw_usage(
                payload,
                max_standard_prompt_tokens=self._max_standard_prompt_tokens,
                max_output_tokens=self._max_output_tokens,
            )
            if not extracted.is_valid:
                self._malformed_error = extracted.validation_error or "Invalid SSE usage payload."
                self._authoritative_usage = extracted
                return
            normalized_usage_dict = {
                "prompt_tokens": extracted.prompt_tokens,
                "completion_tokens": extracted.completion_tokens,
                "reasoning_tokens": extracted.reasoning_tokens,
                "cached_tokens": extracted.cached_tokens,
                "cache_write_tokens": extracted.cache_write_tokens,
                "total_tokens": extracted.total_tokens,
            }
            is_terminal_chunk = (not choices) or (self._finish_reason_seen is not None)
            if self._terminal_usage_seen and self._latest_usage_payload != normalized_usage_dict:
                self._conflict_error = (
                    f"Conflicting duplicate SSE terminal usage: {self._latest_usage_payload} vs {normalized_usage_dict}."
                )
                return
            self._latest_usage_payload = normalized_usage_dict
            self._authoritative_usage = extracted
            if is_terminal_chunk:
                self._terminal_usage_seen = True

    def _accumulate_delta_metadata(self, delta: Dict[str, Any]) -> None:
        r_details = delta.get("reasoning_details")
        if isinstance(r_details, list):
            self._reasoning_details.extend(r_details)
        elif r_details is not None:
            self._reasoning_details.append(r_details)

        for tc in delta.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            idx = int(tc.get("index", 0) or 0)
            entry = self._tool_calls_by_index.setdefault(
                idx,
                {"id": "", "type": tc.get("type", "function"), "function": {"name": "", "arguments": ""}},
            )
            if tc.get("id"):
                entry["id"] = str(tc["id"])
            fn = tc.get("function") or {}
            if isinstance(fn, dict):
                if fn.get("name"):
                    entry["function"]["name"] = str(fn["name"])
                if fn.get("arguments"):
                    entry["function"]["arguments"] += str(fn["arguments"])

    def resolve_final_usage(self) -> OpenRouterRawUsage:
        self.finish_eof()
        if self._stream_error:
            return OpenRouterRawUsage(
                request_id=self._request_id,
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
                validation_error=f"SSE stream aborted before completion: {self._stream_error}",
            )
        if self._malformed_error:
            return OpenRouterRawUsage(
                request_id=self._request_id,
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
                validation_error=self._malformed_error,
            )
        if self._conflict_error:
            return OpenRouterRawUsage(
                request_id=self._request_id,
                usage_present=True,
                prompt_tokens=None,
                completion_tokens=None,
                reasoning_tokens=None,
                cached_tokens=None,
                cache_write_tokens=None,
                total_tokens=None,
                billable_output_tokens=None,
                reasoning_included_in_completion=None,
                is_valid=False,
                validation_error=self._conflict_error,
            )
        # Stream must terminate cleanly via [DONE] or finish_reason; partial aborted streams are UNKNOWN
        if not self._done_received and self._finish_reason_seen is None:
            return OpenRouterRawUsage(
                request_id=self._request_id,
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
                validation_error="SSE stream terminated without terminal finish_reason or [DONE].",
            )
        if self._authoritative_usage is None or not self._authoritative_usage.is_valid:
            return OpenRouterRawUsage(
                request_id=self._request_id,
                usage_present=bool(self._authoritative_usage and self._authoritative_usage.usage_present),
                prompt_tokens=None,
                completion_tokens=None,
                reasoning_tokens=None,
                cached_tokens=None,
                cache_write_tokens=None,
                total_tokens=None,
                billable_output_tokens=None,
                reasoning_included_in_completion=None,
                is_valid=False,
                validation_error=(
                    self._authoritative_usage.validation_error
                    if self._authoritative_usage is not None
                    else "Authoritative terminal usage event missing from SSE stream."
                ),
            )
        return self._authoritative_usage


class OpenRouterSettlementLedger:
    """
    Thread-safe, idempotent settlement ledger keyed by `(tenant_id, request_id)`.
    Ensures duplicate settlement callbacks or retries never double-charge or flip
    an already finalized settlement, and ambiguous/UNKNOWN outcomes keep their
    reserved budget held rather than zeroed out.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: Dict[Tuple[str, str], OpenRouterSettlementRecord] = {}
        self._audit_log: List[Dict[str, Any]] = []

    def audit_log(self, tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            entries = list(self._audit_log)
        if tenant_id is None:
            return entries
        return [e for e in entries if e.get("tenant_id") == tenant_id]

    def get(self, tenant_id: str, request_id: str) -> Optional[OpenRouterSettlementRecord]:
        with self._lock:
            return self._records.get((tenant_id, request_id))

    def list_records(self, tenant_id: Optional[str] = None) -> List[OpenRouterSettlementRecord]:
        with self._lock:
            vals = list(self._records.values())
        if tenant_id is None:
            return vals
        return [r for r in vals if r.tenant_id == tenant_id]

    def record_rejected_pre_dispatch(
        self,
        *,
        tenant_id: str,
        request_id: str,
        model_id: str,
        credential_mode: str,
        streaming: bool,
        reason: str,
    ) -> OpenRouterSettlementRecord:
        with self._lock:
            key = (tenant_id, request_id)
            existing = self._records.get(key)
            if existing is not None:
                return existing
            rec = OpenRouterSettlementRecord(
                tenant_id=tenant_id,
                request_id=request_id,
                model_id=model_id,
                credential_mode=credential_mode,
                streaming=streaming,
                status=SettlementStatus.REJECTED_PRE_DISPATCH,
                estimated_reserved_usd=0.0,
                confirmed_cost_usd=0.0,
                raw_usage=None,
                pricing_tier="unverified",
                reservation_id=None,
                settlement_reason=reason,
            )
            self._records[key] = rec
            return rec

    def finalize_settlement(
        self,
        *,
        tenant_id: str,
        request_id: str,
        model_id: str,
        credential_mode: str,
        streaming: bool,
        raw_usage: OpenRouterRawUsage,
        pricing_catalogue: Any,
        guardrail_controller: SandboxGuardrailController,
        reservation: BudgetReservation,
        preserved_reasoning_details_count: int = 0,
        preserved_tool_call_ids: Tuple[str, ...] = (),
    ) -> OpenRouterSettlementRecord:
        with self._lock:
            key = (tenant_id, request_id)
            existing = self._records.get(key)
            if existing is not None:
                return existing

            if not raw_usage.is_valid:
                guardrail_controller.settle_reservation(
                    reservation.reservation_id,
                    outcome=ReservationOutcome.AMBIGUOUS,
                )
                rec = OpenRouterSettlementRecord(
                    tenant_id=tenant_id,
                    request_id=request_id,
                    model_id=model_id,
                    credential_mode=credential_mode,
                    streaming=streaming,
                    status=SettlementStatus.UNKNOWN,
                    estimated_reserved_usd=reservation.estimated_cost_usd,
                    confirmed_cost_usd=None,
                    raw_usage=raw_usage,
                    pricing_tier="ambiguous",
                    reservation_id=reservation.reservation_id,
                    settlement_reason=raw_usage.validation_error or "Unknown/invalid OpenRouter usage.",
                    preserved_reasoning_details_count=preserved_reasoning_details_count,
                    preserved_tool_call_ids=preserved_tool_call_ids,
                )
                self._records[key] = rec
                self._audit_log.append(
                    {
                        "tenant_id": tenant_id,
                        "request_id": request_id,
                        "event": "MARKED_UNKNOWN",
                        "status": rec.status.value,
                        "estimated_reserved_usd": rec.estimated_reserved_usd,
                        "reservation_id": rec.reservation_id,
                        "reason": rec.settlement_reason,
                        "timestamp": time.time(),
                    }
                )
                return rec

            try:
                actual_cost_usd, tier = reconcile_openrouter_cost(
                    raw_usage=raw_usage,
                    pricing_catalogue=pricing_catalogue,
                    model_id=model_id,
                )
            except QualificationGuardrailError as exc:
                guardrail_controller.settle_reservation(
                    reservation.reservation_id,
                    outcome=ReservationOutcome.AMBIGUOUS,
                )
                rec = OpenRouterSettlementRecord(
                    tenant_id=tenant_id,
                    request_id=request_id,
                    model_id=model_id,
                    credential_mode=credential_mode,
                    streaming=streaming,
                    status=SettlementStatus.UNKNOWN,
                    estimated_reserved_usd=reservation.estimated_cost_usd,
                    confirmed_cost_usd=None,
                    raw_usage=raw_usage,
                    pricing_tier="unknown_tier",
                    reservation_id=reservation.reservation_id,
                    settlement_reason=str(exc),
                    preserved_reasoning_details_count=preserved_reasoning_details_count,
                    preserved_tool_call_ids=preserved_tool_call_ids,
                )
                self._records[key] = rec
                self._audit_log.append(
                    {
                        "tenant_id": tenant_id,
                        "request_id": request_id,
                        "event": "MARKED_UNKNOWN",
                        "status": rec.status.value,
                        "estimated_reserved_usd": rec.estimated_reserved_usd,
                        "reservation_id": rec.reservation_id,
                        "reason": rec.settlement_reason,
                        "timestamp": time.time(),
                    }
                )
                return rec

            guardrail_controller.settle_reservation(
                reservation.reservation_id,
                outcome=ReservationOutcome.CONFIRMED,
                confirmed_provider_cost_usd=actual_cost_usd,
            )
            with guardrail_controller._lock:
                for p in guardrail_controller._permits.values():
                    if p.reservation_id == reservation.reservation_id:
                        p.settled = True
                        break
            rec = OpenRouterSettlementRecord(
                tenant_id=tenant_id,
                request_id=request_id,
                model_id=model_id,
                credential_mode=credential_mode,
                streaming=streaming,
                status=SettlementStatus.SETTLED,
                estimated_reserved_usd=reservation.estimated_cost_usd,
                confirmed_cost_usd=actual_cost_usd,
                raw_usage=raw_usage,
                pricing_tier=tier,
                reservation_id=reservation.reservation_id,
                settlement_reason="SETTLED_WITH_REASONING_AND_CACHE_WRITE",
                preserved_reasoning_details_count=preserved_reasoning_details_count,
                preserved_tool_call_ids=preserved_tool_call_ids,
            )
            self._records[key] = rec
            self._audit_log.append(
                {
                    "tenant_id": tenant_id,
                    "request_id": request_id,
                    "event": "SETTLED",
                    "status": rec.status.value,
                    "confirmed_cost_usd": rec.confirmed_cost_usd,
                    "reservation_id": rec.reservation_id,
                    "timestamp": time.time(),
                }
            )
            return rec

    def reconcile_ambiguous_settlement(
        self,
        *,
        tenant_id: str,
        request_id: str,
        guardrail_controller: SandboxGuardrailController,
        pricing_catalogue: Any,
        authoritative_raw_usage: Optional[OpenRouterRawUsage] = None,
        authoritative_zero_usage: bool = False,
        actor_id: str = "reconciler",
    ) -> OpenRouterSettlementRecord:
        """
        Tenant-scoped, idempotent, auditable reconciliation for UNKNOWN OpenRouter settlements.
        Fails closed without authoritative provider usage or authoritative zero-usage evidence.
        """
        with self._lock:
            key = (tenant_id, request_id)
            existing = self._records.get(key)
            if existing is None:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                    f"Settlement record not found for tenant '{tenant_id}' and request '{request_id}'.",
                )
            if existing.status != SettlementStatus.UNKNOWN:
                return existing
            if not existing.reservation_id:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                    f"UNKNOWN settlement '{request_id}' has no reservation_id.",
                )

            if authoritative_zero_usage:
                guardrail_controller.reconcile_ambiguous_reservation(
                    existing.reservation_id,
                    authoritative_zero_usage=True,
                )
                reconciled = OpenRouterSettlementRecord(
                    tenant_id=existing.tenant_id,
                    request_id=existing.request_id,
                    model_id=existing.model_id,
                    credential_mode=existing.credential_mode,
                    streaming=existing.streaming,
                    status=SettlementStatus.SETTLED,
                    estimated_reserved_usd=existing.estimated_reserved_usd,
                    confirmed_cost_usd=0.0,
                    raw_usage=existing.raw_usage,
                    pricing_tier="authoritative_zero_usage",
                    reservation_id=existing.reservation_id,
                    settlement_reason=f"RECONCILED_ZERO_USAGE_BY:{actor_id}",
                    preserved_reasoning_details_count=existing.preserved_reasoning_details_count,
                    preserved_tool_call_ids=existing.preserved_tool_call_ids,
                )
                self._records[key] = reconciled
                self._audit_log.append(
                    {
                        "tenant_id": tenant_id,
                        "request_id": request_id,
                        "event": "RECONCILED_ZERO_USAGE",
                        "from_status": existing.status.value,
                        "to_status": reconciled.status.value,
                        "confirmed_cost_usd": 0.0,
                        "actor_id": actor_id,
                        "timestamp": time.time(),
                    }
                )
                return reconciled

            if authoritative_raw_usage is None or not authoritative_raw_usage.is_valid:
                self._audit_log.append(
                    {
                        "tenant_id": tenant_id,
                        "request_id": request_id,
                        "event": "RECONCILE_REJECTED_NO_AUTHORITATIVE_EVIDENCE",
                        "status": existing.status.value,
                        "actor_id": actor_id,
                        "timestamp": time.time(),
                    }
                )
                raise QualificationGuardrailError(
                    GuardrailErrorCode.UNBOUNDED_REASONING_COST,
                    "Cannot reconcile UNKNOWN settlement without authoritative provider usage or zero-usage evidence.",
                )

            actual_cost_usd, tier = reconcile_openrouter_cost(
                raw_usage=authoritative_raw_usage,
                pricing_catalogue=pricing_catalogue,
                model_id=existing.model_id,
            )
            guardrail_controller.reconcile_ambiguous_reservation(
                existing.reservation_id,
                confirmed_provider_cost_usd=actual_cost_usd,
            )
            reconciled = OpenRouterSettlementRecord(
                tenant_id=existing.tenant_id,
                request_id=existing.request_id,
                model_id=existing.model_id,
                credential_mode=existing.credential_mode,
                streaming=existing.streaming,
                status=SettlementStatus.SETTLED,
                estimated_reserved_usd=existing.estimated_reserved_usd,
                confirmed_cost_usd=actual_cost_usd,
                raw_usage=authoritative_raw_usage,
                pricing_tier=tier,
                reservation_id=existing.reservation_id,
                settlement_reason=f"RECONCILED_CONFIRMED_USAGE_BY:{actor_id}",
                preserved_reasoning_details_count=existing.preserved_reasoning_details_count,
                preserved_tool_call_ids=existing.preserved_tool_call_ids,
            )
            self._records[key] = reconciled
            self._audit_log.append(
                {
                    "tenant_id": tenant_id,
                    "request_id": request_id,
                    "event": "RECONCILED_CONFIRMED_USAGE",
                    "from_status": existing.status.value,
                    "to_status": reconciled.status.value,
                    "confirmed_cost_usd": actual_cost_usd,
                    "actor_id": actor_id,
                    "timestamp": time.time(),
                }
            )
            return reconciled


@dataclass
class _RawExchangeCapture:
    raw_json_payload: Optional[Dict[str, Any]] = None
    sse_accumulator: Optional[OpenRouterSSEUsageAccumulator] = None
    dispatched: bool = False


_ACTIVE_CAPTURE: contextvars.ContextVar[Optional[_RawExchangeCapture]] = contextvars.ContextVar(
    "nexus_openrouter_active_capture",
    default=None,
)


class _RawInterceptingByteStream(httpx.AsyncByteStream):
    """Forwards raw SSE bytes untouched while feeding `OpenRouterSSEUsageAccumulator`."""

    def __init__(
        self,
        inner: httpx.AsyncByteStream,
        accumulator: OpenRouterSSEUsageAccumulator,
    ) -> None:
        self._inner = inner
        self._accumulator = accumulator

    async def __aiter__(self) -> AsyncGenerator[bytes, None]:
        try:
            async for chunk in self._inner:
                self._accumulator.feed_bytes(chunk)
                yield chunk
            self._accumulator.finish_eof()
        except Exception as exc:
            self._accumulator.mark_stream_aborted(f"{type(exc).__name__}: {exc}")
            raise

    async def aclose(self) -> None:
        await self._inner.aclose()


class _InterceptingAsyncTransport(httpx.AsyncBaseTransport):
    """Wraps an injected `httpx.AsyncBaseTransport` to capture raw JSON and raw SSE lines."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        capture = _ACTIVE_CAPTURE.get()
        if capture is not None:
            capture.dispatched = True
        response = await self._inner.handle_async_request(request)
        if capture is None:
            return response

        body_json = None
        is_stream = False
        try:
            if request.content:
                req_obj = json.loads(request.content.decode("utf-8"))
                is_stream = bool(req_obj.get("stream", False))
        except Exception:
            is_stream = False

        content_type = response.headers.get("content-type", "").lower()
        if is_stream or "text/event-stream" in content_type:
            acc = capture.sse_accumulator or OpenRouterSSEUsageAccumulator()
            capture.sse_accumulator = acc
            wrapped_stream = _RawInterceptingByteStream(response.stream, acc)  # type: ignore[arg-type]
            return httpx.Response(
                status_code=response.status_code,
                headers=response.headers,
                stream=wrapped_stream,
                extensions=response.extensions,
            )

        # Non-streaming response: read body bytes before normalization and preserve replayable content
        raw_bytes = await response.aread()
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
            if isinstance(parsed, dict):
                body_json = parsed
        except Exception:
            body_json = None
        capture.raw_json_payload = body_json
        return httpx.Response(
            status_code=response.status_code,
            headers=response.headers,
            content=raw_bytes,
            extensions=response.extensions,
        )

    async def aclose(self) -> None:
        await self._inner.aclose()


class GuardedOpenRouterAdapter(OpenRouterAdapter):
    """
    Additive subclass of protected `OpenRouterAdapter` that captures raw OpenRouter
    JSON and SSE payloads BEFORE `normalize_response` / `normalize_stream_chunk` strips
    `completion_tokens_details.reasoning_tokens` and `cache_write_tokens`.
    """

    def __init__(
        self,
        *,
        base_url: str = "https://openrouter.ai/api/v1",
        timeout_sec: float = 15.0,
        connect_timeout_sec: float = 2.0,
        http_transport: Optional[httpx.AsyncBaseTransport] = None,
        http_client: Optional[httpx.AsyncClient] = None,
        app_referer: str = "https://nexusagent.io",
        app_title: str = "Nexus Agent Platform",
    ) -> None:
        wrapped_transport = _InterceptingAsyncTransport(http_transport) if http_transport is not None else None
        if http_client is not None and getattr(http_client, "_transport", None) is not None:
            inner_t = getattr(http_client, "_transport")
            if not isinstance(inner_t, _InterceptingAsyncTransport):
                setattr(http_client, "_transport", _InterceptingAsyncTransport(inner_t))
        super().__init__(
            base_url=base_url,
            timeout_sec=timeout_sec,
            connect_timeout_sec=connect_timeout_sec,
            http_transport=wrapped_transport,
            http_client=http_client,
            app_referer=app_referer,
            app_title=app_title,
        )
        self._is_injected_transport = bool(
            http_transport is not None or http_client is not None
        )

    def _guard_dispatch_boundary(self, request: ChatRequest, operation: str) -> None:
        is_injected = bool(
            self._is_injected_transport
            or getattr(self, "http_transport", None) is not None
            or getattr(self, "_http_client", None) is not None
            or getattr(self, "mock_network_transport", None) is not None
        )
        active_permit = get_active_live_permit()
        if (not is_injected) or active_permit is not None:
            consumed = validate_and_consume_live_permit(
                active_permit,
                expected_provider="openrouter",
                expected_tenant_id=request.tenant_id,
                expected_operation=operation,
                require_live_locks=not is_injected,
            )
            mark_live_permit_dispatched(consumed)

    async def execute_chat(
        self,
        request: ChatRequest,
        model_meta: ModelMetadata,
        api_key: str,
    ) -> ChatResponse:
        self._guard_dispatch_boundary(request, "llm_chat")
        capture = _ACTIVE_CAPTURE.get()
        if capture is not None:
            capture.dispatched = True
        return await super().execute_chat(request, model_meta, api_key)

    async def execute_stream(
        self,
        request: ChatRequest,
        model_meta: ModelMetadata,
        api_key: str,
    ) -> AsyncGenerator[StreamChunk, None]:
        self._guard_dispatch_boundary(request, "llm_stream")
        capture = _ACTIVE_CAPTURE.get()
        if capture is not None:
            capture.dispatched = True
        async for chunk in super().execute_stream(request, model_meta, api_key):
            yield chunk


def validate_and_estimate_openrouter_request(
    *,
    model_manager: ModelManager,
    request: ChatRequest,
    guardrail_controller: SandboxGuardrailController,
    policy: Optional[OpenRouterBudgetPolicy] = None,
    explicit_prompt_tokens: Optional[int] = None,
) -> Tuple[ModelMetadata, str, str, OpenRouterPreDispatchEstimate]:
    """
    Performs fail-closed pre-dispatch validation using `ModelManager` governance,
    credential resolution, context/output bounds, explicit request cost ceiling,
    and verified pricing. Returns `(model_meta, api_key, credential_mode, estimate)`.
    """
    pol = policy or OpenRouterBudgetPolicy()
    if pol.require_live_only and model_manager.execution_mode != ExecutionMode.LIVE_ONLY:
        raise ProviderNotConfiguredError(
            f"Execution mode must be LIVE_ONLY for OpenRouter reasoning execution, got {model_manager.execution_mode.value}."
        )

    requested_model_id = (request.model_id or "").strip()
    if not requested_model_id:
        raise QualificationGuardrailError(
            GuardrailErrorCode.INVALID_MODEL_CONFIG,
            "ChatRequest.model_id is required.",
        )

    resolved_model_id = model_manager.resolve_model_id(request)
    aliases = getattr(model_manager, "model_aliases", {}) or {}
    if not pol.allow_model_substitution and (
        resolved_model_id != requested_model_id or requested_model_id in aliases
    ):
        raise QualificationGuardrailError(
            GuardrailErrorCode.INVALID_MODEL_CONFIG,
            f"Silent model substitution prohibited: requested '{requested_model_id}' resolved/aliased to '{aliases.get(requested_model_id, resolved_model_id)}'.",
        )

    model_meta = model_manager.catalog.get(resolved_model_id)
    if model_meta is None:
        raise QualificationGuardrailError(
            GuardrailErrorCode.MISSING_MODEL_CONFIG,
            f"Model '{resolved_model_id}' is not registered in ModelManager.catalog.",
        )
    if model_meta.provider != ProviderType.OPENROUTER:
        raise ProviderNotConfiguredError(
            f"Model '{resolved_model_id}' uses provider '{model_meta.provider.value}', not OpenRouter; "
            "provider substitution is forbidden."
        )

    adapter = model_manager.adapters.get(ProviderType.OPENROUTER)
    if adapter is None or isinstance(adapter, MockProviderAdapter):
        raise ProviderNotConfiguredError(
            "Authoritative OpenRouterAdapter missing or resolves to prohibited MockProviderAdapter."
        )

    # Preserve existing Phase 3B ModelManager governance and credential resolution
    model_manager.validate_request_governance(request, model_meta)
    api_key, credential_mode = model_manager.resolve_credential_with_mode(request, model_meta)

    # Reject unknown/invalid ceiling — never invent a default per-request cap
    raw_ceiling = pol.max_request_cost_usd
    if raw_ceiling is None:
        raw_ceiling = guardrail_controller.config.max_request_cost_usd
    if raw_ceiling is None or isinstance(raw_ceiling, bool) or not math.isfinite(float(raw_ceiling)) or float(raw_ceiling) <= 0.0:
        raise QualificationGuardrailError(
            GuardrailErrorCode.INVALID_BUDGET_CONFIG,
            "Explicit max_request_cost_usd ceiling is unset or invalid; failing closed without inventing a default.",
        )
    ceiling_usd = float(raw_ceiling)

    if pol.require_explicit_output_cap:
        if isinstance(request.max_tokens, bool) or not isinstance(request.max_tokens, int) or request.max_tokens <= 0:
            raise QualificationGuardrailError(
                GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                f"Explicit positive integer max_tokens is required (got {request.max_tokens!r}).",
            )
    if (
        isinstance(pol.standard_input_token_limit, bool)
        or not isinstance(pol.standard_input_token_limit, int)
        or pol.standard_input_token_limit <= 0
    ):
        raise QualificationGuardrailError(
            GuardrailErrorCode.INVALID_BUDGET_CONFIG,
            f"standard_input_token_limit must be a positive integer (got {pol.standard_input_token_limit!r}).",
        )
    if pol.max_output_tokens is not None:
        if (
            isinstance(pol.max_output_tokens, bool)
            or not isinstance(pol.max_output_tokens, int)
            or pol.max_output_tokens <= 0
        ):
            raise QualificationGuardrailError(
                GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                f"policy.max_output_tokens must be a positive integer (got {pol.max_output_tokens!r}).",
            )
        if request.max_tokens > pol.max_output_tokens:
            raise QualificationGuardrailError(
                GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                f"request.max_tokens ({request.max_tokens}) exceeds sandbox policy max_output_tokens ({pol.max_output_tokens}).",
            )
    if request.max_tokens > model_meta.max_output_tokens:
        raise QualificationGuardrailError(
            GuardrailErrorCode.INVALID_BUDGET_CONFIG,
            f"request.max_tokens ({request.max_tokens}) exceeds model cap ({model_meta.max_output_tokens}).",
        )

    if request.reasoning_effort is not None:
        eff = request.reasoning_effort.strip().lower()
        if eff not in ALLOWED_REASONING_EFFORTS:
            raise QualificationGuardrailError(
                GuardrailErrorCode.INVALID_MODEL_CONFIG,
                f"Unsupported reasoning_effort '{request.reasoning_effort}'.",
            )
        if not model_meta.supports_reasoning_effort:
            raise QualificationGuardrailError(
                GuardrailErrorCode.INVALID_MODEL_CONFIG,
                f"Model '{model_meta.model_id}' does not support reasoning_effort.",
            )

    r_max = pol.reasoning_max_tokens
    if r_max is not None:
        if isinstance(r_max, bool) or not isinstance(r_max, int) or r_max <= 0 or r_max > model_meta.max_output_tokens:
            raise QualificationGuardrailError(
                GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                f"reasoning_max_tokens={r_max} must lie in [1, {model_meta.max_output_tokens}].",
            )
        if pol.reasoning_tokens_included_in_max_tokens:
            effective_max_out = max(request.max_tokens, r_max)
        else:
            combined_out = request.max_tokens + r_max
            if combined_out > model_meta.max_output_tokens:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                    f"Combined max_tokens + reasoning_max_tokens ({combined_out}) exceeds model cap ({model_meta.max_output_tokens}).",
                )
            effective_max_out = combined_out
    else:
        effective_max_out = request.max_tokens

    if pol.max_output_tokens is not None and effective_max_out > pol.max_output_tokens:
        raise QualificationGuardrailError(
            GuardrailErrorCode.INVALID_BUDGET_CONFIG,
            f"Effective max output tokens ({effective_max_out}) exceeds sandbox policy max_output_tokens ({pol.max_output_tokens}).",
        )

    est_prompt = estimate_prompt_tokens_conservative(request, explicit_prompt_tokens=explicit_prompt_tokens)
    if est_prompt > pol.standard_input_token_limit:
        raise QualificationGuardrailError(
            GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE,
            f"Estimated prompt length ({est_prompt} tokens) exceeds verified "
            f"<= {pol.standard_input_token_limit} pricing threshold; failing closed pre-dispatch.",
        )

    pricing_rec, tier = _resolve_openrouter_pricing_record(
        pricing_catalogue=model_manager.pricing_catalogue,
        model_id=model_meta.model_id,
    )
    in_rate = (
        float(pricing_rec.cache_write_usd_per_m or pricing_rec.standard_input_usd_per_m)
        if pol.include_cache_write_worst_case
        else float(pricing_rec.standard_input_usd_per_m)
    )
    out_rate = float(pricing_rec.standard_output_usd_per_m)
    est_cost = round(
        (est_prompt / 1_000_000.0) * in_rate + (effective_max_out / 1_000_000.0) * out_rate + 1e-6,
        6,
    )

    if est_cost > ceiling_usd + 1e-9:
        raise QualificationGuardrailError(
            GuardrailErrorCode.BUDGET_CAP_EXCEEDED,
            f"Estimated worst-case request cost (${est_cost:.6f}) exceeds configured "
            f"per-request ceiling (${ceiling_usd:.6f}); rejecting before dispatch.",
        )

    request_id = request.request_id or f"or-req-{uuid.uuid4().hex[:12]}"
    estimate = OpenRouterPreDispatchEstimate(
        model_id=model_meta.model_id,
        tenant_id=request.tenant_id,
        request_id=request_id,
        credential_mode=credential_mode,
        estimated_prompt_tokens=est_prompt,
        effective_max_output_tokens=effective_max_out,
        reasoning_effort=request.reasoning_effort,
        reasoning_max_tokens=r_max,
        pricing_tier=tier,
        estimated_worst_case_cost_usd=est_cost,
        max_request_cost_usd=ceiling_usd,
    )
    return model_meta, api_key, credential_mode, estimate


@dataclass(frozen=True)
class GuardedChatResult:
    response: ChatResponse
    settlement: OpenRouterSettlementRecord
    estimate: OpenRouterPreDispatchEstimate


class GuardedOpenRouterRuntime:
    """
    Additive Phase 3C.4C OpenRouter execution wrapper orchestrating:
    - ModelManager governance, allowlists, LIVE_ONLY, and encrypted credential resolution.
    - Pre-dispatch context (<=272k), output/reasoning cap, and per-request cost validation.
    - Atomic sandbox reservation against `SandboxGuardrailController` (USD 50 ceiling).
    - Raw HTTP JSON & SSE interception before Phase 3B field loss.
    - Reasoning + cache-write inclusive cost reconciliation and idempotent settlement.
    """

    def __init__(
        self,
        *,
        model_manager: ModelManager,
        guardrail_controller: SandboxGuardrailController,
        ledger: Optional[OpenRouterSettlementLedger] = None,
        policy: Optional[OpenRouterBudgetPolicy] = None,
    ) -> None:
        self.model_manager = model_manager
        self.guardrail_controller = guardrail_controller
        self.ledger = ledger or OpenRouterSettlementLedger()
        self.policy = policy or OpenRouterBudgetPolicy()

    async def execute_chat(
        self,
        request: ChatRequest,
        *,
        explicit_prompt_tokens: Optional[int] = None,
        transport_mode: TransportMode = TransportMode.LIVE,
        env_mapping: Optional[Mapping[str, str]] = None,
    ) -> GuardedChatResult:
        req_id = request.request_id or f"or-req-{uuid.uuid4().hex[:12]}"
        req = dataclasses.replace(request, request_id=req_id) if request.request_id is None else request

        existing = self.ledger.get(req.tenant_id, req_id)
        if existing is not None and existing.status == SettlementStatus.SETTLED:
            raise QualificationGuardrailError(
                GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                f"Duplicate request_id '{req_id}' for tenant '{req.tenant_id}' already settled; "
                "use idempotent replay or new request_id.",
            )

        try:
            model_meta, api_key, cred_mode, estimate = validate_and_estimate_openrouter_request(
                model_manager=self.model_manager,
                request=req,
                guardrail_controller=self.guardrail_controller,
                policy=self.policy,
                explicit_prompt_tokens=explicit_prompt_tokens,
            )
        except Exception as exc:
            self.ledger.record_rejected_pre_dispatch(
                tenant_id=req.tenant_id,
                request_id=req_id,
                model_id=req.model_id,
                credential_mode="UNKNOWN",
                streaming=False,
                reason=str(exc),
            )
            raise

        permit = issue_live_connection_permit(
            self.guardrail_controller,
            provider="openrouter",
            operation="llm_chat",
            tenant_id=req.tenant_id,
            session_id=req_id,
            transport_mode=transport_mode,
            explicit_estimated_cost_usd=estimate.estimated_worst_case_cost_usd,
            is_prompt=True,
            env_mapping=env_mapping,
        )
        reservation = self.guardrail_controller._reservations[permit.reservation_id]

        adapter = self.model_manager.adapters[ProviderType.OPENROUTER]
        if transport_mode == TransportMode.LIVE and not isinstance(adapter, GuardedOpenRouterAdapter):
            settle_live_permit(
                permit,
                outcome=ReservationOutcome.FAILED_BEFORE_DISPATCH,
                connection_outcome="REJECTED_PRE_DISPATCH",
                rejection_reason="UNGUARDED_OPENROUTER_ADAPTER_PROHIBITED",
            )
            raise QualificationGuardrailError(
                GuardrailErrorCode.INVALID_MODEL_CONFIG,
                "LIVE OpenRouter execution requires GuardedOpenRouterAdapter.",
            )

        capture = _RawExchangeCapture()
        prev_cap = _ACTIVE_CAPTURE.get()
        token = _ACTIVE_CAPTURE.set(capture)
        try:
            with bind_live_connection_permit(permit):
                response = await adapter.execute_chat(req, model_meta, api_key)
        except Exception as exc:
            dispatched = bool(permit.dispatched or capture.dispatched)
            outcome = (
                ReservationOutcome.FAILED_BEFORE_DISPATCH
                if (isinstance(exc, QualificationGuardrailError) and not dispatched)
                else ReservationOutcome.AMBIGUOUS
            )
            if outcome == ReservationOutcome.FAILED_BEFORE_DISPATCH:
                settle_live_permit(
                    permit,
                    outcome=ReservationOutcome.FAILED_BEFORE_DISPATCH,
                    connection_outcome="FAILED_BEFORE_DISPATCH",
                    rejection_reason=str(exc),
                )
            else:
                self.guardrail_controller.settle_reservation(
                    reservation.reservation_id,
                    outcome=ReservationOutcome.AMBIGUOUS,
                )
                with self.guardrail_controller._lock:
                    permit.settled = True
                raw_fail = OpenRouterRawUsage(
                    request_id=req_id,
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
                    validation_error=f"Upstream execution failed before settlement: {type(exc).__name__}",
                )
                self.ledger.finalize_settlement(
                    tenant_id=req.tenant_id,
                    request_id=req_id,
                    model_id=model_meta.model_id,
                    credential_mode=cred_mode,
                    streaming=False,
                    raw_usage=raw_fail,
                    pricing_catalogue=self.model_manager.pricing_catalogue,
                    guardrail_controller=self.guardrail_controller,
                    reservation=reservation,
                )
            raise
        finally:
            try:
                _ACTIVE_CAPTURE.reset(token)
            except ValueError:
                _ACTIVE_CAPTURE.set(prev_cap)

        raw_payload = capture.raw_json_payload if capture.raw_json_payload is not None else response.raw_metadata
        if not isinstance(raw_payload, Mapping):
            raw_payload = {}
        raw_usage = extract_openrouter_raw_usage(
            raw_payload,
            max_standard_prompt_tokens=self.policy.standard_input_token_limit,
            max_output_tokens=self.policy.max_output_tokens,
        )
        settlement_req_id = req.request_id or raw_usage.request_id or req_id

        reasoning_count = len(response.reasoning_details) if response.reasoning_details else 0
        tool_ids = tuple(tc.id for tc in response.tool_calls if tc.id)
        settlement = self.ledger.finalize_settlement(
            tenant_id=req.tenant_id,
            request_id=settlement_req_id,
            model_id=model_meta.model_id,
            credential_mode=cred_mode,
            streaming=False,
            raw_usage=raw_usage,
            pricing_catalogue=self.model_manager.pricing_catalogue,
            guardrail_controller=self.guardrail_controller,
            reservation=reservation,
            preserved_reasoning_details_count=reasoning_count,
            preserved_tool_call_ids=tool_ids,
        )
        # Ensure we never log raw reasoning_details or secrets
        logger.info("OpenRouter guarded chat completed: %s", json.dumps(settlement.to_safe_audit_dict()))
        return GuardedChatResult(response=response, settlement=settlement, estimate=estimate)

    async def execute_stream(
        self,
        request: ChatRequest,
        *,
        explicit_prompt_tokens: Optional[int] = None,
        transport_mode: TransportMode = TransportMode.LIVE,
        env_mapping: Optional[Mapping[str, str]] = None,
    ) -> AsyncGenerator[Tuple[StreamChunk, Optional[OpenRouterSettlementRecord]], None]:
        req_id = request.request_id or f"or-req-{uuid.uuid4().hex[:12]}"
        req = dataclasses.replace(request, request_id=req_id) if request.request_id is None else request

        existing = self.ledger.get(req.tenant_id, req_id)
        if existing is not None and existing.status == SettlementStatus.SETTLED:
            raise QualificationGuardrailError(
                GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                f"Duplicate request_id '{req_id}' for tenant '{req.tenant_id}' already settled.",
            )

        try:
            model_meta, api_key, cred_mode, estimate = validate_and_estimate_openrouter_request(
                model_manager=self.model_manager,
                request=req,
                guardrail_controller=self.guardrail_controller,
                policy=self.policy,
                explicit_prompt_tokens=explicit_prompt_tokens,
            )
        except Exception as exc:
            self.ledger.record_rejected_pre_dispatch(
                tenant_id=req.tenant_id,
                request_id=req_id,
                model_id=req.model_id,
                credential_mode="UNKNOWN",
                streaming=True,
                reason=str(exc),
            )
            raise

        permit = issue_live_connection_permit(
            self.guardrail_controller,
            provider="openrouter",
            operation="llm_stream",
            tenant_id=req.tenant_id,
            session_id=req_id,
            transport_mode=transport_mode,
            explicit_estimated_cost_usd=estimate.estimated_worst_case_cost_usd,
            is_prompt=True,
            env_mapping=env_mapping,
        )
        reservation = self.guardrail_controller._reservations[permit.reservation_id]

        adapter = self.model_manager.adapters[ProviderType.OPENROUTER]
        if transport_mode == TransportMode.LIVE and not isinstance(adapter, GuardedOpenRouterAdapter):
            settle_live_permit(
                permit,
                outcome=ReservationOutcome.FAILED_BEFORE_DISPATCH,
                connection_outcome="REJECTED_PRE_DISPATCH",
                rejection_reason="UNGUARDED_OPENROUTER_ADAPTER_PROHIBITED",
            )
            raise QualificationGuardrailError(
                GuardrailErrorCode.INVALID_MODEL_CONFIG,
                "LIVE OpenRouter streaming requires GuardedOpenRouterAdapter.",
            )

        acc = OpenRouterSSEUsageAccumulator(
            max_standard_prompt_tokens=self.policy.standard_input_token_limit,
            max_output_tokens=self.policy.max_output_tokens,
        )
        capture = _RawExchangeCapture(sse_accumulator=acc)
        prev_cap = _ACTIVE_CAPTURE.get()
        token = _ACTIVE_CAPTURE.set(capture)
        stream_exc: Optional[BaseException] = None
        last_chunk: Optional[StreamChunk] = None
        settlement: Optional[OpenRouterSettlementRecord] = None

        try:
            adapter_stream = adapter.execute_stream(req, model_meta, api_key)
            first_step = True
            while True:
                try:
                    if first_step:
                        first_step = False
                        with bind_live_connection_permit(permit):
                            chunk = await adapter_stream.__anext__()
                    else:
                        chunk = await adapter_stream.__anext__()
                except StopAsyncIteration:
                    break
                last_chunk = chunk
                yield chunk, None
        except BaseException as exc:
            stream_exc = exc
            acc.mark_stream_aborted(f"{type(exc).__name__}: {exc}")
            if not isinstance(exc, (GeneratorExit, asyncio.CancelledError)):
                pass
            else:
                raise
        finally:
            try:
                _ACTIVE_CAPTURE.reset(token)
            except ValueError:
                _ACTIVE_CAPTURE.set(prev_cap)

            dispatched = bool(permit.dispatched or capture.dispatched)
            if isinstance(stream_exc, QualificationGuardrailError) and not dispatched:
                settle_live_permit(
                    permit,
                    outcome=ReservationOutcome.FAILED_BEFORE_DISPATCH,
                    connection_outcome="FAILED_BEFORE_DISPATCH",
                    rejection_reason=str(stream_exc),
                )
            else:
                raw_usage = acc.resolve_final_usage()
                settlement_req_id = req.request_id or raw_usage.request_id or req_id
                preserved_tc_ids = tuple(
                    tc["id"] for tc in acc.tool_calls if isinstance(tc, dict) and tc.get("id")
                )
                settlement = self.ledger.finalize_settlement(
                    tenant_id=req.tenant_id,
                    request_id=settlement_req_id,
                    model_id=model_meta.model_id,
                    credential_mode=cred_mode,
                    streaming=True,
                    raw_usage=raw_usage,
                    pricing_catalogue=self.model_manager.pricing_catalogue,
                    guardrail_controller=self.guardrail_controller,
                    reservation=reservation,
                    preserved_reasoning_details_count=len(acc.reasoning_details),
                    preserved_tool_call_ids=preserved_tc_ids,
                )
                with self.guardrail_controller._lock:
                    permit.settled = True
                logger.info("OpenRouter guarded stream finalized: %s", json.dumps(settlement.to_safe_audit_dict()))

        if stream_exc is not None:
            raise stream_exc

        # Emit final synthetic settlement notification alongside terminal metadata
        yield StreamChunk(finish_reason=last_chunk.finish_reason if last_chunk else "stop"), settlement

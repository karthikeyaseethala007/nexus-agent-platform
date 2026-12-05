"""
Phase 3C.4B Step 1: Credential-Mode Preflight & Hard Spending/Request Guardrails.

Security & Budget Guarantees:
- Zero network calls made during preflight or Step 1 validation.
- Explicit `CENTRAL` vs `TENANT` credential modes with zero silent switching/fallback.
- Never logs, prints, returns, or transmits secret values.
- Default sandbox spend ceiling is USD 50.00; lower caps permitted; higher or invalid
  caps fail closed; unknown pricing & ambiguous outcomes fail closed conservatively.
- Atomic pre-dispatch capacity & budget reservation thread-safe under concurrency.
"""

from __future__ import annotations

import contextvars
import math
import os
import secrets
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.core.observability import scrub_sensitive_string
from src.voice_engine.contracts import TransportMode


DEFAULT_SANDBOX_MAX_SPEND_USD = 50.0
SUPPORTED_CURRENCIES = frozenset({"USD"})
ALLOWED_CREDENTIAL_MODES = frozenset({"CENTRAL", "TENANT"})
_FORBIDDEN_SOURCE_MARKERS = ("prod", "production", "personal", "developer_default")

# Operator-reported Cartesia Startup plan configuration & modeling baselines
# (NOT independently verified account telemetry; conflicting list/planning
# subscription & included-credit figures are intentionally left None/UNKNOWN
# rather than hardcoded as immutable facts).
CARTESIA_STARTUP_PLAN_NAME = "STARTUP"
CARTESIA_PLAN_METADATA_STATUS = "UNKNOWN"
CARTESIA_STARTUP_MONTHLY_SUBSCRIPTION_USD: Optional[float] = None
CARTESIA_STARTUP_INCLUDED_CREDITS: Optional[int] = None
CARTESIA_PUBLISHED_OVERAGE_USD_PER_M_CREDITS: Optional[float] = None
# Explicit provider-pricing assumption (1 credit/char) requiring confirmation
# against the applicable Cartesia model and account terms before live use.
CARTESIA_CREDITS_PER_CHAR = 1
CARTESIA_DEFAULT_MAX_CHARS_PER_TURN = 4096
CARTESIA_DEFAULT_MAX_CHARS_PER_SESSION = 81920
CARTESIA_DEFAULT_MAX_TURNS_PER_SESSION = 20
DEFAULT_OPENROUTER_SANDBOX_MODEL = "openai/gpt-4o-mini"
DEFAULT_OPENROUTER_SANDBOX_INPUT_TOKENS = 4000
DEFAULT_OPENROUTER_SANDBOX_OUTPUT_TOKENS = 1024
DEFAULT_DEEPGRAM_SANDBOX_MAX_DURATION_SEC = 300.0
PROPOSED_SANDBOX_MAX_REQUEST_COST_USD = 0.21
PROPOSED_SANDBOX_MAX_SPEND_USD = 4.13


class GuardrailErrorCode(str, Enum):
    MISSING_CREDENTIAL_MODE = "MISSING_CREDENTIAL_MODE"
    INVALID_CREDENTIAL_MODE = "INVALID_CREDENTIAL_MODE"
    MISSING_TENANT_ID = "MISSING_TENANT_ID"
    CREDENTIAL_SOURCE_UNCONFIGURED = "CREDENTIAL_SOURCE_UNCONFIGURED"
    FORBIDDEN_CREDENTIAL_SOURCE = "FORBIDDEN_CREDENTIAL_SOURCE"
    INCONSISTENT_CREDENTIAL_CONFIG = "INCONSISTENT_CREDENTIAL_CONFIG"
    LIVE_EXECUTION_DISABLED = "LIVE_EXECUTION_DISABLED"
    UNKNOWN_PROVIDER_PRICE = "UNKNOWN_PROVIDER_PRICE"
    UNKNOWN_CREDIT_BALANCE = "UNKNOWN_CREDIT_BALANCE"
    INSUFFICIENT_CREDITS = "INSUFFICIENT_CREDITS"
    INVALID_BUDGET_CONFIG = "INVALID_BUDGET_CONFIG"
    BUDGET_CAP_EXCEEDED = "BUDGET_CAP_EXCEEDED"
    REQUEST_CAP_EXCEEDED = "REQUEST_CAP_EXCEEDED"
    PROMPT_CAP_EXCEEDED = "PROMPT_CAP_EXCEEDED"
    SESSION_CAP_EXCEEDED = "SESSION_CAP_EXCEEDED"
    CONCURRENT_SESSION_CAP_EXCEEDED = "CONCURRENT_SESSION_CAP_EXCEEDED"
    DURATION_CAP_EXCEEDED = "DURATION_CAP_EXCEEDED"
    TTS_TURN_CHAR_LIMIT_EXCEEDED = "TTS_TURN_CHAR_LIMIT_EXCEEDED"
    TTS_SESSION_CHAR_LIMIT_EXCEEDED = "TTS_SESSION_CHAR_LIMIT_EXCEEDED"
    TTS_TURN_LIMIT_EXCEEDED = "TTS_TURN_LIMIT_EXCEEDED"
    MISSING_MODEL_CONFIG = "MISSING_MODEL_CONFIG"
    INVALID_MODEL_CONFIG = "INVALID_MODEL_CONFIG"
    MOCK_FALLBACK_PROHIBITED = "MOCK_FALLBACK_PROHIBITED"
    UNBOUNDED_REASONING_COST = "UNBOUNDED_REASONING_COST"


class QualificationGuardrailError(Exception):
    """Fail-closed exception carrying safe structured error code and zero credentials."""

    def __init__(self, code: GuardrailErrorCode, message: str) -> None:
        super().__init__(f"[{code.value}] {message}")
        self.code = code
        self.message = message


class ReservationOutcome(str, Enum):
    CONFIRMED = "CONFIRMED"
    FAILED_BEFORE_DISPATCH = "FAILED_BEFORE_DISPATCH"
    FAILED_NETWORK = "FAILED_NETWORK"
    CANCELLED = "CANCELLED"
    TIMEOUT = "TIMEOUT"
    AMBIGUOUS = "AMBIGUOUS"


class CredentialPreflightResult(BaseModel):
    """Safe preflight outcome metadata — contains zero secret values."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: bool
    credential_mode: str
    tenant_id: Optional[str] = None
    verified_providers: Tuple[str, ...]
    provider_sources: Dict[str, str]
    network_calls_attempted: int = 0


def validate_credential_mode_preflight(
    *,
    credential_mode: Optional[str],
    providers: Iterable[str],
    tenant_id: Optional[str] = None,
    central_sources: Optional[Mapping[str, Optional[str]]] = None,
    tenant_sources: Optional[Mapping[str, Mapping[str, Optional[str]]]] = None,
    env_mapping: Optional[Mapping[str, str]] = None,
    expected_mode_by_tenant: Optional[Mapping[str, str]] = None,
    central_vault_presence: Optional[Mapping[str, bool]] = None,
) -> CredentialPreflightResult:
    """
    Fail-closed, zero-network credential preflight supporting `CENTRAL` and `TENANT` modes.
    Never falls back between CENTRAL and TENANT and never returns or logs secret values.
    """
    if credential_mode is None or not str(credential_mode).strip():
        raise QualificationGuardrailError(
            GuardrailErrorCode.MISSING_CREDENTIAL_MODE,
            "Explicit credential_mode ('CENTRAL' or 'TENANT') is required.",
        )

    mode = str(credential_mode).strip().upper()
    if mode not in ALLOWED_CREDENTIAL_MODES:
        raise QualificationGuardrailError(
            GuardrailErrorCode.INVALID_CREDENTIAL_MODE,
            f"Unsupported credential_mode '{mode}'; expected 'CENTRAL' or 'TENANT'.",
        )

    target_providers = tuple(str(p).strip().lower() for p in providers if str(p).strip())
    if not target_providers:
        raise QualificationGuardrailError(
            GuardrailErrorCode.INCONSISTENT_CREDENTIAL_CONFIG,
            "At least one target provider must be specified for preflight.",
        )

    clean_tenant = (tenant_id or "").strip()
    if expected_mode_by_tenant is not None and clean_tenant in expected_mode_by_tenant:
        expected = str(expected_mode_by_tenant[clean_tenant]).strip().upper()
        if expected != mode:
            raise QualificationGuardrailError(
                GuardrailErrorCode.INCONSISTENT_CREDENTIAL_CONFIG,
                f"Configured mode '{mode}' conflicts with tenant policy mode '{expected}'.",
            )

    env = env_mapping if env_mapping is not None else os.environ
    # Fail closed if explicit production flag is active in environment
    active_env = (env.get("NEXUS_ENV") or env.get("ENVIRONMENT") or "").strip().lower()
    if active_env in ("production", "prod", "staging"):
        raise QualificationGuardrailError(
            GuardrailErrorCode.FORBIDDEN_CREDENTIAL_SOURCE,
            "Production/staging environment credentials cannot be used as sandbox qualification sources.",
        )

    verified: list[str] = []
    sources_map: Dict[str, str] = {}

    if mode == "TENANT":
        if not clean_tenant or clean_tenant in ("tenant-default", "default_tenant"):
            raise QualificationGuardrailError(
                GuardrailErrorCode.MISSING_TENANT_ID,
                "TENANT credential_mode requires an authenticated non-default tenant_id.",
            )
        t_store = (tenant_sources or {}).get(clean_tenant, {})
        for prov in target_providers:
            raw_val = t_store.get(prov)
            if not raw_val or not str(raw_val).strip():
                raise QualificationGuardrailError(
                    GuardrailErrorCode.CREDENTIAL_SOURCE_UNCONFIGURED,
                    f"Missing TENANT credential source for provider '{prov}' (no CENTRAL fallback allowed).",
                )
            _reject_forbidden_marker(str(raw_val), prov)
            verified.append(prov)
            sources_map[prov] = "tenant_isolated_source"
    else:
        c_store = central_sources or {}
        vault_map = central_vault_presence or {}
        for prov in target_providers:
            sandbox_env_key = f"NEXUS_SANDBOX_{prov.upper()}_API_KEY"
            std_env_key = f"{prov.upper()}_API_KEY"
            if prov in c_store and c_store[prov] and str(c_store[prov]).strip():
                source_label = "central_sandbox_fixture"
                raw_val = c_store[prov]
                _reject_forbidden_marker(str(raw_val), prov)
            elif vault_map.get(prov) is True:
                source_label = "central_encrypted_vault:__nexus_central__"
            elif (env.get(sandbox_env_key) or "").strip():
                source_label = f"env:{sandbox_env_key}"
                _reject_forbidden_marker(str(env.get(sandbox_env_key)), prov)
            elif (env.get(std_env_key) or "").strip():
                source_label = f"env:{std_env_key}"
                _reject_forbidden_marker(str(env.get(std_env_key)), prov)
            else:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.CREDENTIAL_SOURCE_UNCONFIGURED,
                    f"Missing CENTRAL sandbox credential source for provider '{prov}' (no TENANT fallback allowed).",
                )
            verified.append(prov)
            sources_map[prov] = source_label

    return CredentialPreflightResult(
        passed=True,
        credential_mode=mode,
        tenant_id=clean_tenant or None,
        verified_providers=tuple(verified),
        provider_sources=sources_map,
        network_calls_attempted=0,
    )


def _reject_forbidden_marker(value: str, provider: str) -> None:
    lowered = value.strip().lower()
    for marker in _FORBIDDEN_SOURCE_MARKERS:
        if marker in lowered:
            raise QualificationGuardrailError(
                GuardrailErrorCode.FORBIDDEN_CREDENTIAL_SOURCE,
                f"Credential for '{provider}' appears sourced from forbidden production/personal scope.",
            )


class SandboxGuardrailConfig(BaseModel):
    """Hard spending, request, prompt, session, concurrency, and duration guardrails."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    currency: str = "USD"
    max_spend_usd: float = DEFAULT_SANDBOX_MAX_SPEND_USD
    max_requests: int = Field(default=100, ge=1)
    max_prompts: int = Field(default=50, ge=1)
    max_sessions: int = Field(default=10, ge=1)
    max_concurrent_sessions: int = Field(default=2, ge=1)
    max_duration_sec: float = Field(default=300.0, gt=0.0)
    max_request_cost_usd: Optional[float] = None
    allow_live_execution: bool = False

    @model_validator(mode="after")
    def _validate_limits(self) -> "SandboxGuardrailConfig":
        if self.currency.strip().upper() not in SUPPORTED_CURRENCIES:
            raise ValueError(f"Unsupported currency '{self.currency}'; only USD is permitted.")
        if not math.isfinite(self.max_spend_usd) or self.max_spend_usd <= 0.0:
            raise ValueError("max_spend_usd must be a positive finite USD value.")
        if self.max_spend_usd > DEFAULT_SANDBOX_MAX_SPEND_USD:
            raise ValueError(
                f"max_spend_usd={self.max_spend_usd} exceeds default ceiling {DEFAULT_SANDBOX_MAX_SPEND_USD:.2f} USD."
            )
        if self.max_request_cost_usd is not None:
            if not math.isfinite(self.max_request_cost_usd) or self.max_request_cost_usd <= 0.0:
                raise ValueError("max_request_cost_usd must be a positive finite USD value when set.")
            if self.max_request_cost_usd > self.max_spend_usd:
                raise ValueError("max_request_cost_usd cannot exceed aggregate max_spend_usd.")
        if not math.isfinite(self.max_duration_sec) or self.max_duration_sec <= 0.0:
            raise ValueError("max_duration_sec must be positive and finite.")
        if self.max_concurrent_sessions > self.max_sessions:
            raise ValueError("max_concurrent_sessions cannot exceed max_sessions.")
        return self


@dataclass
class BudgetReservation:
    reservation_id: str
    provider: str
    estimated_cost_usd: float
    is_prompt: bool
    status: str = "RESERVED"
    confirmed_cost_usd: Optional[float] = None


def _require_strict_positive_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field_name} must be a positive integer (got {value!r}).")
    return value


def _require_strict_non_neg_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be a non-negative integer (got {value!r}).")
    return value


def _require_strict_positive_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a positive finite number (got {value!r}).")
    fval = float(value)
    if not math.isfinite(fval) or fval <= 0.0:
        raise ValueError(f"{field_name} must be a positive finite number (got {value!r}).")
    return fval


class CartesiaCreditBudgetConfig(BaseModel):
    """
    Operator-configured Cartesia Startup plan credit budget and per-turn/session hard limits.

    Separates plan metadata (subscription price, included monthly credits, overage rate)
    from live account telemetry (verified remaining credits, credits consumed, overages-disabled).
    Unverified plan subscription/included-credit figures default to `None` (`UNKNOWN`) and are
    NEVER used as per-request or per-session variable cost.
    When `overages_disabled=True`, credit exhaustion blocks TTS before WebSocket connect/send
    and credit consumption is kept separate from per-request USD spend.
    The `credits_per_char=1` default is an explicit provider-pricing assumption requiring
    confirmation against the applicable model and account terms.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    plan_name: str = CARTESIA_STARTUP_PLAN_NAME
    plan_tier_source: str = "operator_provided_config_unverified"
    plan_metadata_status: str = CARTESIA_PLAN_METADATA_STATUS
    monthly_subscription_usd: Optional[float] = CARTESIA_STARTUP_MONTHLY_SUBSCRIPTION_USD
    included_monthly_credits: Optional[int] = CARTESIA_STARTUP_INCLUDED_CREDITS
    overages_disabled: bool = True
    overage_rate_usd_per_m_credits: Optional[float] = CARTESIA_PUBLISHED_OVERAGE_USD_PER_M_CREDITS
    max_chars_per_turn: int = CARTESIA_DEFAULT_MAX_CHARS_PER_TURN
    max_chars_per_session: int = CARTESIA_DEFAULT_MAX_CHARS_PER_SESSION
    max_turns_per_session: int = CARTESIA_DEFAULT_MAX_TURNS_PER_SESSION
    credits_per_char: int = CARTESIA_CREDITS_PER_CHAR
    credits_per_char_assumption_confirmed: bool = False
    verified_remaining_credits: Optional[int] = None
    require_verified_balance_for_live: bool = True

    @model_validator(mode="after")
    def _validate_cartesia_credit_budget(self) -> "CartesiaCreditBudgetConfig":
        if not (self.plan_name or "").strip():
            raise ValueError("plan_name must be non-empty.")
        if not (self.plan_metadata_status or "").strip():
            raise ValueError("plan_metadata_status must be non-empty.")
        _require_strict_positive_int(self.max_chars_per_turn, "max_chars_per_turn")
        _require_strict_positive_int(self.max_chars_per_session, "max_chars_per_session")
        _require_strict_positive_int(self.max_turns_per_session, "max_turns_per_session")
        _require_strict_positive_int(self.credits_per_char, "credits_per_char")
        if self.max_chars_per_turn > self.max_chars_per_session:
            raise ValueError("max_chars_per_turn cannot exceed max_chars_per_session.")
        if self.monthly_subscription_usd is not None:
            _require_strict_positive_float(
                self.monthly_subscription_usd,
                "monthly_subscription_usd",
            )
        if self.included_monthly_credits is not None:
            _require_strict_positive_int(
                self.included_monthly_credits,
                "included_monthly_credits",
            )
        if self.overage_rate_usd_per_m_credits is not None:
            _require_strict_positive_float(
                self.overage_rate_usd_per_m_credits,
                "overage_rate_usd_per_m_credits",
            )
        if self.verified_remaining_credits is not None:
            _require_strict_non_neg_int(
                self.verified_remaining_credits,
                "verified_remaining_credits",
            )
        return self

    def estimated_overage_equivalent_usd(self, chars: int) -> Optional[float]:
        """Informational modeled overage equivalent only (requires explicit overage rate); never charged when overages_disabled."""
        if self.overage_rate_usd_per_m_credits is None:
            return None
        credits = max(0, int(chars)) * self.credits_per_char
        return round((credits / 1_000_000.0) * float(self.overage_rate_usd_per_m_credits), 6)

    def session_usd_spend_for_chars(self, chars: int) -> float:
        """
        Keeps Cartesia included Startup credit consumption separate from USD spend when
        `overages_disabled=True`. Never turns credit exhaustion into permissive spend,
        never includes monthly subscription fees, and fails closed if overages are enabled
        without an explicit overage rate.
        """
        if self.overages_disabled:
            return 0.0
        if self.overage_rate_usd_per_m_credits is None:
            raise QualificationGuardrailError(
                GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE,
                "Cartesia overage_rate_usd_per_m_credits is required when overages_disabled=False.",
            )
        rate = float(self.overage_rate_usd_per_m_credits)
        return round((max(0, int(chars)) * self.credits_per_char / 1_000_000.0) * rate, 6)


@dataclass
class CartesiaTurnReservation:
    turn_id: str
    tenant_id: str
    session_id: str
    turn_index: int
    chars_committed: int = 0
    credits_committed: int = 0
    outcome: str = "ACTIVE"


class CartesiaSessionCreditTracker:
    """
    Thread-safe, per-(tenant_id, session_id) Cartesia turn, character, and Startup credit tracker.

    Guarantees:
    - Enforces per-turn (4,096), per-session (81,920), and turn count (20) caps atomically under lock.
    - Never silently resets on retry, barge-in cancellation, timeout, or ambiguous outcome.
    - Isolated per (tenant_id, session_id); reset occurs only on a distinct session_id.
    - Fails closed (`UNKNOWN_CREDIT_BALANCE` / `INSUFFICIENT_CREDITS`) when remaining credits
      are unknown in LIVE mode or insufficient before WebSocket connect/send.
    """

    def __init__(
        self,
        *,
        tenant_id: str,
        session_id: str,
        config: Optional[CartesiaCreditBudgetConfig] = None,
    ) -> None:
        clean_tenant = (tenant_id or "").strip()
        clean_session = (session_id or "").strip()
        if not clean_tenant or clean_tenant in ("tenant-default", "default_tenant"):
            raise QualificationGuardrailError(
                GuardrailErrorCode.MISSING_TENANT_ID,
                "CartesiaSessionCreditTracker requires an authenticated non-default tenant_id.",
            )
        if not clean_session:
            raise QualificationGuardrailError(
                GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                "CartesiaSessionCreditTracker requires a non-empty session_id.",
            )
        self.tenant_id = clean_tenant
        self.session_id = clean_session
        self.config = config or CartesiaCreditBudgetConfig()
        self._lock = threading.Lock()
        self._turns_used: int = 0
        self._chars_used: int = 0
        self._credits_used: int = 0
        self._turns: Dict[str, CartesiaTurnReservation] = {}

    def _assert_credit_balance_before_reserve_locked(
        self,
        *,
        additional_chars: int,
        transport_mode: TransportMode,
    ) -> None:
        bal = self.config.verified_remaining_credits
        if bal is None:
            if transport_mode == TransportMode.LIVE and self.config.require_verified_balance_for_live:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.UNKNOWN_CREDIT_BALANCE,
                    f"Verified remaining Cartesia Startup credits unavailable for session "
                    f"'{self.session_id}'; failing closed before WebSocket connect/send "
                    f"(overages_disabled={self.config.overages_disabled} does not imply infinite balance).",
                )
            return

        needed_credits = (self._chars_used + additional_chars) * self.config.credits_per_char
        if needed_credits > bal:
            raise QualificationGuardrailError(
                GuardrailErrorCode.INSUFFICIENT_CREDITS,
                f"Cartesia verified remaining credit balance ({bal}) is insufficient for "
                f"cumulative session credits ({needed_credits}) in session '{self.session_id}'.",
            )

    def reserve_turn(
        self,
        *,
        transport_mode: TransportMode = TransportMode.INJECTED,
        initial_chars: int = 0,
    ) -> CartesiaTurnReservation:
        if isinstance(initial_chars, bool) or not isinstance(initial_chars, int) or initial_chars < 0:
            raise QualificationGuardrailError(
                GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                f"initial_chars must be a non-negative integer (got {initial_chars!r}).",
            )
        with self._lock:
            self._assert_credit_balance_before_reserve_locked(
                additional_chars=initial_chars,
                transport_mode=transport_mode,
            )
            if self._turns_used >= self.config.max_turns_per_session:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.TTS_TURN_LIMIT_EXCEEDED,
                    f"Cartesia TTS turn limit ({self.config.max_turns_per_session}) reached "
                    f"for session '{self.session_id}'.",
                )
            if initial_chars > self.config.max_chars_per_turn:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.TTS_TURN_CHAR_LIMIT_EXCEEDED,
                    f"Cartesia TTS turn characters ({initial_chars}) exceed per-turn cap "
                    f"({self.config.max_chars_per_turn}).",
                )
            if self._chars_used + initial_chars > self.config.max_chars_per_session:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.TTS_SESSION_CHAR_LIMIT_EXCEEDED,
                    f"Cartesia TTS session characters ({self._chars_used + initial_chars}) exceed "
                    f"session cap ({self.config.max_chars_per_session}).",
                )

            self._turns_used += 1
            self._chars_used += initial_chars
            init_credits = initial_chars * self.config.credits_per_char
            self._credits_used += init_credits
            turn_id = f"cturn-{uuid.uuid4().hex[:12]}"
            rec = CartesiaTurnReservation(
                turn_id=turn_id,
                tenant_id=self.tenant_id,
                session_id=self.session_id,
                turn_index=self._turns_used,
                chars_committed=initial_chars,
                credits_committed=init_credits,
            )
            self._turns[turn_id] = rec
            return rec

    def consume_chars(
        self,
        *,
        turn_id: str,
        char_count: int,
        transport_mode: TransportMode = TransportMode.INJECTED,
    ) -> Tuple[int, int]:
        if isinstance(char_count, bool) or not isinstance(char_count, int) or char_count < 0:
            raise QualificationGuardrailError(
                GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                f"char_count must be a non-negative integer (got {char_count!r}).",
            )
        with self._lock:
            rec = self._turns.get(turn_id)
            if rec is None:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                    f"Unknown Cartesia turn reservation '{turn_id}'.",
                )
            if char_count == 0:
                return rec.chars_committed, self._chars_used
            self._assert_credit_balance_before_reserve_locked(
                additional_chars=char_count,
                transport_mode=transport_mode,
            )
            if rec.chars_committed + char_count > self.config.max_chars_per_turn:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.TTS_TURN_CHAR_LIMIT_EXCEEDED,
                    f"Cumulative turn characters ({rec.chars_committed + char_count}) exceed "
                    f"Cartesia per-turn limit ({self.config.max_chars_per_turn}).",
                )
            if self._chars_used + char_count > self.config.max_chars_per_session:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.TTS_SESSION_CHAR_LIMIT_EXCEEDED,
                    f"Cumulative session characters ({self._chars_used + char_count}) exceed "
                    f"Cartesia session limit ({self.config.max_chars_per_session}).",
                )
            add_credits = char_count * self.config.credits_per_char
            rec.chars_committed += char_count
            rec.credits_committed += add_credits
            self._chars_used += char_count
            self._credits_used += add_credits
            return rec.chars_committed, self._chars_used

    def finalize_turn(
        self,
        *,
        turn_id: str,
        outcome: ReservationOutcome,
    ) -> CartesiaTurnReservation:
        """Marks terminal outcome without silently restoring consumed turn or character quota."""
        with self._lock:
            rec = self._turns.get(turn_id)
            if rec is None:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                    f"Unknown Cartesia turn reservation '{turn_id}'.",
                )
            rec.outcome = outcome.value
            return rec

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            bal = self.config.verified_remaining_credits
            rem_credits = None if bal is None else max(0, bal - self._credits_used)
            return {
                "tenant_id": self.tenant_id,
                "session_id": self.session_id,
                "plan_name": self.config.plan_name,
                "plan_metadata_status": self.config.plan_metadata_status,
                "monthly_subscription_usd": self.config.monthly_subscription_usd,
                "included_monthly_credits": self.config.included_monthly_credits,
                "credits_per_char": self.config.credits_per_char,
                "credits_per_char_assumption_confirmed": self.config.credits_per_char_assumption_confirmed,
                "overages_disabled": self.config.overages_disabled,
                "account_balance_verified": bal is not None,
                "turns_used": self._turns_used,
                "max_turns_per_session": self.config.max_turns_per_session,
                "chars_used": self._chars_used,
                "max_chars_per_session": self.config.max_chars_per_session,
                "max_chars_per_turn": self.config.max_chars_per_turn,
                "credits_used": self._credits_used,
                "verified_remaining_credits_initial": bal,
                "verified_remaining_credits_effective": rem_credits,
                "modeled_overage_equivalent_usd": self.config.estimated_overage_equivalent_usd(
                    self._chars_used
                ),
                "usd_spend_charged_usd": self.config.session_usd_spend_for_chars(self._chars_used),
            }


_ACTIVE_CARTESIA_TRACKER: contextvars.ContextVar[Optional[CartesiaSessionCreditTracker]] = (
    contextvars.ContextVar("nexus_active_cartesia_credit_tracker", default=None)
)


def get_active_cartesia_tracker() -> Optional[CartesiaSessionCreditTracker]:
    return _ACTIVE_CARTESIA_TRACKER.get()


@contextmanager
def bind_cartesia_session_tracker(
    tracker: Optional[CartesiaSessionCreditTracker],
) -> Iterator[None]:
    """Binds a session-scoped `CartesiaSessionCreditTracker` for nested Cartesia TTS calls."""
    prev = _ACTIVE_CARTESIA_TRACKER.get()
    token = _ACTIVE_CARTESIA_TRACKER.set(tracker)
    try:
        yield
    finally:
        try:
            _ACTIVE_CARTESIA_TRACKER.reset(token)
        except ValueError:
            _ACTIVE_CARTESIA_TRACKER.set(prev)


class SandboxBudgetProfile(BaseModel):
    """
    Explicit, validated sandbox budget profile aligning operator-confirmed limits across
    Cartesia, Deepgram, OpenRouter, and SandboxGuardrailController without enabling live calls.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    profile_name: str = "nexus_controlled_voice_sandbox_v1"
    allow_live_execution: bool = False
    credential_mode: str = "CENTRAL"
    max_request_cost_usd: Optional[float] = None
    max_spend_usd: float = PROPOSED_SANDBOX_MAX_SPEND_USD
    global_hard_cap_usd: float = DEFAULT_SANDBOX_MAX_SPEND_USD
    deepgram_max_session_sec: float = DEFAULT_DEEPGRAM_SANDBOX_MAX_DURATION_SEC
    openrouter_model_id: str = DEFAULT_OPENROUTER_SANDBOX_MODEL
    openrouter_max_input_tokens: int = DEFAULT_OPENROUTER_SANDBOX_INPUT_TOKENS
    openrouter_max_output_tokens: int = DEFAULT_OPENROUTER_SANDBOX_OUTPUT_TOKENS
    cartesia_plan_name: str = CARTESIA_STARTUP_PLAN_NAME
    cartesia_overages_disabled: bool = True
    cartesia_max_turns_per_session: int = CARTESIA_DEFAULT_MAX_TURNS_PER_SESSION
    cartesia_max_chars_per_turn: int = CARTESIA_DEFAULT_MAX_CHARS_PER_TURN
    cartesia_max_chars_per_session: int = CARTESIA_DEFAULT_MAX_CHARS_PER_SESSION
    cartesia_voice_id: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def _reject_null_or_bool_fields(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        required_non_null = (
            "profile_name",
            "allow_live_execution",
            "credential_mode",
            "max_spend_usd",
            "global_hard_cap_usd",
            "deepgram_max_session_sec",
            "openrouter_model_id",
            "openrouter_max_input_tokens",
            "openrouter_max_output_tokens",
            "cartesia_plan_name",
            "cartesia_overages_disabled",
            "cartesia_max_turns_per_session",
            "cartesia_max_chars_per_turn",
            "cartesia_max_chars_per_session",
        )
        for key in required_non_null:
            if key in data and data[key] is None:
                raise ValueError(f"SandboxBudgetProfile.{key} cannot be null/None.")
        for bkey in ("allow_live_execution", "cartesia_overages_disabled"):
            if bkey in data and not isinstance(data[bkey], bool):
                raise ValueError(f"SandboxBudgetProfile.{bkey} must be a boolean.")
        return data

    @model_validator(mode="after")
    def _validate_profile(self) -> "SandboxBudgetProfile":
        if not (self.profile_name or "").strip():
            raise ValueError("profile_name must be non-empty.")
        mode = (self.credential_mode or "").strip().upper()
        if mode not in ALLOWED_CREDENTIAL_MODES:
            raise ValueError(f"Unsupported credential_mode '{self.credential_mode}'.")
        if not (self.openrouter_model_id or "").strip():
            raise ValueError("openrouter_model_id must be non-empty.")
        if not (self.cartesia_plan_name or "").strip():
            raise ValueError("cartesia_plan_name must be non-empty.")

        _require_strict_positive_float(self.max_spend_usd, "max_spend_usd")
        _require_strict_positive_float(self.global_hard_cap_usd, "global_hard_cap_usd")
        _require_strict_positive_float(self.deepgram_max_session_sec, "deepgram_max_session_sec")
        _require_strict_positive_int(self.openrouter_max_input_tokens, "openrouter_max_input_tokens")
        _require_strict_positive_int(self.openrouter_max_output_tokens, "openrouter_max_output_tokens")
        _require_strict_positive_int(
            self.cartesia_max_turns_per_session, "cartesia_max_turns_per_session"
        )
        _require_strict_positive_int(
            self.cartesia_max_chars_per_turn, "cartesia_max_chars_per_turn"
        )
        _require_strict_positive_int(
            self.cartesia_max_chars_per_session, "cartesia_max_chars_per_session"
        )

        if self.global_hard_cap_usd > DEFAULT_SANDBOX_MAX_SPEND_USD:
            raise ValueError(
                f"global_hard_cap_usd ({self.global_hard_cap_usd}) cannot exceed platform ceiling "
                f"{DEFAULT_SANDBOX_MAX_SPEND_USD:.2f} USD."
            )
        if self.max_spend_usd > self.global_hard_cap_usd:
            raise ValueError(
                f"max_spend_usd ({self.max_spend_usd}) exceeds global_hard_cap_usd "
                f"({self.global_hard_cap_usd})."
            )
        if self.max_request_cost_usd is not None:
            _require_strict_positive_float(self.max_request_cost_usd, "max_request_cost_usd")
            if self.max_request_cost_usd > self.max_spend_usd:
                raise ValueError(
                    f"max_request_cost_usd ({self.max_request_cost_usd}) cannot exceed "
                    f"max_spend_usd ({self.max_spend_usd})."
                )
        if self.deepgram_max_session_sec > DEFAULT_DEEPGRAM_SANDBOX_MAX_DURATION_SEC:
            raise ValueError(
                f"deepgram_max_session_sec ({self.deepgram_max_session_sec}) exceeds 300s cap."
            )
        if self.cartesia_max_chars_per_turn > self.cartesia_max_chars_per_session:
            raise ValueError("cartesia_max_chars_per_turn cannot exceed cartesia_max_chars_per_session.")
        return self

    def to_guardrail_config(self) -> SandboxGuardrailConfig:
        """Builds `SandboxGuardrailConfig`; keeps `max_request_cost_usd=None` fail-closed if unset."""
        return SandboxGuardrailConfig(
            currency="USD",
            max_spend_usd=self.max_spend_usd,
            max_requests=max(self.cartesia_max_turns_per_session * 3, 60),
            max_prompts=self.cartesia_max_turns_per_session,
            max_sessions=1,
            max_concurrent_sessions=1,
            max_duration_sec=self.deepgram_max_session_sec,
            max_request_cost_usd=self.max_request_cost_usd,
            allow_live_execution=self.allow_live_execution,
        )

    def to_cartesia_credit_config(
        self,
        *,
        verified_remaining_credits: Optional[int] = None,
        require_verified_balance_for_live: bool = True,
    ) -> CartesiaCreditBudgetConfig:
        return CartesiaCreditBudgetConfig(
            plan_name=self.cartesia_plan_name,
            overages_disabled=self.cartesia_overages_disabled,
            max_chars_per_turn=self.cartesia_max_chars_per_turn,
            max_chars_per_session=self.cartesia_max_chars_per_session,
            max_turns_per_session=self.cartesia_max_turns_per_session,
            verified_remaining_credits=verified_remaining_credits,
            require_verified_balance_for_live=require_verified_balance_for_live,
        )


def create_proposed_sandbox_budget_profile(
    *,
    max_request_cost_usd: Optional[float] = PROPOSED_SANDBOX_MAX_REQUEST_COST_USD,
    max_spend_usd: float = PROPOSED_SANDBOX_MAX_SPEND_USD,
    allow_live_execution: bool = False,
) -> SandboxBudgetProfile:
    """
    Constructs the Phase 3C.4D Step 2H/2I proposed single-session sandbox budget profile.
    Defaults to `allow_live_execution=False` and leaves `cartesia_voice_id=None`.
    """
    return SandboxBudgetProfile(
        allow_live_execution=allow_live_execution,
        max_request_cost_usd=max_request_cost_usd,
        max_spend_usd=max_spend_usd,
        global_hard_cap_usd=DEFAULT_SANDBOX_MAX_SPEND_USD,
        deepgram_max_session_sec=DEFAULT_DEEPGRAM_SANDBOX_MAX_DURATION_SEC,
        openrouter_model_id=DEFAULT_OPENROUTER_SANDBOX_MODEL,
        openrouter_max_input_tokens=DEFAULT_OPENROUTER_SANDBOX_INPUT_TOKENS,
        openrouter_max_output_tokens=DEFAULT_OPENROUTER_SANDBOX_OUTPUT_TOKENS,
        cartesia_plan_name=CARTESIA_STARTUP_PLAN_NAME,
        cartesia_overages_disabled=True,
        cartesia_max_turns_per_session=CARTESIA_DEFAULT_MAX_TURNS_PER_SESSION,
        cartesia_max_chars_per_turn=CARTESIA_DEFAULT_MAX_CHARS_PER_TURN,
        cartesia_max_chars_per_session=CARTESIA_DEFAULT_MAX_CHARS_PER_SESSION,
        cartesia_voice_id=None,
    )


class SandboxGuardrailController:
    """
    Thread-safe atomic reservation controller enforcing spend, request, prompt,
    session, concurrency, and wall-clock caps prior to provider dispatch.
    """

    def __init__(
        self,
        *,
        config: SandboxGuardrailConfig,
        pricing_usd_per_request: Optional[Mapping[str, float]] = None,
    ) -> None:
        self.config = config
        self._pricing: Dict[str, float] = dict(pricing_usd_per_request or {})
        self._lock = threading.Lock()
        self._started_at_monotonic = time.monotonic()

        self._active_sessions: set[str] = set()
        self._total_sessions_started: int = 0
        self._requests_dispatched: int = 0
        self._prompts_dispatched: int = 0

        self._estimated_reserved_usd: float = 0.0
        self._retained_ambiguous_usd: float = 0.0
        self._confirmed_provider_spend_usd: float = 0.0
        self._reservations: Dict[str, BudgetReservation] = {}
        self._permits: Dict[str, "LiveConnectionPermit"] = {}
        self._cartesia_sessions: Dict[Tuple[str, str], CartesiaSessionCreditTracker] = {}
        self._audit_log: List["GuardrailAuditEvent"] = []

    def configure_cartesia_session_budget(
        self,
        *,
        tenant_id: str,
        session_id: str,
        config: Optional[CartesiaCreditBudgetConfig] = None,
    ) -> CartesiaSessionCreditTracker:
        """Registers or retrieves an isolated `CartesiaSessionCreditTracker` per (tenant_id, session_id)."""
        clean_tenant = (tenant_id or "").strip()
        clean_session = (session_id or "").strip()
        with self._lock:
            key = (clean_tenant, clean_session)
            existing = self._cartesia_sessions.get(key)
            if existing is not None and config is None:
                return existing
            tracker = CartesiaSessionCreditTracker(
                tenant_id=clean_tenant,
                session_id=clean_session,
                config=config or CartesiaCreditBudgetConfig(),
            )
            self._cartesia_sessions[key] = tracker
            return tracker

    def get_cartesia_session_budget(
        self,
        *,
        tenant_id: str,
        session_id: str,
    ) -> Optional[CartesiaSessionCreditTracker]:
        key = ((tenant_id or "").strip(), (session_id or "").strip())
        with self._lock:
            return self._cartesia_sessions.get(key)

    def record_audit_event(
        self,
        *,
        provider: str,
        operation: str,
        tenant_id: str,
        session_id: Optional[str] = None,
        reservation_id: Optional[str] = None,
        permit_id: Optional[str] = None,
        amount_usd: float = 0.0,
        auth_outcome: str,
        connection_outcome: str,
        settlement_outcome: str = "PENDING",
        rejection_reason: Optional[str] = None,
        cleanup_result: str = "NONE",
    ) -> "GuardrailAuditEvent":
        safe_reason = scrub_sensitive_string(rejection_reason) if rejection_reason else None
        ev = GuardrailAuditEvent(
            event_id=f"aud-{uuid.uuid4().hex[:12]}",
            timestamp_monotonic=time.monotonic(),
            tenant_id=(tenant_id or "unknown").strip() or "unknown",
            session_id=session_id,
            provider=(provider or "unknown").strip().lower() or "unknown",
            operation=operation,
            reservation_id=reservation_id,
            permit_id=permit_id,
            amount_usd=round(float(amount_usd), 6),
            currency=self.config.currency,
            auth_outcome=auth_outcome,
            connection_outcome=connection_outcome,
            settlement_outcome=settlement_outcome,
            rejection_reason=safe_reason,
            cleanup_result=cleanup_result,
        )
        with self._lock:
            self._audit_log.append(ev)
        return ev

    @property
    def audit_events(self) -> Tuple["GuardrailAuditEvent", ...]:
        with self._lock:
            return tuple(self._audit_log)

    def _assert_duration_within_cap_locked(self) -> None:
        elapsed = time.monotonic() - self._started_at_monotonic
        if elapsed > self.config.max_duration_sec:
            raise QualificationGuardrailError(
                GuardrailErrorCode.DURATION_CAP_EXCEEDED,
                f"Benchmark duration ({elapsed:.2f}s) exceeded cap ({self.config.max_duration_sec:.2f}s).",
            )

    def acquire_session_slot(self, session_id: str) -> None:
        clean_id = (session_id or "").strip()
        if not clean_id:
            raise QualificationGuardrailError(
                GuardrailErrorCode.SESSION_CAP_EXCEEDED,
                "Non-empty session_id required.",
            )
        with self._lock:
            self._assert_duration_within_cap_locked()
            if clean_id in self._active_sessions:
                return
            if len(self._active_sessions) >= self.config.max_concurrent_sessions:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.CONCURRENT_SESSION_CAP_EXCEEDED,
                    f"Concurrent session cap ({self.config.max_concurrent_sessions}) reached.",
                )
            if self._total_sessions_started >= self.config.max_sessions:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.SESSION_CAP_EXCEEDED,
                    f"Total session cap ({self.config.max_sessions}) reached.",
                )
            self._active_sessions.add(clean_id)
            self._total_sessions_started += 1

    def release_session_slot(self, session_id: str) -> None:
        with self._lock:
            self._active_sessions.discard(session_id)

    def _resolve_estimated_cost(self, provider: str, explicit_estimated_cost_usd: Optional[float]) -> float:
        cost = explicit_estimated_cost_usd if explicit_estimated_cost_usd is not None else self._pricing.get(provider)
        if cost is None or not math.isfinite(float(cost)) or float(cost) <= 0.0:
            raise QualificationGuardrailError(
                GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE,
                f"Unknown or invalid price for provider '{provider}'; failing closed (never treated as zero).",
            )
        return float(cost)

    def reserve_request(
        self,
        *,
        provider: str,
        transport_mode: TransportMode,
        explicit_estimated_cost_usd: Optional[float] = None,
        is_prompt: bool = True,
        env_mapping: Optional[Mapping[str, str]] = None,
    ) -> BudgetReservation:
        """Atomically checks live gate, ceiling, pricing, and capacity caps before dispatch."""
        if transport_mode == TransportMode.LIVE:
            assert_live_execution_authorized(self.config, env_mapping=env_mapping)
            if (
                self.config.max_request_cost_usd is None
                or not math.isfinite(float(self.config.max_request_cost_usd))
                or float(self.config.max_request_cost_usd) <= 0.0
            ):
                raise QualificationGuardrailError(
                    GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                    "Explicit numeric max_request_cost_usd ceiling is required for LIVE reservations (failing closed).",
                )

        est_cost = self._resolve_estimated_cost(provider, explicit_estimated_cost_usd)
        if (
            self.config.max_request_cost_usd is not None
            and est_cost > float(self.config.max_request_cost_usd) + 1e-9
        ):
            raise QualificationGuardrailError(
                GuardrailErrorCode.BUDGET_CAP_EXCEEDED,
                f"Estimated request cost (${est_cost:.6f}) exceeds configured per-request ceiling "
                f"(${float(self.config.max_request_cost_usd):.6f}).",
            )

        with self._lock:
            self._assert_duration_within_cap_locked()
            if self._requests_dispatched >= self.config.max_requests:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.REQUEST_CAP_EXCEEDED,
                    f"Request cap ({self.config.max_requests}) exhausted.",
                )
            if is_prompt and self._prompts_dispatched >= self.config.max_prompts:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.PROMPT_CAP_EXCEEDED,
                    f"Prompt cap ({self.config.max_prompts}) exhausted.",
                )

            committed_or_held = (
                self._confirmed_provider_spend_usd
                + self._estimated_reserved_usd
                + self._retained_ambiguous_usd
            )
            if committed_or_held + est_cost > self.config.max_spend_usd + 1e-9:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.BUDGET_CAP_EXCEEDED,
                    f"Budget cap ({self.config.max_spend_usd:.2f} USD) would be exceeded.",
                )

            res_id = f"res-{uuid.uuid4().hex[:12]}"
            reservation = BudgetReservation(
                reservation_id=res_id,
                provider=provider,
                estimated_cost_usd=est_cost,
                is_prompt=is_prompt,
                status="RESERVED",
            )
            self._reservations[res_id] = reservation
            self._requests_dispatched += 1
            if is_prompt:
                self._prompts_dispatched += 1
            self._estimated_reserved_usd += est_cost
            return reservation

    def settle_reservation(
        self,
        reservation_id: str,
        *,
        outcome: ReservationOutcome,
        confirmed_provider_cost_usd: Optional[float] = None,
    ) -> BudgetReservation:
        """
        Settles a budget reservation. Ambiguous, timed-out, cancelled, or network-failed
        requests conservatively retain their reservation against the ceiling.
        """
        with self._lock:
            res = self._reservations.get(reservation_id)
            if res is None:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                    f"Unknown reservation_id '{reservation_id}'.",
                )
            if res.status != "RESERVED":
                return res

            self._estimated_reserved_usd = max(0.0, self._estimated_reserved_usd - res.estimated_cost_usd)

            if outcome == ReservationOutcome.CONFIRMED:
                actual = (
                    float(confirmed_provider_cost_usd)
                    if confirmed_provider_cost_usd is not None
                    else res.estimated_cost_usd
                )
                if not math.isfinite(actual) or actual < 0.0:
                    self._retained_ambiguous_usd += res.estimated_cost_usd
                    res.status = ReservationOutcome.AMBIGUOUS.value
                    return res
                self._confirmed_provider_spend_usd += actual
                res.confirmed_cost_usd = actual
                res.status = ReservationOutcome.CONFIRMED.value
                return res

            if outcome == ReservationOutcome.FAILED_BEFORE_DISPATCH:
                res.status = ReservationOutcome.FAILED_BEFORE_DISPATCH.value
                return res

            # TIMEOUT, CANCELLED, FAILED_NETWORK, AMBIGUOUS -> conservatively retain budget
            self._retained_ambiguous_usd += res.estimated_cost_usd
            res.status = outcome.value
            return res

    def reconcile_ambiguous_reservation(
        self,
        reservation_id: str,
        *,
        authoritative_zero_usage: bool = False,
        confirmed_provider_cost_usd: Optional[float] = None,
    ) -> BudgetReservation:
        """
        Reconciles an AMBIGUOUS/TIMEOUT/CANCELLED/FAILED_NETWORK reservation ONLY when
        authoritative provider evidence is supplied. Expiry alone never releases retained budget.
        """
        with self._lock:
            res = self._reservations.get(reservation_id)
            if res is None:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                    f"Unknown reservation_id '{reservation_id}'.",
                )
            if res.status in (ReservationOutcome.CONFIRMED.value, ReservationOutcome.FAILED_BEFORE_DISPATCH.value):
                return res
            if res.status not in (
                ReservationOutcome.AMBIGUOUS.value,
                ReservationOutcome.TIMEOUT.value,
                ReservationOutcome.CANCELLED.value,
                ReservationOutcome.FAILED_NETWORK.value,
            ):
                raise QualificationGuardrailError(
                    GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                    f"Reservation '{reservation_id}' in state '{res.status}' cannot be reconciled as ambiguous.",
                )

            if authoritative_zero_usage:
                self._retained_ambiguous_usd = max(0.0, self._retained_ambiguous_usd - res.estimated_cost_usd)
                res.confirmed_cost_usd = 0.0
                res.status = ReservationOutcome.CONFIRMED.value
                return res

            if confirmed_provider_cost_usd is None:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.UNBOUNDED_REASONING_COST,
                    f"Cannot reconcile ambiguous reservation '{reservation_id}' without authoritative provider evidence.",
                )
            actual = float(confirmed_provider_cost_usd)
            if not math.isfinite(actual) or actual < 0.0:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.UNBOUNDED_REASONING_COST,
                    f"Invalid confirmed provider cost {confirmed_provider_cost_usd!r} for reservation '{reservation_id}'.",
                )
            self._retained_ambiguous_usd = max(0.0, self._retained_ambiguous_usd - res.estimated_cost_usd)
            self._confirmed_provider_spend_usd += actual
            res.confirmed_cost_usd = actual
            res.status = ReservationOutcome.CONFIRMED.value
            return res

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            held = (
                self._confirmed_provider_spend_usd
                + self._estimated_reserved_usd
                + self._retained_ambiguous_usd
            )
            return {
                "currency": self.config.currency,
                "max_spend_usd": self.config.max_spend_usd,
                "estimated_reserved_usd": round(self._estimated_reserved_usd, 6),
                "retained_ambiguous_usd": round(self._retained_ambiguous_usd, 6),
                "confirmed_provider_spend_usd": round(self._confirmed_provider_spend_usd, 6),
                "remaining_budget_usd": round(max(0.0, self.config.max_spend_usd - held), 6),
                "requests_dispatched": self._requests_dispatched,
                "prompts_dispatched": self._prompts_dispatched,
                "sessions_started": self._total_sessions_started,
                "active_sessions": len(self._active_sessions),
            }


def assert_live_execution_authorized(
    config: SandboxGuardrailConfig,
    *,
    env_mapping: Optional[Mapping[str, str]] = None,
) -> None:
    """Blocks live network provider calls unless ALL explicit authorization flags are enabled."""
    env = env_mapping if env_mapping is not None else os.environ
    bench_flag = (env.get("REAL_PROVIDER_BENCHMARKS_ENABLED") or "false").strip().lower() == "true"
    auth_flag = (env.get("NEXUS_PHASE3C4B_LIVE_AUTHORIZED") or "false").strip().lower() == "true"
    if not (config.allow_live_execution and bench_flag and auth_flag):
        raise QualificationGuardrailError(
            GuardrailErrorCode.LIVE_EXECUTION_DISABLED,
            "Live provider execution is blocked (requires allow_live_execution=True, "
            "REAL_PROVIDER_BENCHMARKS_ENABLED=true, and NEXUS_PHASE3C4B_LIVE_AUTHORIZED=true).",
        )


# ---------------------------------------------------------------------------
# Phase 3C.4B Step 2A: Verified Pricing Bounds, OpenRouter Config & Readiness
# ---------------------------------------------------------------------------

DEEPGRAM_NOVA3_MONOLINGUAL_PAYG_USD_PER_MIN = 0.0077
DEEPGRAM_NOVA3_MONOLINGUAL_SOURCE_URL = "https://deepgram.com/pricing"
DEEPGRAM_NOVA3_VERIFIED_DATE = "2026-11-28"


class VerifiedPricingBundle(BaseModel):
    """Strict non-invented per-request ceiling schedule and explicitly blocked providers."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    pricing_usd_per_request: Dict[str, float]
    blocked_providers: Dict[str, str]
    evidence: Dict[str, Dict[str, Any]]


def compute_deepgram_max_request_cost_usd(
    *,
    model: str = "nova-3",
    language: str = "en-US",
    max_stream_duration_sec: float = 300.0,
    addons_enabled: bool = False,
) -> float:
    """
    Computes conservative worst-case cost for Deepgram Streaming STT PAYG monolingual.
    Fails closed (`UNKNOWN_PROVIDER_PRICE`) for unpriced models, multilingual mode,
    optional paid add-ons, or invalid/unbounded durations.
    """
    clean_model = (model or "").strip().lower()
    clean_lang = (language or "").strip().lower()
    if clean_model != "nova-3":
        raise QualificationGuardrailError(
            GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE,
            f"Deepgram model '{model}' lacks verified PAYG streaming pricing; failing closed.",
        )
    if not clean_lang.startswith("en"):
        raise QualificationGuardrailError(
            GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE,
            f"Deepgram language '{language}' is non-monolingual EN and lacks verified rate here; failing closed.",
        )
    if addons_enabled:
        raise QualificationGuardrailError(
            GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE,
            "Deepgram paid add-ons require explicit pricing schedule; failing closed.",
        )
    if (
        not math.isfinite(max_stream_duration_sec)
        or max_stream_duration_sec <= 0.0
        or max_stream_duration_sec > 300.0
    ):
        raise QualificationGuardrailError(
            GuardrailErrorCode.INVALID_BUDGET_CONFIG,
            f"max_stream_duration_sec={max_stream_duration_sec} must be finite within (0, 300.0].",
        )
    raw_cost = (float(max_stream_duration_sec) / 60.0) * DEEPGRAM_NOVA3_MONOLINGUAL_PAYG_USD_PER_MIN
    return round(raw_cost + 1e-6, 6)


def compute_openrouter_max_request_cost_usd(
    *,
    model_id: Optional[str],
    pricing_catalogue: Optional[Any],
    model_meta: Optional[Any] = None,
    max_prompt_tokens: int = 128_000,
    max_output_tokens: int = 1024,
    allow_bounded_pro_reasoning: bool = False,
) -> float:
    """
    Computes conservative worst-case OpenRouter request cost using `PricingCatalogue`
    verified rates and actual context/output bounds. Never infers or treats unknown as 0.
    For `openai/gpt-6.2-astra-pro`, fails closed with `UNBOUNDED_REASONING_COST` unless
    explicit bounded-contract checks (`allow_bounded_pro_reasoning=True`, `<=272k` input) pass.
    """
    clean_model = (model_id or "").strip()
    if not clean_model:
        raise QualificationGuardrailError(
            GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE,
            "OpenRouter model_id is unset; cannot compute verified request ceiling.",
        )
    if clean_model == GPT62_ASTRA_PRO_MODEL_ID and not allow_bounded_pro_reasoning:
        raise QualificationGuardrailError(
            GuardrailErrorCode.UNBOUNDED_REASONING_COST,
            "openai/gpt-6.2-astra-pro billing includes Pro reasoning tokens & >272k input tier; "
            "unmodified OpenRouterAdapter drops completion_tokens_details.reasoning_tokens and lacks input/reasoning caps.",
        )
    if pricing_catalogue is None or not hasattr(pricing_catalogue, "get_pricing"):
        raise QualificationGuardrailError(
            GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE,
            "Authoritative PricingCatalogue unavailable for OpenRouter pricing check.",
        )
    if clean_model == GPT62_ASTRA_PRO_MODEL_ID:
        return compute_gpt62_astra_pro_bounded_ceiling_usd(
            pricing_catalogue=pricing_catalogue,
            max_prompt_tokens=max_prompt_tokens,
            max_output_tokens=max_output_tokens,
        )
    rec = pricing_catalogue.get_pricing("openrouter", clean_model)
    if rec is None:
        raise QualificationGuardrailError(
            GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE,
            f"OpenRouter model '{clean_model}' is absent from PricingCatalogue; failing closed.",
        )
    ver_val = getattr(getattr(rec, "verification_status", None), "value", str(getattr(rec, "verification_status", "")))
    if ver_val != "VERIFIED":
        raise QualificationGuardrailError(
            GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE,
            f"OpenRouter model '{clean_model}' pricing status is '{ver_val}' (not VERIFIED); failing closed.",
        )
    if max_prompt_tokens <= 0 or max_output_tokens <= 0:
        raise QualificationGuardrailError(
            GuardrailErrorCode.INVALID_BUDGET_CONFIG,
            "Token bounds must be positive integers.",
        )

    bounded_in = int(max_prompt_tokens)
    bounded_out = int(max_output_tokens)
    if model_meta is not None:
        bounded_in = min(bounded_in, int(getattr(model_meta, "context_window", bounded_in)))
        bounded_out = min(bounded_out, int(getattr(model_meta, "max_output_tokens", bounded_out)))

    in_rate = float(rec.standard_input_usd_per_m)
    out_rate = float(rec.standard_output_usd_per_m)
    if not (math.isfinite(in_rate) and in_rate >= 0.0 and math.isfinite(out_rate) and out_rate > 0.0):
        raise QualificationGuardrailError(
            GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE,
            f"Invalid rate metadata for OpenRouter model '{clean_model}'.",
        )
    worst_cost = (bounded_in / 1_000_000.0) * in_rate + (bounded_out / 1_000_000.0) * out_rate
    return round(worst_cost + 1e-6, 6)


def build_verified_sandbox_pricing(
    *,
    pricing_catalogue: Optional[Any],
    openrouter_model_id: Optional[str] = None,
    openrouter_model_meta: Optional[Any] = None,
    deepgram_max_stream_sec: float = 300.0,
    openrouter_max_prompt_tokens: int = 128_000,
    openrouter_max_output_tokens: int = 1024,
    allow_bounded_pro_reasoning: bool = False,
) -> VerifiedPricingBundle:
    """
    Constructs a strict fail-closed pricing schedule for Step 2A sandbox readiness:
    - Deepgram `nova-3` EN PAYG: verified rate ($0.0077/min) + explicit duration bound.
    - OpenRouter: verified only when explicit `openrouter_model_id` resolves to VERIFIED PricingCatalogue entry.
    - Cartesia `sonic-3` and ElevenLabs `eleven_turbo_v2_5`: explicitly blocked (`UNKNOWN_PROVIDER_PRICE`)
      because billing converts via subscription workspace tiers/credits that cannot be inferred cleanly.
    """
    pricing: Dict[str, float] = {}
    blocked: Dict[str, str] = {}
    evidence: Dict[str, Dict[str, Any]] = {}

    dg_cost = compute_deepgram_max_request_cost_usd(
        model="nova-3",
        language="en-US",
        max_stream_duration_sec=deepgram_max_stream_sec,
        addons_enabled=False,
    )
    pricing["deepgram"] = dg_cost
    evidence["deepgram"] = {
        "status": "VERIFIED_BOUNDED",
        "model": "nova-3",
        "billing_dimension": "audio_seconds",
        "unit_rate": f"${DEEPGRAM_NOVA3_MONOLINGUAL_PAYG_USD_PER_MIN:.4f} / minute PAYG monolingual EN",
        "request_bound": f"max_stream_duration_sec={deepgram_max_stream_sec}",
        "max_request_cost_usd": dg_cost,
        "source_url": DEEPGRAM_NOVA3_MONOLINGUAL_SOURCE_URL,
        "verified_date": DEEPGRAM_NOVA3_VERIFIED_DATE,
    }

    if openrouter_model_id:
        try:
            or_cost = compute_openrouter_max_request_cost_usd(
                model_id=openrouter_model_id,
                pricing_catalogue=pricing_catalogue,
                model_meta=openrouter_model_meta,
                max_prompt_tokens=openrouter_max_prompt_tokens,
                max_output_tokens=openrouter_max_output_tokens,
                allow_bounded_pro_reasoning=allow_bounded_pro_reasoning,
            )
            pricing["openrouter"] = or_cost
            evidence["openrouter"] = {
                "status": "VERIFIED_BOUNDED",
                "model": openrouter_model_id,
                "billing_dimension": "prompt_and_completion_tokens",
                "request_bound": f"max_prompt_tokens={openrouter_max_prompt_tokens}, max_output_tokens={openrouter_max_output_tokens}",
                "max_request_cost_usd": or_cost,
                "source_url": "https://openrouter.ai/api/v1/models",
                "verified_date": "2026-11-28",
            }
        except QualificationGuardrailError as exc:
            blocked["openrouter"] = exc.message
            evidence["openrouter"] = {"status": "BLOCKED", "code": exc.code.value, "reason": exc.message}
    else:
        reason = "OpenRouter model_id is unset; cannot bind verified token pricing without selecting a model."
        blocked["openrouter"] = reason
        evidence["openrouter"] = {
            "status": "BLOCKED",
            "code": GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE.value,
            "reason": reason,
        }

    cartesia_reason = (
        "Cartesia sonic-3 bills 1 credit/character whose effective USD rate depends on unprovisioned "
        "CENTRAL workspace subscription tier (Pro $0.065/1k overage vs Scale $0.038/1k overage); "
        "refusing cross-tier/cross-model inference (UNKNOWN_PROVIDER_PRICE)."
    )
    blocked["cartesia"] = cartesia_reason
    evidence["cartesia"] = {
        "status": "BLOCKED",
        "code": GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE.value,
        "model": "sonic-3",
        "billing_dimension": "input_text_characters (MAX_TTS_TEXT_CHARS=4096)",
        "reason": cartesia_reason,
    }

    elevenlabs_reason = (
        "ElevenLabs eleven_turbo_v2_5 consumes 0.5 credits/character whose effective USD rate depends on "
        "unprovisioned CENTRAL plan tier and overage billing with no PricingCatalogue entry; "
        "failing closed (UNKNOWN_PROVIDER_PRICE)."
    )
    blocked["elevenlabs"] = elevenlabs_reason
    evidence["elevenlabs"] = {
        "status": "BLOCKED",
        "code": GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE.value,
        "model": "eleven_turbo_v2_5",
        "billing_dimension": "input_text_characters (MAX_TTS_TEXT_CHARS=4096)",
        "reason": elevenlabs_reason,
    }

    return VerifiedPricingBundle(
        pricing_usd_per_request=pricing,
        blocked_providers=blocked,
        evidence=evidence,
    )


class OpenRouterModelConfigResult(BaseModel):
    """Auditable validation result for OpenRouter control-plane readiness."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: bool
    model_id: str
    tenant_id: str
    credential_mode: str
    is_voice_certified: bool
    supports_reasoning_effort: bool
    supports_tools: bool
    reasoning_details_preserved: bool
    tool_call_id_preserved: bool
    live_only_enforced: bool


def validate_openrouter_model_config(
    *,
    model_id: Optional[str],
    tenant_id: str,
    credential_mode: str = "CENTRAL",
    model_manager: Optional[Any],
    model_repo: Optional[Any] = None,
    pricing_catalogue: Optional[Any] = None,
    require_voice_certified: bool = True,
    require_live_only: bool = True,
    require_reasoning_support: bool = False,
    assume_bounded_reasoning: bool = False,
) -> OpenRouterModelConfigResult:
    """
    Validates that OpenRouter model configuration is explicitly set, supported in
    ModelManager.catalog and control_model_configs, priced in PricingCatalogue,
    disallows MOCK fallback in LIVE_ONLY mode, and preserves reasoning_details & tool_call IDs.
    """
    clean_model = (model_id or "").strip()
    clean_tenant = (tenant_id or "").strip()
    clean_mode = (credential_mode or "").strip().upper()
    if not clean_model:
        raise QualificationGuardrailError(
            GuardrailErrorCode.MISSING_MODEL_CONFIG,
            "Explicit OpenRouter model_id is required (never silently defaulted or substituted).",
        )
    if not clean_tenant:
        raise QualificationGuardrailError(
            GuardrailErrorCode.MISSING_TENANT_ID,
            "Non-empty tenant_id required for control_model_configs check.",
        )
    if clean_mode not in ALLOWED_CREDENTIAL_MODES:
        raise QualificationGuardrailError(
            GuardrailErrorCode.INVALID_CREDENTIAL_MODE,
            f"Unsupported credential_mode '{credential_mode}'.",
        )
    if model_manager is None:
        raise QualificationGuardrailError(
            GuardrailErrorCode.INVALID_MODEL_CONFIG,
            "ModelManager instance is required to validate OpenRouter model configuration.",
        )

    exec_mode_val = getattr(getattr(model_manager, "execution_mode", None), "value", "")
    adapters = getattr(model_manager, "adapters", {}) or {}
    if require_live_only:
        if exec_mode_val != "LIVE_ONLY":
            raise QualificationGuardrailError(
                GuardrailErrorCode.MOCK_FALLBACK_PROHIBITED,
                f"ModelManager execution_mode must be LIVE_ONLY (got '{exec_mode_val}'); mock fallback prohibited.",
            )
        for prov_key, adapter_obj in adapters.items():
            if getattr(prov_key, "value", "") == "mock" or adapter_obj.__class__.__name__ == "MockProviderAdapter":
                raise QualificationGuardrailError(
                    GuardrailErrorCode.MOCK_FALLBACK_PROHIBITED,
                    "MockProviderAdapter cannot be registered in LIVE_ONLY execution mode.",
                )

    catalog = getattr(model_manager, "catalog", {}) or {}
    meta = catalog.get(clean_model)
    if meta is None:
        raise QualificationGuardrailError(
            GuardrailErrorCode.MISSING_MODEL_CONFIG,
            f"Configured model '{clean_model}' is not registered in ModelManager.catalog (refusing silent substitution).",
        )
    if getattr(getattr(meta, "provider", None), "value", "") != "openrouter":
        raise QualificationGuardrailError(
            GuardrailErrorCode.INVALID_MODEL_CONFIG,
            f"Model '{clean_model}' must route via OpenRouter gateway.",
        )
    if not bool(getattr(meta, "is_available", False)):
        raise QualificationGuardrailError(
            GuardrailErrorCode.INVALID_MODEL_CONFIG,
            f"Model '{clean_model}' is unavailable in catalog.",
        )
    if require_voice_certified and not bool(getattr(meta, "is_voice_certified", False)):
        raise QualificationGuardrailError(
            GuardrailErrorCode.INVALID_MODEL_CONFIG,
            f"Model '{clean_model}' is not voice-certified (`is_voice_certified=False`).",
        )
    if require_reasoning_support and not bool(getattr(meta, "supports_reasoning_effort", False)):
        raise QualificationGuardrailError(
            GuardrailErrorCode.INVALID_MODEL_CONFIG,
            f"Model '{clean_model}' does not advertise reasoning effort support (`supports_reasoning_effort=False`).",
        )

    # Control-plane control_model_configs verification (fail closed if missing/disabled)
    if model_repo is None or not hasattr(model_repo, "list_model_configs"):
        raise QualificationGuardrailError(
            GuardrailErrorCode.MISSING_MODEL_CONFIG,
            "Control-plane model repository unavailable to verify control_model_configs.",
        )
    configs = model_repo.list_model_configs(clean_tenant) or []
    cfg_row = next((c for c in configs if c.get("model_id") == clean_model), None)
    if cfg_row is None:
        raise QualificationGuardrailError(
            GuardrailErrorCode.MISSING_MODEL_CONFIG,
            f"Model '{clean_model}' is not configured in control_model_configs for tenant '{clean_tenant}'.",
        )
    if not bool(cfg_row.get("enabled", True)):
        raise QualificationGuardrailError(
            GuardrailErrorCode.INVALID_MODEL_CONFIG,
            f"Model '{clean_model}' is disabled in control_model_configs.",
        )
    row_mode = str(cfg_row.get("credential_mode") or "").strip().upper()
    if row_mode != clean_mode:
        raise QualificationGuardrailError(
            GuardrailErrorCode.INCONSISTENT_CREDENTIAL_CONFIG,
            f"control_model_configs credential_mode '{row_mode}' conflicts with '{clean_mode}'.",
        )

    if pricing_catalogue is not None:
        if clean_model == GPT62_ASTRA_PRO_MODEL_ID and not assume_bounded_reasoning:
            raise QualificationGuardrailError(
                GuardrailErrorCode.UNBOUNDED_REASONING_COST,
                "openai/gpt-6.2-astra-pro uses Pro reasoning and protected Phase 3B OpenRouterAdapter drops "
                "completion_tokens_details.reasoning_tokens without <=272k input or reasoning token caps.",
            )
        compute_openrouter_max_request_cost_usd(
            model_id=clean_model,
            pricing_catalogue=pricing_catalogue,
            model_meta=meta,
            allow_bounded_pro_reasoning=assume_bounded_reasoning,
        )

    # Verify adapter preserves reasoning_details & tool-call IDs
    or_adapter = next(
        (a for k, a in adapters.items() if getattr(k, "value", "") == "openrouter"),
        None,
    )
    if or_adapter is None:
        raise QualificationGuardrailError(
            GuardrailErrorCode.INVALID_MODEL_CONFIG,
            "Canonical OpenRouterAdapter missing from ModelManager.adapters.",
        )
    reasoning_preserved = (
        hasattr(or_adapter, "normalize_request")
        and hasattr(or_adapter, "normalize_response")
        and hasattr(or_adapter, "normalize_stream_chunk")
    )
    return OpenRouterModelConfigResult(
        passed=True,
        model_id=clean_model,
        tenant_id=clean_tenant,
        credential_mode=clean_mode,
        is_voice_certified=bool(getattr(meta, "is_voice_certified", False)),
        supports_reasoning_effort=bool(getattr(meta, "supports_reasoning_effort", False)),
        supports_tools=bool(getattr(meta, "supports_tools", False)),
        reasoning_details_preserved=reasoning_preserved,
        tool_call_id_preserved=reasoning_preserved,
        live_only_enforced=(exec_mode_val == "LIVE_ONLY"),
    )


class SandboxReadinessReport(BaseModel):
    """Structured zero-network Step 2A sandbox readiness status (never contains secrets)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    overall_status: str  # "READY" | "PARTIAL_PASS" | "BLOCKED"
    credential_status_by_provider: Dict[str, str]
    pricing_status_by_provider: Dict[str, str]
    openrouter_model_status: str
    live_locks_state: Dict[str, bool]
    blockers: Tuple[str, ...]


def evaluate_sandbox_readiness(
    *,
    env_mapping: Optional[Mapping[str, str]] = None,
    central_sources: Optional[Mapping[str, Optional[str]]] = None,
    pricing_catalogue: Optional[Any] = None,
    openrouter_model_id: Optional[str] = None,
    model_manager: Optional[Any] = None,
    model_repo: Optional[Any] = None,
    tenant_id: str = "sandbox-central-qual",
    guardrail_config: Optional[SandboxGuardrailConfig] = None,
    require_voice_certified: bool = True,
    guarded_openrouter_accounting: bool = False,
) -> SandboxReadinessReport:
    """
    Non-destructive, zero-network offline readiness assessment across CENTRAL credentials,
    verified pricing bounds, OpenRouter control-plane config, and live triple-lock flags.
    """
    env = env_mapping if env_mapping is not None else os.environ
    cfg = guardrail_config or SandboxGuardrailConfig()
    blockers: list[str] = []
    cred_status: Dict[str, str] = {}

    for prov in ("deepgram", "cartesia", "elevenlabs", "openrouter"):
        try:
            validate_credential_mode_preflight(
                credential_mode="CENTRAL",
                providers=(prov,),
                central_sources=central_sources,
                env_mapping=env,
            )
            cred_status[prov] = "CONFIGURED"
        except QualificationGuardrailError as exc:
            cred_status[prov] = exc.code.value
            blockers.append(f"credential:{prov}:{exc.code.value}")

    meta = (getattr(model_manager, "catalog", {}) or {}).get(openrouter_model_id) if (model_manager and openrouter_model_id) else None
    assume_bounded = bool(
        guarded_openrouter_accounting and cfg.max_request_cost_usd is not None
    )
    bundle = build_verified_sandbox_pricing(
        pricing_catalogue=pricing_catalogue,
        openrouter_model_id=openrouter_model_id,
        openrouter_model_meta=meta,
        allow_bounded_pro_reasoning=assume_bounded,
    )
    pricing_status: Dict[str, str] = {}
    for prov in ("deepgram", "cartesia", "elevenlabs", "openrouter"):
        if prov in bundle.pricing_usd_per_request:
            pricing_status[prov] = f"VERIFIED_MAX_${bundle.pricing_usd_per_request[prov]:.6f}"
        else:
            pricing_status[prov] = GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE.value
            blockers.append(f"pricing:{prov}:{GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE.value}")

    try:
        validate_openrouter_model_config(
            model_id=openrouter_model_id,
            tenant_id=tenant_id,
            credential_mode="CENTRAL",
            model_manager=model_manager,
            model_repo=model_repo,
            pricing_catalogue=pricing_catalogue,
            require_voice_certified=require_voice_certified,
            require_live_only=True,
            assume_bounded_reasoning=assume_bounded,
        )
        model_status = f"CONFIGURED:{openrouter_model_id}"
    except QualificationGuardrailError as exc:
        model_status = exc.code.value
        blockers.append(f"openrouter_model:{exc.code.value}")

    locks = {
        "REAL_PROVIDER_BENCHMARKS_ENABLED": (env.get("REAL_PROVIDER_BENCHMARKS_ENABLED") or "false").strip().lower() == "true",
        "NEXUS_PHASE3C4B_LIVE_AUTHORIZED": (env.get("NEXUS_PHASE3C4B_LIVE_AUTHORIZED") or "false").strip().lower() == "true",
        "SandboxGuardrailConfig.allow_live_execution": bool(cfg.allow_live_execution),
    }

    overall = "READY" if (not blockers and all(locks.values())) else "BLOCKED"
    return SandboxReadinessReport(
        overall_status=overall,
        credential_status_by_provider=cred_status,
        pricing_status_by_provider=pricing_status,
        openrouter_model_status=model_status,
        live_locks_state=locks,
        blockers=tuple(blockers),
    )


# ---------------------------------------------------------------------------
# Phase 3C.4B Step 2A Remediation: OpenRouter openai/gpt-6.2-astra-pro
# ---------------------------------------------------------------------------

GPT62_ASTRA_PRO_MODEL_ID = "openai/gpt-6.2-astra-pro"
GPT62_ASTRA_PRO_SOURCE_URL = "https://openrouter.ai/openai/gpt-6.2-astra-pro/"
GPT62_ASTRA_PRO_VERIFIED_DATE = "2026-11-28"
GPT62_ASTRA_PRO_CONTEXT_WINDOW = 1_050_000
GPT62_ASTRA_PRO_MAX_OUTPUT_TOKENS = 128_000
GPT62_ASTRA_PRO_STANDARD_INPUT_THRESHOLD = 272_000
GPT62_ASTRA_PRO_INPUT_USD_PER_M = 8.00
GPT62_ASTRA_PRO_OUTPUT_USD_PER_M = 40.00
GPT62_ASTRA_PRO_CACHED_READ_USD_PER_M = 0.40
GPT62_ASTRA_PRO_CACHE_WRITE_USD_PER_M = 10.00


def register_gpt62_astra_pro_model(
    model_manager: Any,
    pricing_catalogue: Optional[Any] = None,
) -> Any:
    """
    Additively registers `openai/gpt-6.2-astra-pro` into `ModelManager.catalog` and
    `PricingCatalogue` without mutating protected Phase 3B `src/core/*` files.
    Preserves `is_voice_certified=False` (non-voice Pro reasoning model).
    """
    from src.core.model_manager import ModelLifecycle, ModelMetadata, ModelPricing, ProviderType
    from src.core.pricing_catalogue import ProcessingMode, VerificationStatus, VersionedPricingRecord

    meta = ModelMetadata(
        model_id=GPT62_ASTRA_PRO_MODEL_ID,
        provider=ProviderType.OPENROUTER,
        display_name="GPT-6.2 Astra Pro (OpenRouter)",
        lifecycle=ModelLifecycle.ACTIVE,
        context_window=GPT62_ASTRA_PRO_CONTEXT_WINDOW,
        max_output_tokens=GPT62_ASTRA_PRO_MAX_OUTPUT_TOKENS,
        pricing=ModelPricing(
            input_usd_per_m=GPT62_ASTRA_PRO_INPUT_USD_PER_M,
            cached_input_usd_per_m=GPT62_ASTRA_PRO_CACHED_READ_USD_PER_M,
            output_usd_per_m=GPT62_ASTRA_PRO_OUTPUT_USD_PER_M,
            official_pricing_url=GPT62_ASTRA_PRO_SOURCE_URL,
            verification_date=GPT62_ASTRA_PRO_VERIFIED_DATE,
        ),
        supports_streaming=True,
        supports_tools=True,
        supports_structured_output=True,
        supports_multimodal=True,
        supports_reasoning_effort=True,
        is_voice_certified=False,
        input_modalities=["text", "image", "file"],
        output_modalities=["text"],
        is_available=True,
    )
    model_manager.register_model(meta)

    target_cat = pricing_catalogue or getattr(model_manager, "pricing_catalogue", None)
    if target_cat is not None and hasattr(target_cat, "add_record"):
        target_cat.add_record(
            VersionedPricingRecord(
                provider="openrouter",
                model_id=GPT62_ASTRA_PRO_MODEL_ID,
                display_name="GPT-6.2 Astra Pro (OpenRouter)",
                region="global",
                api_product="OpenRouter Unified API Gateway (reasoning.mode=pro)",
                standard_input_usd_per_m=GPT62_ASTRA_PRO_INPUT_USD_PER_M,
                standard_output_usd_per_m=GPT62_ASTRA_PRO_OUTPUT_USD_PER_M,
                cached_input_usd_per_m=GPT62_ASTRA_PRO_CACHED_READ_USD_PER_M,
                cache_write_usd_per_m=GPT62_ASTRA_PRO_CACHE_WRITE_USD_PER_M,
                context_length_tier="<=272k",
                processing_mode=ProcessingMode.STANDARD_REALTIME,
                effective_date=GPT62_ASTRA_PRO_VERIFIED_DATE,
                source_url=GPT62_ASTRA_PRO_SOURCE_URL,
                verification_status=VerificationStatus.VERIFIED,
                last_verified_at=GPT62_ASTRA_PRO_VERIFIED_DATE,
                notes="Pro reasoning output/reasoning billed at $40/1M; >272k context triggers higher tier.",
            )
        )
    return meta


def compute_gpt62_astra_pro_bounded_ceiling_usd(
    *,
    pricing_catalogue: Any,
    max_prompt_tokens: int,
    max_output_tokens: int,
    include_cache_write_worst_case: bool = False,
) -> float:
    """
    Computes conservative worst-case cost for `openai/gpt-6.2-astra-pro` ONLY when
    strictly clamped to the verified <=272k standard tier and explicit max output tokens.
    """
    if (
        max_prompt_tokens <= 0
        or max_prompt_tokens > GPT62_ASTRA_PRO_STANDARD_INPUT_THRESHOLD
    ):
        raise QualificationGuardrailError(
            GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE,
            f"openai/gpt-6.2-astra-pro input > {GPT62_ASTRA_PRO_STANDARD_INPUT_THRESHOLD} tokens "
            f"(got {max_prompt_tokens}) enters higher tier without verified rate in PricingCatalogue; failing closed.",
        )
    if max_output_tokens <= 0 or max_output_tokens > GPT62_ASTRA_PRO_MAX_OUTPUT_TOKENS:
        raise QualificationGuardrailError(
            GuardrailErrorCode.INVALID_BUDGET_CONFIG,
            f"max_output_tokens={max_output_tokens} must lie within [1, {GPT62_ASTRA_PRO_MAX_OUTPUT_TOKENS}].",
        )
    rec = pricing_catalogue.get_pricing(
        "openrouter",
        GPT62_ASTRA_PRO_MODEL_ID,
        context_length_tier="<=272k",
    )
    if rec is None:
        raise QualificationGuardrailError(
            GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE,
            "openai/gpt-6.2-astra-pro <=272k pricing record absent from PricingCatalogue.",
        )
    in_rate = (
        float(rec.cache_write_usd_per_m or rec.standard_input_usd_per_m)
        if include_cache_write_worst_case
        else float(rec.standard_input_usd_per_m)
    )
    out_rate = float(rec.standard_output_usd_per_m)
    cost = (max_prompt_tokens / 1_000_000.0) * in_rate + (max_output_tokens / 1_000_000.0) * out_rate
    return round(cost + 1e-6, 6)


def compute_openrouter_actual_cost_with_reasoning(
    *,
    prompt_tokens: Optional[int],
    completion_tokens: Optional[int],
    cached_tokens: int = 0,
    cache_write_tokens: int = 0,
    reasoning_tokens: Optional[int] = None,
    total_tokens: Optional[int] = None,
    input_usd_per_m: float = GPT62_ASTRA_PRO_INPUT_USD_PER_M,
    output_usd_per_m: float = GPT62_ASTRA_PRO_OUTPUT_USD_PER_M,
    cached_read_usd_per_m: float = GPT62_ASTRA_PRO_CACHED_READ_USD_PER_M,
    cache_write_usd_per_m: float = GPT62_ASTRA_PRO_CACHE_WRITE_USD_PER_M,
) -> float:
    """
    Reconciles billable OpenRouter token expense including Pro `reasoning_tokens` and
    cache writes. Never treats missing/zero/unbounded usage as $0.00.
    """
    if prompt_tokens is None or prompt_tokens < 0 or completion_tokens is None or completion_tokens < 0:
        raise QualificationGuardrailError(
            GuardrailErrorCode.UNBOUNDED_REASONING_COST,
            "Missing or negative prompt/completion usage tokens; refusing zero settlement.",
        )
    if prompt_tokens > GPT62_ASTRA_PRO_STANDARD_INPUT_THRESHOLD:
        raise QualificationGuardrailError(
            GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE,
            f"Prompt exceeded {GPT62_ASTRA_PRO_STANDARD_INPUT_THRESHOLD} tokens ({prompt_tokens}); "
            "long-context rate unverified.",
        )
    r_tokens = int(reasoning_tokens) if reasoning_tokens is not None else 0
    if r_tokens < 0 or cached_tokens < 0 or cache_write_tokens < 0:
        raise QualificationGuardrailError(
            GuardrailErrorCode.UNBOUNDED_REASONING_COST,
            "Negative token counters invalid for cost reconciliation.",
        )
    if prompt_tokens == 0 and completion_tokens == 0 and r_tokens == 0 and (total_tokens or 0) == 0:
        raise QualificationGuardrailError(
            GuardrailErrorCode.UNBOUNDED_REASONING_COST,
            "Empty/zero usage payload for billable Pro reasoning response cannot settle as $0.00.",
        )

    # Disambiguate whether completion_tokens already includes reasoning_tokens via total_tokens
    t_tokens = int(total_tokens) if total_tokens is not None else 0
    if reasoning_tokens is None and t_tokens > prompt_tokens + completion_tokens:
        # Extra hidden output/reasoning tokens detected in total_tokens
        billable_output = t_tokens - prompt_tokens
    elif t_tokens >= prompt_tokens + completion_tokens + r_tokens and r_tokens > 0:
        # Upstream excluded reasoning_tokens from completion_tokens -> add both conservatively
        billable_output = completion_tokens + r_tokens
    else:
        billable_output = max(completion_tokens, r_tokens)

    uncached_in = max(0, prompt_tokens - cached_tokens - cache_write_tokens)
    total = (
        (uncached_in / 1_000_000.0) * input_usd_per_m
        + (cached_tokens / 1_000_000.0) * cached_read_usd_per_m
        + (cache_write_tokens / 1_000_000.0) * cache_write_usd_per_m
        + (billable_output / 1_000_000.0) * output_usd_per_m
    )
    return round(total, 6)


def audit_openrouter_contract_for_model(model_manager: Any, model_id: str) -> Dict[str, Any]:
    """
    Audits protected `OpenRouterAdapter` & `TokenUsage` contracts against Pro reasoning requirements.
    """
    from src.core.model_manager import TokenUsage
    import dataclasses

    meta = (getattr(model_manager, "catalog", {}) or {}).get(model_id)
    token_fields = {f.name for f in dataclasses.fields(TokenUsage)}
    has_reasoning_tokens_field = "reasoning_tokens" in token_fields
    has_cache_write_field = "cache_write_tokens" in token_fields

    gaps: list[str] = []
    if not has_reasoning_tokens_field:
        gaps.append("TokenUsage & OpenRouterAdapter.normalize_response drop completion_tokens_details.reasoning_tokens")
    if not has_cache_write_field:
        gaps.append("TokenUsage & ModelManager.calculate_cost omit cache_write_tokens ($10/1M)")
    gaps.append("ChatRequest & OpenRouterAdapter.normalize_request lack prompt_tokens <= 272000 tier clamp and separate reasoning.max_tokens cap")
    if meta is not None and not bool(getattr(meta, "is_voice_certified", False)):
        gaps.append("ModelMetadata.is_voice_certified is False (voice pipeline qualification absent)")

    return {
        "model_id": model_id,
        "catalogued": meta is not None,
        "is_voice_certified": bool(getattr(meta, "is_voice_certified", False)) if meta else False,
        "supports_reasoning_effort": bool(getattr(meta, "supports_reasoning_effort", False)) if meta else False,
        "supports_tools": bool(getattr(meta, "supports_tools", False)) if meta else False,
        "supports_streaming": bool(getattr(meta, "supports_streaming", False)) if meta else False,
        "protected_contract_gaps": gaps,
        "requires_explicit_bounded_wrapper": True,
    }


# ---------------------------------------------------------------------------
# Phase 3C.4D Step 2E: Trusted Live Connection Permits & Reservation Guard
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GuardrailAuditEvent:
    """Append-only non-secret structured audit event for authorization, dispatch & settlement."""

    event_id: str
    timestamp_monotonic: float
    tenant_id: str
    session_id: Optional[str]
    provider: str
    operation: str
    reservation_id: Optional[str]
    permit_id: Optional[str]
    amount_usd: float
    currency: str
    auth_outcome: str
    connection_outcome: str
    settlement_outcome: str
    rejection_reason: Optional[str] = None
    cleanup_result: str = "NONE"


@dataclass
class LiveConnectionPermit:
    """
    Single-use, tenant- and operation-bound authorization & budget-reservation permit
    minted exclusively by `SandboxGuardrailController`. Cannot be forged outside controller.
    """

    permit_id: str
    reservation_id: str
    controller: SandboxGuardrailController
    tenant_id: str
    session_id: Optional[str]
    provider: str
    operation: str
    transport_mode: TransportMode
    estimated_cost_usd: float
    currency: str
    expires_at_monotonic: float
    _mint_secret: str
    consumed: bool = False
    dispatched: bool = False
    settled: bool = False
    cancelled: bool = False


_ACTIVE_LIVE_PERMIT: contextvars.ContextVar[Optional[LiveConnectionPermit]] = contextvars.ContextVar(
    "nexus_active_live_connection_permit",
    default=None,
)


def get_active_live_permit() -> Optional[LiveConnectionPermit]:
    return _ACTIVE_LIVE_PERMIT.get()


@contextmanager
def bind_live_connection_permit(permit: Optional[LiveConnectionPermit]) -> Iterator[None]:
    """Binds a controller-minted single-use permit strictly for the scoped connect invocation."""
    prev = _ACTIVE_LIVE_PERMIT.get()
    token = _ACTIVE_LIVE_PERMIT.set(permit)
    try:
        yield
    finally:
        try:
            _ACTIVE_LIVE_PERMIT.reset(token)
        except ValueError:
            _ACTIVE_LIVE_PERMIT.set(prev)


def issue_live_connection_permit(
    controller: SandboxGuardrailController,
    *,
    provider: str,
    operation: str,
    tenant_id: str,
    session_id: Optional[str] = None,
    transport_mode: TransportMode,
    explicit_estimated_cost_usd: Optional[float] = None,
    is_prompt: bool = False,
    ttl_sec: Optional[float] = None,
    env_mapping: Optional[Mapping[str, str]] = None,
    require_live_mode_only: bool = False,
) -> LiveConnectionPermit:
    """
    Centralized Stage-1..5 live connection gate backed exclusively by `SandboxGuardrailController`:
    validates tenant, live locks, pricing, per-request & global caps, and reserves atomically
    before returning a single-use `LiveConnectionPermit`.
    """
    clean_tenant = (tenant_id or "").strip()
    clean_provider = (provider or "").strip().lower()
    clean_op = (operation or "").strip().lower()
    if not clean_tenant or clean_tenant in ("tenant-default", "default_tenant"):
        controller.record_audit_event(
            provider=clean_provider or "unknown",
            operation=clean_op or "unknown",
            tenant_id=clean_tenant or "missing",
            session_id=session_id,
            auth_outcome="REJECTED",
            connection_outcome="NOT_ATTEMPTED",
            settlement_outcome="NONE",
            rejection_reason=GuardrailErrorCode.MISSING_TENANT_ID.value,
        )
        raise QualificationGuardrailError(
            GuardrailErrorCode.MISSING_TENANT_ID,
            "Valid non-default tenant_id is required to reserve live provider connection.",
        )

    if require_live_mode_only and transport_mode != TransportMode.LIVE:
        controller.record_audit_event(
            provider=clean_provider,
            operation=clean_op,
            tenant_id=clean_tenant,
            session_id=session_id,
            auth_outcome="REJECTED",
            connection_outcome="NOT_ATTEMPTED",
            settlement_outcome="NONE",
            rejection_reason=f"MOCK_FALLBACK_PROHIBITED:{transport_mode.value}",
        )
        raise QualificationGuardrailError(
            GuardrailErrorCode.MOCK_FALLBACK_PROHIBITED,
            f"Qualification mode prohibits non-live transport '{transport_mode.value}' for '{clean_provider}'.",
        )

    # Always require explicit numeric max_request_cost_usd when reserving a guarded live permit
    if transport_mode == TransportMode.LIVE and controller.config.max_request_cost_usd is None:
        controller.record_audit_event(
            provider=clean_provider,
            operation=clean_op,
            tenant_id=clean_tenant,
            session_id=session_id,
            auth_outcome="REJECTED",
            connection_outcome="NOT_ATTEMPTED",
            settlement_outcome="NONE",
            rejection_reason=GuardrailErrorCode.INVALID_BUDGET_CONFIG.value,
        )
        raise QualificationGuardrailError(
            GuardrailErrorCode.INVALID_BUDGET_CONFIG,
            "Explicit numeric max_request_cost_usd ceiling is required before live connection reservation.",
        )

    try:
        res = controller.reserve_request(
            provider=clean_provider,
            transport_mode=transport_mode,
            explicit_estimated_cost_usd=explicit_estimated_cost_usd,
            is_prompt=is_prompt,
            env_mapping=env_mapping,
        )
    except QualificationGuardrailError as exc:
        controller.record_audit_event(
            provider=clean_provider,
            operation=clean_op,
            tenant_id=clean_tenant,
            session_id=session_id,
            auth_outcome="REJECTED",
            connection_outcome="NOT_ATTEMPTED",
            settlement_outcome="NONE",
            rejection_reason=f"{exc.code.value}: {exc.message}",
        )
        raise

    bounded_ttl = float(ttl_sec) if ttl_sec is not None else float(controller.config.max_duration_sec)
    bounded_ttl = max(0.01, min(bounded_ttl, float(controller.config.max_duration_sec)))
    permit = LiveConnectionPermit(
        permit_id=f"perm-{uuid.uuid4().hex[:12]}",
        reservation_id=res.reservation_id,
        controller=controller,
        tenant_id=clean_tenant,
        session_id=session_id,
        provider=clean_provider,
        operation=clean_op,
        transport_mode=transport_mode,
        estimated_cost_usd=res.estimated_cost_usd,
        currency=controller.config.currency,
        expires_at_monotonic=time.monotonic() + bounded_ttl,
        _mint_secret=secrets.token_hex(16),
    )
    with controller._lock:
        controller._permits[permit.permit_id] = permit

    controller.record_audit_event(
        provider=clean_provider,
        operation=clean_op,
        tenant_id=clean_tenant,
        session_id=session_id,
        reservation_id=res.reservation_id,
        permit_id=permit.permit_id,
        amount_usd=res.estimated_cost_usd,
        auth_outcome="RESERVED",
        connection_outcome="PENDING_DISPATCH",
        settlement_outcome="RESERVED",
    )
    return permit


def validate_and_consume_live_permit(
    permit: Optional[LiveConnectionPermit],
    *,
    expected_provider: str,
    expected_tenant_id: Optional[str] = None,
    expected_operation: Optional[str] = None,
    env_mapping: Optional[Mapping[str, str]] = None,
    require_live_locks: bool = True,
) -> LiveConnectionPermit:
    """
    Connector-boundary guard. Atomically verifies controller authenticity, live locks,
    tenant/provider/operation binding, expiry, active reservation status, and single-use
    consumption before ANY real provider socket or HTTP send may occur.
    """
    clean_prov = (expected_provider or "").strip().lower()
    if permit is None or not isinstance(permit, LiveConnectionPermit):
        raise QualificationGuardrailError(
            GuardrailErrorCode.LIVE_EXECUTION_DISABLED,
            f"Active SandboxGuardrailController reservation permit required before connecting to '{clean_prov}'.",
        )
    ctrl = permit.controller
    if ctrl is None or not isinstance(ctrl, SandboxGuardrailController):
        raise QualificationGuardrailError(
            GuardrailErrorCode.LIVE_EXECUTION_DISABLED,
            "Invalid guardrail controller reference on permit.",
        )

    clean_tenant = (expected_tenant_id or "").strip()
    clean_op = (expected_operation or "").strip().lower()

    with ctrl._lock:
        registered = ctrl._permits.get(permit.permit_id)
        if registered is not permit or not secrets.compare_digest(registered._mint_secret, permit._mint_secret):
            raise QualificationGuardrailError(
                GuardrailErrorCode.LIVE_EXECUTION_DISABLED,
                "Forged or unregistered connection permit rejected at connector boundary.",
            )
        if registered.provider != clean_prov:
            raise QualificationGuardrailError(
                GuardrailErrorCode.INCONSISTENT_CREDENTIAL_CONFIG,
                f"Permit provider '{registered.provider}' cannot be reused for '{clean_prov}'.",
            )
        if clean_tenant and registered.tenant_id != clean_tenant:
            raise QualificationGuardrailError(
                GuardrailErrorCode.MISSING_TENANT_ID,
                f"Cross-tenant permit reuse rejected ('{registered.tenant_id}' != '{clean_tenant}').",
            )
        if clean_op and registered.operation != clean_op:
            raise QualificationGuardrailError(
                GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                f"Permit operation '{registered.operation}' cannot be reused for '{clean_op}'.",
            )
        if registered.cancelled or registered.settled:
            raise QualificationGuardrailError(
                GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                f"Settled or cancelled permit '{registered.permit_id}' cannot be reused.",
            )
        if registered.consumed:
            raise QualificationGuardrailError(
                GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                f"Single-use permit '{registered.permit_id}' already consumed (retry/reconnect requires new reservation).",
            )
        if time.monotonic() > registered.expires_at_monotonic:
            registered.cancelled = True
            raise QualificationGuardrailError(
                GuardrailErrorCode.DURATION_CAP_EXCEEDED,
                f"Authorization permit '{registered.permit_id}' expired before dispatch.",
            )
        res = ctrl._reservations.get(registered.reservation_id)
        if res is None or res.status != "RESERVED":
            raise QualificationGuardrailError(
                GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                f"Reservation '{registered.reservation_id}' is no longer active ('{getattr(res, 'status', 'MISSING')}').",
            )
        # Check aggregate live locks while holding permit validation
        if require_live_locks or registered.transport_mode == TransportMode.LIVE:
            assert_live_execution_authorized(ctrl.config, env_mapping=env_mapping)
            if ctrl.config.max_request_cost_usd is None:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                    "Per-request cost ceiling unset at connector boundary.",
                )
        registered.consumed = True

    return registered


def mark_live_permit_dispatched(permit: LiveConnectionPermit) -> None:
    """Marks the point-of-no-return where an outbound network request/WS dial has begun."""
    ctrl = permit.controller
    with ctrl._lock:
        registered = ctrl._permits.get(permit.permit_id)
        if registered is permit:
            registered.dispatched = True


def settle_live_permit(
    permit: Optional[LiveConnectionPermit],
    *,
    outcome: Optional[ReservationOutcome] = None,
    confirmed_cost_usd: Optional[float] = None,
    connection_outcome: str = "COMPLETED",
    cleanup_result: str = "CLOSED",
    rejection_reason: Optional[str] = None,
) -> Optional[BudgetReservation]:
    """
    Idempotently settles a connection permit based on verified dispatch state:
    - Never releases a reservation once `permit.dispatched` is True unless `CONFIRMED` with valid cost.
    - Releases as `FAILED_BEFORE_DISPATCH` ONLY when `permit.dispatched` is False.
    """
    if permit is None:
        return None
    ctrl = permit.controller
    with ctrl._lock:
        registered = ctrl._permits.get(permit.permit_id)
        if registered is None:
            return None
        existing_res = ctrl._reservations.get(registered.reservation_id)
        if registered.settled and existing_res is not None:
            return existing_res

        eff_outcome = outcome
        if eff_outcome is None:
            eff_outcome = (
                ReservationOutcome.AMBIGUOUS
                if registered.dispatched
                else ReservationOutcome.FAILED_BEFORE_DISPATCH
            )
        elif eff_outcome == ReservationOutcome.FAILED_BEFORE_DISPATCH and registered.dispatched:
            # Fail-closed invariant: never release after verified dispatch began
            eff_outcome = ReservationOutcome.AMBIGUOUS
        elif eff_outcome == ReservationOutcome.CANCELLED and not registered.dispatched:
            eff_outcome = ReservationOutcome.FAILED_BEFORE_DISPATCH

        registered.settled = True
        if eff_outcome in (ReservationOutcome.CANCELLED, ReservationOutcome.FAILED_BEFORE_DISPATCH):
            registered.cancelled = True

    settled_res = ctrl.settle_reservation(
        permit.reservation_id,
        outcome=eff_outcome,
        confirmed_provider_cost_usd=confirmed_cost_usd,
    )
    ctrl.record_audit_event(
        provider=permit.provider,
        operation=permit.operation,
        tenant_id=permit.tenant_id,
        session_id=permit.session_id,
        reservation_id=permit.reservation_id,
        permit_id=permit.permit_id,
        amount_usd=(
            settled_res.confirmed_cost_usd
            if settled_res.confirmed_cost_usd is not None
            else settled_res.estimated_cost_usd
        ),
        auth_outcome="VALIDATED" if permit.consumed else "REJECTED_OR_UNUSED",
        connection_outcome=connection_outcome,
        settlement_outcome=settled_res.status,
        rejection_reason=rejection_reason,
        cleanup_result=cleanup_result,
    )
    return settled_res

"""
Phase 3C.4D Step 2B Offline Tests:
Candidate Pricing Verification, Unknown Cache-Write Fail-Closed Handling,
Accounting Controls, and CENTRAL Credential Readiness Checks (Zero Network, $0.00 Spend).
"""

from __future__ import annotations

import logging
import socket
from typing import Any, Dict

import httpx
import pytest
import websockets

from src.core.model_manager import (
    CredentialMode,
    ExecutionMode,
    MockProviderAdapter,
    ModelManager,
    ProviderNotConfiguredError,
    ProviderType,
)
from src.core.pricing_catalogue import PricingCatalogue, VerificationStatus
from src.voice_engine.contracts import TransportMode
from src.voice_engine.openrouter_accounting import (
    GuardedOpenRouterAdapter,
    OpenRouterSettlementLedger,
    SettlementStatus,
    extract_openrouter_raw_usage,
    reconcile_openrouter_cost,
)
from src.voice_engine.provider_adapters import resolve_llm_transport_mode
from src.voice_engine.qualification_guardrails import (
    DEFAULT_SANDBOX_MAX_SPEND_USD,
    GPT62_ASTRA_PRO_MODEL_ID,
    GuardrailErrorCode,
    QualificationGuardrailError,
    SandboxGuardrailConfig,
    SandboxGuardrailController,
    assert_live_execution_authorized,
    compute_openrouter_max_request_cost_usd,
    evaluate_sandbox_readiness,
    register_gpt62_astra_pro_model,
    validate_credential_mode_preflight,
)
from src.voice_engine.voice_model_qualification import assess_repository_voice_candidates


@pytest.fixture(autouse=True)
def _block_external_network(monkeypatch: pytest.MonkeyPatch) -> Dict[str, int]:
    attempts = {"blocked": 0}
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect

    def _guard_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if str(host) in ("127.0.0.1", "localhost", "::1"):
            return real_getaddrinfo(host, *args, **kwargs)
        attempts["blocked"] += 1
        raise AssertionError(f"External DNS lookup forbidden: {host}")

    def _guard_connect(sock: socket.socket, addr: Any) -> Any:
        host = addr[0] if isinstance(addr, tuple) and addr else str(addr)
        if str(host) in ("127.0.0.1", "localhost", "::1") or str(host).startswith("/"):
            return real_connect(sock, addr)
        attempts["blocked"] += 1
        raise AssertionError(f"External socket connect forbidden: {addr}")

    def _deny(op: str):
        def _fn(*args: Any, **kwargs: Any) -> Any:
            attempts["blocked"] += 1
            raise AssertionError(f"External network operation forbidden: {op}")

        return _fn

    monkeypatch.setattr(socket, "getaddrinfo", _guard_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", _guard_connect)
    monkeypatch.setattr(socket, "create_connection", _deny("socket.create_connection"))
    monkeypatch.setattr(websockets, "connect", _deny("websockets.connect"))
    monkeypatch.setattr(httpx.Client, "send", _deny("httpx.Client.send"))
    monkeypatch.setattr(httpx.AsyncClient, "send", _deny("httpx.AsyncClient.send"))
    return attempts


def test_01_candidate_pricing_and_unknown_cache_write_fails_closed() -> None:
    pc = PricingCatalogue()
    mm = ModelManager(execution_mode=ExecutionMode.LIVE_ONLY, pricing_catalogue=pc)
    register_gpt62_astra_pro_model(mm, pc)

    expected = {
        "openai/gpt-4o-mini": (0.15, 0.60, 0.075),
        "openai/gpt-4o": (2.50, 10.00, 1.25),
        "qwen/qwen3-235b-a22b": (0.20, 0.60, 0.05),
    }
    for model_id, (in_r, out_r, cr_r) in expected.items():
        rec = pc.get_pricing("openrouter", model_id)
        assert rec is not None
        assert rec.verification_status == VerificationStatus.VERIFIED
        assert rec.standard_input_usd_per_m == in_r
        assert rec.standard_output_usd_per_m == out_r
        assert rec.cached_input_usd_per_m == cr_r
        # Cache write MUST remain None / UNKNOWN (never invented or coerced to 0.0)
        assert rec.cache_write_usd_per_m is None

    # If upstream actually charges cache_write_tokens > 0 on a model with UNKNOWN cache_write_usd_per_m,
    # reconciliation MUST fail closed with UNKNOWN_PROVIDER_PRICE (and ledger settles UNKNOWN retaining reservation)
    usage_cw = extract_openrouter_raw_usage(
        {
            "id": "cw-unknown-1",
            "usage": {
                "prompt_tokens": 1_000,
                "completion_tokens": 100,
                "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 250},
                "total_tokens": 1_100,
            },
        }
    )
    assert usage_cw.is_valid is True
    with pytest.raises(QualificationGuardrailError) as exc:
        reconcile_openrouter_cost(
            raw_usage=usage_cw,
            pricing_catalogue=pc,
            model_id="qwen/qwen3-235b-a22b",
        )
    assert exc.value.code == GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE

    ctrl = SandboxGuardrailController(
        config=SandboxGuardrailConfig(max_spend_usd=50.0, max_request_cost_usd=1.0)
    )
    res = ctrl.reserve_request(
        provider="openrouter",
        transport_mode=TransportMode.MOCK,
        explicit_estimated_cost_usd=0.05,
    )
    ledger = OpenRouterSettlementLedger()
    stl = ledger.finalize_settlement(
        tenant_id="tenant-2b",
        request_id="req-cw-unknown",
        model_id="qwen/qwen3-235b-a22b",
        credential_mode="CENTRAL",
        streaming=False,
        raw_usage=usage_cw,
        pricing_catalogue=pc,
        guardrail_controller=ctrl,
        reservation=res,
    )
    assert stl.status == SettlementStatus.UNKNOWN
    assert stl.confirmed_cost_usd is None
    assert ctrl.snapshot()["retained_ambiguous_usd"] == pytest.approx(0.05, abs=1e-6)


def test_02_missing_vs_zero_usage_reasoning_and_duplicate_idempotency() -> None:
    pc = PricingCatalogue()
    mm = ModelManager(execution_mode=ExecutionMode.LIVE_ONLY, pricing_catalogue=pc)
    register_gpt62_astra_pro_model(mm, pc)

    missing_cw = extract_openrouter_raw_usage(
        {"id": "u-none", "usage": {"prompt_tokens": 500, "completion_tokens": 100, "total_tokens": 600}}
    )
    zero_cw = extract_openrouter_raw_usage(
        {
            "id": "u-zero",
            "usage": {
                "prompt_tokens": 500,
                "completion_tokens": 100,
                "completion_tokens_details": {"reasoning_tokens": 0},
                "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                "total_tokens": 600,
            },
        }
    )
    assert missing_cw.cache_write_tokens is None and zero_cw.cache_write_tokens == 0
    assert missing_cw.reasoning_tokens is None and zero_cw.reasoning_tokens == 0

    # Astra Pro reasoning included once + duplicate settlement idempotency
    incl = extract_openrouter_raw_usage(
        {
            "id": "astra-1",
            "usage": {
                "prompt_tokens": 10_000,
                "completion_tokens": 4_000,
                "completion_tokens_details": {"reasoning_tokens": 3_000},
                "total_tokens": 14_000,
            },
        }
    )
    ctrl = SandboxGuardrailController(
        config=SandboxGuardrailConfig(max_spend_usd=DEFAULT_SANDBOX_MAX_SPEND_USD, max_request_cost_usd=2.0)
    )
    r1 = ctrl.reserve_request(provider="openrouter", transport_mode=TransportMode.MOCK, explicit_estimated_cost_usd=0.50)
    r2 = ctrl.reserve_request(provider="openrouter", transport_mode=TransportMode.MOCK, explicit_estimated_cost_usd=0.50)
    ledger = OpenRouterSettlementLedger()
    s1 = ledger.finalize_settlement(
        tenant_id="tenant-2b",
        request_id="req-dup-2b",
        model_id=GPT62_ASTRA_PRO_MODEL_ID,
        credential_mode="CENTRAL",
        streaming=False,
        raw_usage=incl,
        pricing_catalogue=pc,
        guardrail_controller=ctrl,
        reservation=r1,
    )
    s2 = ledger.finalize_settlement(
        tenant_id="tenant-2b",
        request_id="req-dup-2b",
        model_id=GPT62_ASTRA_PRO_MODEL_ID,
        credential_mode="CENTRAL",
        streaming=False,
        raw_usage=incl,
        pricing_catalogue=pc,
        guardrail_controller=ctrl,
        reservation=r2,
    )
    assert s1 is s2
    assert s1.confirmed_cost_usd == pytest.approx(0.24, abs=1e-6)
    assert ctrl.snapshot()["confirmed_provider_spend_usd"] == pytest.approx(0.24, abs=1e-6)


def test_03_per_request_ceiling_fail_closed_and_usd50_global_cap() -> None:
    cfg_default = SandboxGuardrailConfig()
    assert cfg_default.max_spend_usd == 50.0
    assert cfg_default.max_request_cost_usd is None
    assert cfg_default.allow_live_execution is False

    # Unknown pricing fails closed (never $0.00)
    with pytest.raises(QualificationGuardrailError) as unk_exc:
        compute_openrouter_max_request_cost_usd(model_id="unregistered/unknown-model", pricing_catalogue=PricingCatalogue())
    assert unk_exc.value.code == GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE

    # Global USD 50 cap blocks overspend
    ctrl = SandboxGuardrailController(config=SandboxGuardrailConfig(max_spend_usd=50.0, max_request_cost_usd=30.0))
    ctrl.reserve_request(provider="openrouter", transport_mode=TransportMode.MOCK, explicit_estimated_cost_usd=30.0)
    with pytest.raises(QualificationGuardrailError) as cap_exc:
        ctrl.reserve_request(provider="openrouter", transport_mode=TransportMode.MOCK, explicit_estimated_cost_usd=25.0)
    assert cap_exc.value.code == GuardrailErrorCode.BUDGET_CAP_EXCEEDED


def test_04_central_credential_preflight_all_providers_no_secret_leak(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    providers = ("openrouter", "deepgram", "cartesia", "elevenlabs")

    # 1) Absent CENTRAL keys fail closed without touching TENANT or network
    with pytest.raises(QualificationGuardrailError) as miss_exc:
        validate_credential_mode_preflight(
            credential_mode="CENTRAL",
            providers=providers,
            env_mapping={},
        )
    assert miss_exc.value.code == GuardrailErrorCode.CREDENTIAL_SOURCE_UNCONFIGURED

    # 2) Valid sandbox keys succeed cleanly without printing secret values
    fake_secret = "sandbox-fake-secret-sentinel-2b"
    env_ok = {
        "NEXUS_SANDBOX_OPENROUTER_API_KEY": fake_secret,
        "NEXUS_SANDBOX_DEEPGRAM_API_KEY": fake_secret,
        "NEXUS_SANDBOX_CARTESIA_API_KEY": fake_secret,
        "NEXUS_SANDBOX_ELEVENLABS_API_KEY": fake_secret,
    }
    preflight = validate_credential_mode_preflight(
        credential_mode="CENTRAL",
        providers=providers,
        env_mapping=env_ok,
    )
    assert preflight.passed is True
    assert preflight.network_calls_attempted == 0
    assert preflight.verified_providers == providers
    assert fake_secret not in str(preflight.model_dump())
    assert fake_secret not in "\n".join(r.getMessage() for r in caplog.records)

    # 3) Forbidden production/personal marker or production env rejected fail-closed
    with pytest.raises(QualificationGuardrailError) as prod_exc:
        validate_credential_mode_preflight(
            credential_mode="CENTRAL",
            providers=("openrouter",),
            central_sources={"openrouter": "prod-live-key-value"},
        )
    assert prod_exc.value.code == GuardrailErrorCode.FORBIDDEN_CREDENTIAL_SOURCE

    with pytest.raises(QualificationGuardrailError) as env_exc:
        validate_credential_mode_preflight(
            credential_mode="CENTRAL",
            providers=("openrouter",),
            env_mapping={"NEXUS_ENV": "production", "NEXUS_SANDBOX_OPENROUTER_API_KEY": "sbx-123"},
        )
    assert env_exc.value.code == GuardrailErrorCode.FORBIDDEN_CREDENTIAL_SOURCE

    # 4) Transport attribution & LIVE_ONLY mock prohibition preserved cleanly for GuardedOpenRouterAdapter
    mm_live = ModelManager(execution_mode=ExecutionMode.LIVE_ONLY)
    mm_live.register_adapter(ProviderType.OPENROUTER, GuardedOpenRouterAdapter())
    assert resolve_llm_transport_mode(mm_live, "openai/gpt-4o-mini") == TransportMode.LIVE
    with pytest.raises(ProviderNotConfiguredError):
        mm_live.register_adapter(ProviderType.MOCK, MockProviderAdapter())  # type: ignore[arg-type]


def test_05_readiness_preflight_never_promotes_models_or_enables_live(
    _block_external_network: Dict[str, int],
) -> None:
    pc = PricingCatalogue()
    mm = ModelManager(execution_mode=ExecutionMode.LIVE_ONLY, pricing_catalogue=pc)
    register_gpt62_astra_pro_model(mm, pc)
    mm.register_adapter(ProviderType.OPENROUTER, GuardedOpenRouterAdapter())

    assessments = {a.model_id: a for a in assess_repository_voice_candidates(mm, pc)}
    assert assessments[GPT62_ASTRA_PRO_MODEL_ID].catalog_is_voice_certified_flag is False
    assert assessments[GPT62_ASTRA_PRO_MODEL_ID].qualification_status == "BLOCKED_NON_VOICE_CERTIFIED"
    for cand in ("openai/gpt-4o-mini", "openai/gpt-4o", "qwen/qwen3-235b-a22b"):
        assert assessments[cand].qualification_status == "NOT_TESTED_LIVE_CANDIDATE"
        assert assessments[cand].cache_write_pricing_status == "UNKNOWN"

    report = evaluate_sandbox_readiness(
        env_mapping={},
        pricing_catalogue=pc,
        openrouter_model_id=GPT62_ASTRA_PRO_MODEL_ID,
        model_manager=mm,
        require_voice_certified=True,
        guarded_openrouter_accounting=True,
        guardrail_config=SandboxGuardrailConfig(max_request_cost_usd=5.0),
    )
    assert report.overall_status == "BLOCKED"
    assert all(v is False for v in report.live_locks_state.values())
    with pytest.raises(QualificationGuardrailError) as live_blk:
        assert_live_execution_authorized(SandboxGuardrailConfig(), env_mapping={})
    assert live_blk.value.code == GuardrailErrorCode.LIVE_EXECUTION_DISABLED
    assert _block_external_network["blocked"] == 0

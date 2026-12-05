"""
Phase 3C.4B Step 2A: Offline Sandbox Readiness Preparation & Fail-Closed Preflight Tests.

Validates CENTRAL credential readiness (including non-fallback from tenant OpenAI rows),
verified vs explicitly blocked provider pricing (`UNKNOWN_PROVIDER_PRICE`), OpenRouter
control-plane configuration, LIVE_ONLY mock prohibition, reasoning_details & tool_call ID
preservation, triple-lock isolation, USD 50 budget / request / session / concurrency caps,
and zero outbound network execution.
"""

from __future__ import annotations

import json
import logging
import socket
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List

import httpx
import psycopg
import pytest
import websockets

from src.core.model_adapters import OpenRouterAdapter
from src.core.model_manager import (
    ChatRequest,
    ExecutionMode,
    ModelManager,
    ProviderNotConfiguredError,
    ProviderType,
    ToolCall,
    ToolDefinition,
)
from src.core.pricing_catalogue import PricingCatalogue
from src.voice_engine.benchmark_runner import run_tts_qualification_benchmark
from src.voice_engine.cartesia_adapter import CartesiaStreamingTTS
from src.voice_engine.contracts import TransportMode
from src.voice_engine.provider_adapters import default_websocket_connector
from src.voice_engine.qualification_guardrails import (
    DEFAULT_SANDBOX_MAX_SPEND_USD,
    GuardrailErrorCode,
    QualificationGuardrailError,
    ReservationOutcome,
    SandboxGuardrailConfig,
    SandboxGuardrailController,
    assert_live_execution_authorized,
    build_verified_sandbox_pricing,
    compute_deepgram_max_request_cost_usd,
    compute_openrouter_max_request_cost_usd,
    evaluate_sandbox_readiness,
    validate_credential_mode_preflight,
    validate_openrouter_model_config,
)


@pytest.fixture(autouse=True)
def _block_all_external_network(monkeypatch: pytest.MonkeyPatch) -> Dict[str, int]:
    """Blocks external network / DNS / HTTP / WebSocket dials (allows loopback 127.0.0.1 Postgres only)."""
    attempts = {"blocked_external": 0}
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect

    def _safe_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if str(host) in ("127.0.0.1", "localhost", "::1"):
            return real_getaddrinfo(host, *args, **kwargs)
        attempts["blocked_external"] += 1
        raise AssertionError(f"External DNS lookup forbidden in Step 2A: {host}")

    def _safe_socket_connect(sock: socket.socket, address: Any) -> Any:
        host = address[0] if isinstance(address, tuple) and address else str(address)
        if str(host) in ("127.0.0.1", "localhost", "::1") or str(host).startswith("/"):
            return real_connect(sock, address)
        attempts["blocked_external"] += 1
        raise AssertionError(f"External socket connect forbidden in Step 2A: {address}")

    def _deny_client(op: str):
        def _blocker(*args: Any, **kwargs: Any) -> Any:
            attempts["blocked_external"] += 1
            raise AssertionError(f"Outbound HTTP/WS operation forbidden in Step 2A: {op}")

        return _blocker

    monkeypatch.setattr(socket, "getaddrinfo", _safe_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", _safe_socket_connect)
    monkeypatch.setattr(socket, "create_connection", _deny_client("socket.create_connection"))
    monkeypatch.setattr(websockets, "connect", _deny_client("websockets.connect"))
    monkeypatch.setattr(httpx.Client, "send", _deny_client("httpx.Client.send"))
    monkeypatch.setattr(httpx.AsyncClient, "send", _deny_client("httpx.AsyncClient.send"))
    return attempts


class _InMemoryControlModelRepo:
    def __init__(self, rows: List[Dict[str, Any]]) -> None:
        self._rows = rows

    def list_model_configs(self, tenant_id: str) -> List[Dict[str, Any]]:
        return [r for r in self._rows if r.get("tenant_id") == tenant_id]


def test_step2a_central_credential_presence_and_missing_failures(caplog: pytest.LogCaptureFixture) -> None:
    secret_val = "sbx_deepgram_secret_DO_NOT_EXPOSE_9876"
    with caplog.at_level(logging.DEBUG):
        ok = validate_credential_mode_preflight(
            credential_mode="CENTRAL",
            providers=("deepgram", "cartesia", "elevenlabs", "openrouter"),
            env_mapping={
                "DEEPGRAM_API_KEY": secret_val,
                "CARTESIA_API_KEY": "sbx_cartesia_tok",
                "ELEVENLABS_API_KEY": "sbx_eleven_tok",
                "OPENROUTER_API_KEY": "sbx_openrouter_tok",
            },
        )
    assert ok.passed is True
    assert ok.network_calls_attempted == 0
    assert ok.provider_sources["deepgram"] == "env:DEEPGRAM_API_KEY"
    assert secret_val not in json.dumps(ok.model_dump())
    assert secret_val not in caplog.text

    with pytest.raises(QualificationGuardrailError) as exc:
        validate_credential_mode_preflight(
            credential_mode="CENTRAL",
            providers=("deepgram",),
            env_mapping={},
        )
    assert exc.value.code == GuardrailErrorCode.CREDENTIAL_SOURCE_UNCONFIGURED
    assert secret_val not in exc.value.message


def test_step2a_tenant_credentials_and_postgres_synthetic_rows_cannot_satisfy_central() -> None:
    # Even if synthetic tenant rows (e.g. tenant_alpha_corp / openai) exist in local Postgres,
    # CENTRAL preflight MUST still report missing without falling back to TENANT credentials.
    with psycopg.connect("host=127.0.0.1 port=5433 user=nexus_admin dbname=nexus_telephony") as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM model_tenant_credentials WHERE tenant_id = '__nexus_central__'")
            central_rows = cur.fetchone()[0]
    assert central_rows == 0

    with pytest.raises(QualificationGuardrailError) as exc:
        validate_credential_mode_preflight(
            credential_mode="CENTRAL",
            tenant_id="tenant_alpha_corp",
            providers=("deepgram", "openrouter"),
            tenant_sources={
                "tenant_alpha_corp": {"deepgram": "sbx-tenant-dg", "openrouter": "sbx-tenant-or"},
            },
            env_mapping={},
        )
    assert exc.value.code == GuardrailErrorCode.CREDENTIAL_SOURCE_UNCONFIGURED


def test_step2a_provider_pricing_verification_and_unknown_pricing_fail_closed() -> None:
    catalogue = PricingCatalogue()
    mm = ModelManager(execution_mode=ExecutionMode.LIVE_ONLY)
    bundle = build_verified_sandbox_pricing(
        pricing_catalogue=catalogue,
        openrouter_model_id="openai/gpt-4o-mini",
        openrouter_model_meta=mm.catalog["openai/gpt-4o-mini"],
        deepgram_max_stream_sec=60.0,
        openrouter_max_prompt_tokens=128_000,
        openrouter_max_output_tokens=16_384,
    )
    assert bundle.pricing_usd_per_request["deepgram"] == pytest.approx(0.007701, abs=1e-6)
    # 128000/1e6 * 0.15 + 16384/1e6 * 0.60 = 0.0192 + 0.0098304 = 0.0290304
    assert bundle.pricing_usd_per_request["openrouter"] == pytest.approx(0.029031, abs=1e-5)

    # Cartesia sonic-3 and ElevenLabs eleven_turbo_v2_5 must remain blocked unless tier rate verified
    assert "cartesia" in bundle.blocked_providers
    assert "elevenlabs" in bundle.blocked_providers
    assert "cartesia" not in bundle.pricing_usd_per_request
    assert "elevenlabs" not in bundle.pricing_usd_per_request

    ctrl = SandboxGuardrailController(
        config=SandboxGuardrailConfig(),
        pricing_usd_per_request=bundle.pricing_usd_per_request,
    )
    for unpriced in ("cartesia", "elevenlabs", "unknown_provider"):
        with pytest.raises(QualificationGuardrailError) as exc:
            ctrl.reserve_request(provider=unpriced, transport_mode=TransportMode.INJECTED)
        assert exc.value.code == GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE

    # Deepgram unsupported language or paid add-ons fail closed
    with pytest.raises(QualificationGuardrailError) as ml_exc:
        compute_deepgram_max_request_cost_usd(model="nova-3", language="multi")
    assert ml_exc.value.code == GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE

    with pytest.raises(QualificationGuardrailError) as uncat_exc:
        compute_openrouter_max_request_cost_usd(
            model_id="meta-llama/llama-3.3-70b-instruct",
            pricing_catalogue=catalogue,
        )
    assert uncat_exc.value.code == GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE


def test_step2a_spend_cap_concurrent_atomicity_ambiguous_retention_and_limits() -> None:
    cfg = SandboxGuardrailConfig()
    assert cfg.max_spend_usd == DEFAULT_SANDBOX_MAX_SPEND_USD == 50.0
    assert cfg.max_requests == 100
    assert cfg.max_prompts == 50
    assert cfg.max_sessions == 10
    assert cfg.max_concurrent_sessions == 2
    assert cfg.max_duration_sec == 300.0
    assert cfg.allow_live_execution is False

    # Concurrent atomic reservations cannot overspend
    ctrl = SandboxGuardrailController(
        config=SandboxGuardrailConfig(max_spend_usd=0.06, max_requests=50, max_prompts=50),
        pricing_usd_per_request={"openrouter": 0.025},
    )

    def _reserve(_idx: int) -> bool:
        try:
            ctrl.reserve_request(provider="openrouter", transport_mode=TransportMode.INJECTED)
            return True
        except QualificationGuardrailError as exc:
            assert exc.code == GuardrailErrorCode.BUDGET_CAP_EXCEEDED
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_reserve, range(10)))
    assert sum(results) == 2  # 2 * 0.025 = 0.05 <= 0.06

    # Ambiguous settlement retains conservative reservation
    ctrl2 = SandboxGuardrailController(
        config=SandboxGuardrailConfig(max_spend_usd=0.04),
        pricing_usd_per_request={"deepgram": 0.025},
    )
    res = ctrl2.reserve_request(provider="deepgram", transport_mode=TransportMode.INJECTED)
    ctrl2.settle_reservation(res.reservation_id, outcome=ReservationOutcome.AMBIGUOUS)
    assert ctrl2.snapshot()["retained_ambiguous_usd"] == pytest.approx(0.025)
    with pytest.raises(QualificationGuardrailError) as over_exc:
        ctrl2.reserve_request(provider="deepgram", transport_mode=TransportMode.INJECTED)
    assert over_exc.value.code == GuardrailErrorCode.BUDGET_CAP_EXCEEDED


def test_step2a_openrouter_model_config_required_no_substitution_and_no_mock_in_live_only() -> None:
    catalogue = PricingCatalogue()
    mm_live = ModelManager(execution_mode=ExecutionMode.LIVE_ONLY)
    empty_repo = _InMemoryControlModelRepo([])

    # Missing model_id fails closed
    with pytest.raises(QualificationGuardrailError) as missing_id:
        validate_openrouter_model_config(
            model_id=None,
            tenant_id="sandbox-central-qual",
            model_manager=mm_live,
            model_repo=empty_repo,
            pricing_catalogue=catalogue,
        )
    assert missing_id.value.code == GuardrailErrorCode.MISSING_MODEL_CONFIG

    # Uncatalogued .env.example model ID must NOT be silently substituted
    with pytest.raises(QualificationGuardrailError) as uncat:
        validate_openrouter_model_config(
            model_id="meta-llama/llama-3.3-70b-instruct",
            tenant_id="sandbox-central-qual",
            model_manager=mm_live,
            model_repo=_InMemoryControlModelRepo(
                [{"tenant_id": "sandbox-central-qual", "model_id": "meta-llama/llama-3.3-70b-instruct", "credential_mode": "CENTRAL", "enabled": True}]
            ),
            pricing_catalogue=catalogue,
        )
    assert uncat.value.code == GuardrailErrorCode.MISSING_MODEL_CONFIG

    # Absent from control_model_configs fails closed even when in ModelManager.catalog
    with pytest.raises(QualificationGuardrailError) as no_row:
        validate_openrouter_model_config(
            model_id="openai/gpt-4o-mini",
            tenant_id="sandbox-central-qual",
            model_manager=mm_live,
            model_repo=empty_repo,
            pricing_catalogue=catalogue,
        )
    assert no_row.value.code == GuardrailErrorCode.MISSING_MODEL_CONFIG

    # Mock execution mode prohibited when require_live_only=True
    mm_mock_allowed = ModelManager(execution_mode=ExecutionMode.MOCK_ALLOWED)
    seeded_repo = _InMemoryControlModelRepo(
        [{"tenant_id": "sandbox-central-qual", "model_id": "openai/gpt-4o-mini", "credential_mode": "CENTRAL", "enabled": True}]
    )
    with pytest.raises(QualificationGuardrailError) as mock_exc:
        validate_openrouter_model_config(
            model_id="openai/gpt-4o-mini",
            tenant_id="sandbox-central-qual",
            model_manager=mm_mock_allowed,
            model_repo=seeded_repo,
            pricing_catalogue=catalogue,
            require_live_only=True,
        )
    assert mock_exc.value.code == GuardrailErrorCode.MOCK_FALLBACK_PROHIBITED
    assert mm_live.catalog["openai/gpt-4o-mini"].is_voice_certified is True
    with pytest.raises(ProviderNotConfiguredError):
        mm_live._select_adapter_fail_closed(mm_live.catalog["openai/gpt-4o"]) if False else mm_live.register_adapter(ProviderType.MOCK, object())  # type: ignore[arg-type]

    # Properly seeded control_model_configs passes offline validation
    ok_res = validate_openrouter_model_config(
        model_id="openai/gpt-4o-mini",
        tenant_id="sandbox-central-qual",
        credential_mode="CENTRAL",
        model_manager=mm_live,
        model_repo=seeded_repo,
        pricing_catalogue=catalogue,
        require_voice_certified=True,
        require_live_only=True,
    )
    assert ok_res.passed is True
    assert ok_res.reasoning_details_preserved is True
    assert ok_res.tool_call_id_preserved is True
    assert ok_res.live_only_enforced is True


def test_step2a_openrouter_adapter_preserves_reasoning_details_and_tool_call_ids() -> None:
    mm = ModelManager(execution_mode=ExecutionMode.LIVE_ONLY)
    meta = mm.catalog["anthropic/claude-sonnet-4.5"]
    adapter = mm.adapters[ProviderType.OPENROUTER]
    assert isinstance(adapter, OpenRouterAdapter)

    req = ChatRequest(
        messages=[
            {"role": "user", "content": "Check status"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "call_abc_123", "type": "function", "function": {"name": "get_status", "arguments": "{}"}}],
                "reasoning_details": [{"type": "reasoning.encrypted", "data": "opaque_blob_xyz"}],
            },
            {"role": "tool", "tool_call_id": "call_abc_123", "content": '{"ok": true}'},
        ],
        model_id=meta.model_id,
        tenant_id="sandbox-central-qual",
        credential_mode="CENTRAL",
        tools=[ToolDefinition(name="get_status", description="Status", parameters={"type": "object"})],
        reasoning_effort="low",
    )
    wire_payload = adapter.normalize_request(req, meta, stream=True)
    assert wire_payload["reasoning"] == {"effort": "low"}
    assert wire_payload["messages"][1]["reasoning_details"] == [{"type": "reasoning.encrypted", "data": "opaque_blob_xyz"}]
    assert wire_payload["messages"][2]["tool_call_id"] == "call_abc_123"

    raw_resp = {
        "id": "or-resp-1",
        "choices": [
            {
                "message": {
                    "content": "Final answer.",
                    "reasoning_details": [{"type": "reasoning.text", "text": "private_cot"}],
                    "tool_calls": [
                        {"id": "call_xyz_999", "type": "function", "function": {"name": "get_status", "arguments": '{"id": 1}'}}
                    ],
                }
            }
        ],
        "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
    }
    norm = adapter.normalize_response(raw_resp, meta)
    assert norm.content == "Final answer."
    assert "private_cot" not in norm.content
    assert norm.reasoning_details == [{"type": "reasoning.text", "text": "private_cot"}]
    assert norm.tool_calls == [ToolCall(id="call_xyz_999", name="get_status", arguments={"id": 1})]


@pytest.mark.asyncio
async def test_step2a_triple_lock_and_zero_network_readiness_evaluator(
    _block_all_external_network: Dict[str, int],
) -> None:
    # Test all 3 live execution locks independently
    lock_combos = [
        ({"REAL_PROVIDER_BENCHMARKS_ENABLED": "false", "NEXUS_PHASE3C4B_LIVE_AUTHORIZED": "true"}, True),
        ({"REAL_PROVIDER_BENCHMARKS_ENABLED": "true", "NEXUS_PHASE3C4B_LIVE_AUTHORIZED": "false"}, True),
        ({"REAL_PROVIDER_BENCHMARKS_ENABLED": "true", "NEXUS_PHASE3C4B_LIVE_AUTHORIZED": "true"}, False),
        ({}, False),
    ]
    for env_map, allow_flag in lock_combos:
        with pytest.raises(QualificationGuardrailError) as exc:
            assert_live_execution_authorized(
                SandboxGuardrailConfig(allow_live_execution=allow_flag),
                env_mapping=env_map,
            )
        assert exc.value.code == GuardrailErrorCode.LIVE_EXECUTION_DISABLED

    live_tts = CartesiaStreamingTTS(api_key="sbx-not-used")
    with pytest.raises(QualificationGuardrailError) as run_exc:
        await run_tts_qualification_benchmark(
            engine=live_tts,
            text_prompts=["Hello"],
            voice_id="v1",
            credential_mode="CENTRAL",
            central_sources={"cartesia": "sbx-not-used"},
            guardrail_config=SandboxGuardrailConfig(allow_live_execution=True),
            pricing_usd_per_request={"cartesia": 0.05},
            env_mapping={"REAL_PROVIDER_BENCHMARKS_ENABLED": "true"},
        )
    assert run_exc.value.code == GuardrailErrorCode.LIVE_EXECUTION_DISABLED

    with pytest.raises(Exception):
        await default_websocket_connector("wss://api.deepgram.com/v1/listen", {}, 1.0)

    # Current environment readiness report reflects exact Step 2A blockers accurately
    report = evaluate_sandbox_readiness(
        env_mapping={},
        pricing_catalogue=PricingCatalogue(),
        openrouter_model_id=None,
        model_manager=ModelManager(execution_mode=ExecutionMode.LIVE_ONLY),
        model_repo=_InMemoryControlModelRepo([]),
    )
    assert report.overall_status == "BLOCKED"
    assert all(v is False for v in report.live_locks_state.values())
    assert "credential:deepgram:CREDENTIAL_SOURCE_UNCONFIGURED" in report.blockers
    assert "pricing:cartesia:UNKNOWN_PROVIDER_PRICE" in report.blockers
    assert "pricing:elevenlabs:UNKNOWN_PROVIDER_PRICE" in report.blockers
    assert "openrouter_model:MISSING_MODEL_CONFIG" in report.blockers
    assert _block_all_external_network["blocked_external"] == 0

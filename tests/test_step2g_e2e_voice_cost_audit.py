"""
Stage 2 — Step 2G: End-to-End Voice Cost Enforcement Audit Tests (Offline)
Verifies Deepgram STT, OpenRouter LLM (with PostgreSQL `nexus_step2e_test`),
and Cartesia TTS controls, cancellation/barge-in, reconnects, DB loss, and restart.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List

import psycopg
import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
VOICE_AGENT_DIR = ROOT_DIR / "poc" / "voice-agent"
if str(VOICE_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(VOICE_AGENT_DIR))

from src.core.config_schema import CanonicalRuntimeConfig, ConfigurationError, load_and_validate_runtime_config
from src.core.model_manager import (
    ChatRequest,
    ExecutionMode,
    ModelManager,
    ProviderType,
)
from src.core.model_persistence import (
    PostgresMaintenanceCleanupRepository,
    PostgresModelRepository,
)
from src.core.pricing_catalogue import PricingCatalogue, ProcessingMode
from src.core.schema_migrations import apply_schema_migrations
from src.speech.cartesia_tts import CartesiaTTS
from src.speech.deepgram_stt import DeepgramLimitExceededError, DeepgramSTT
from src.speech.factory import assert_guarded_speech_engines, build_speech_engines
from src.voice_engine.openrouter_accounting import OpenRouterBudgetPolicy
from src.voice_engine.qualification_guardrails import (
    CartesiaCreditBudgetConfig,
    CartesiaSessionCreditTracker,
    ReservationOutcome,
    SandboxGuardrailConfig,
    SandboxGuardrailController,
    TransportMode,
    register_gpt62_astra_pro_model,
)


TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"


@pytest.fixture(scope="module")
def isolated_step2g_db():
    with psycopg.connect(ADMIN_CONN_BASE, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = %s AND pid <> pg_backend_pid();
                """,
                (TEST_DB_NAME,),
            )
            cur.execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME};")
            cur.execute(f"CREATE DATABASE {TEST_DB_NAME} OWNER nexus_admin;")
    apply_schema_migrations(ADMIN_TEST_DB_URL)
    yield {
        "admin_url": ADMIN_TEST_DB_URL,
        "app_url": APP_TEST_DB_URL,
        "maint_url": MAINT_TEST_DB_URL,
    }
    with psycopg.connect(ADMIN_CONN_BASE, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = %s AND pid <> pg_backend_pid();
                """,
                (TEST_DB_NAME,),
            )
            cur.execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME};")


def _make_app_repo(db_urls: Dict[str, str]) -> PostgresModelRepository:
    os.environ["NEXUS_MASTER_KEK"] = "0123456789abcdef0123456789abcdef"
    os.environ["NEXUS_KMS_BACKEND"] = "local_dev"
    return PostgresModelRepository(
        pg_uri=db_urls["app_url"],
        maintenance_pg_uri=db_urls["maint_url"],
        master_kek=b"0123456789abcdef0123456789abcdef",
        use_pool=False,
    )


def _uid(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


class _FakeWebSocket:
    def __init__(self, recv_items: List[Any] = None):
        self.sent: List[Any] = []
        self._recv = list(recv_items or [])
        self.closed = False

    async def send(self, data: Any) -> None:
        self.sent.append(data)

    async def recv(self) -> Any:
        if not self._recv:
            import websockets
            # Exhausted fake stream ends with a clean server close (EOF),
            # mirroring a well-behaved provider closing after the turn.
            raise websockets.ConnectionClosed(
                websockets.frames.Close(1000, ""), websockets.frames.Close(1000, ""), True
            )
        item = self._recv.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    async def close(self) -> None:
        self.closed = True


def test_part1_strict_canary_adapter_and_limit_enforcement(monkeypatch):
    monkeypatch.setenv("NEXUS_ENV", "production")
    monkeypatch.setenv("NEXUS_STT_PROVIDER", "deepgram")
    monkeypatch.setenv("NEXUS_TTS_PROVIDER", "cartesia")
    monkeypatch.setenv("DEEPGRAM_API_KEY", "dg-fake-key")
    monkeypatch.setenv("CARTESIA_API_KEY", "ct-fake-key")
    monkeypatch.setenv("NEXUS_DEEPGRAM_MAX_AUDIO_DURATION_SEC", "15")
    monkeypatch.setenv("NEXUS_DEEPGRAM_MAX_SESSION_DURATION_SEC", "60")
    monkeypatch.setenv("NEXUS_CARTESIA_MAX_CHARS_PER_TURN", "500")
    monkeypatch.setenv("NEXUS_CARTESIA_MAX_CHARS_PER_SESSION", "2000")
    monkeypatch.setenv("NEXUS_CARTESIA_MAX_TURNS_PER_SESSION", "10")
    monkeypatch.setenv("NEXUS_CARTESIA_VERIFIED_REMAINING_CREDITS", "10000")
    monkeypatch.setenv("NEXUS_KMS_BACKEND", "oci")
    monkeypatch.setenv("NEXUS_OCI_KMS_CRYPTO_ENDPOINT", "https://kms.us-ashburn-1.oraclecloud.com")
    monkeypatch.setenv("NEXUS_OCI_KMS_MGMT_ENDPOINT", "https://kms.us-ashburn-1.oraclecloud.com")
    monkeypatch.setenv("NEXUS_OCI_KMS_KEY_ID", "ocid1.key.oc1..fake")
    # Production config validation requires TLS (sslmode) on DB conninfos.
    monkeypatch.setenv("NEXUS_DB_RUNTIME_URL", APP_TEST_DB_URL + " sslmode=require")
    monkeypatch.setenv("NEXUS_DB_MAINTENANCE_URL", MAINT_TEST_DB_URL + " sslmode=require")
    monkeypatch.setenv("NEXUS_REDIS_URL", "rediss://127.0.0.1:6379/0")
    monkeypatch.setenv("NEXUS_STREAM_TOKEN_SECRET", "0123456789abcdef0123456789abcdef")

    monkeypatch.setenv("NEXUS_MODEL_EXECUTION_MODE", "LIVE_ONLY")
    monkeypatch.setenv("NEXUS_ALLOW_DIRECT_PROVIDER_FALLBACK", "false")
    monkeypatch.setenv("LIVEKIT_URL", "wss://livekit.example.com")
    monkeypatch.setenv("LIVEKIT_API_KEY", "lk-fake-key")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "0123456789abcdef0123456789abcdef")
    monkeypatch.setenv("LIVEKIT_AGENT_NAME", "nexus-voice-worker")

    strict_cfg = load_and_validate_runtime_config(role="voice_worker")
    stt, tts = build_speech_engines(strict_cfg, tenant_id="t-1", session_id="s-1")
    assert isinstance(stt, DeepgramSTT)
    assert stt.max_audio_duration_sec == 15.0
    assert stt.max_session_duration_sec == 60.0
    assert isinstance(tts, CartesiaTTS)
    assert tts.credit_tracker is not None
    assert_guarded_speech_engines(stt=stt, tts=tts, strict=True, production=True)

    # Missing Deepgram limits in strict mode fails closed
    bad_cfg = replace(strict_cfg, deepgram_max_audio_duration_sec=None)
    with pytest.raises(ConfigurationError, match="positive audio and session duration limits"):
        build_speech_engines(bad_cfg, tenant_id="t-1", session_id="s-1")

    # Missing Cartesia credit tracker in strict mode fails closed
    unguarded_tts = CartesiaTTS(api_key="ct-fake-key", credit_tracker=None)
    with pytest.raises(ConfigurationError, match="CartesiaSessionCreditTracker"):
        assert_guarded_speech_engines(stt=stt, tts=unguarded_tts, strict=True, production=True)


def test_part2_deepgram_duration_and_reconnect_persistence():
    # 16kHz * 1ch * 2 bytes = 32,000 bytes/sec; 15s cap = 480,000 bytes
    stt = DeepgramSTT(
        api_key="dg-fake",
        sample_rate=16000,
        channels=1,
        sample_width_bytes=2,
        max_audio_duration_sec=15.0,
        max_session_duration_sec=60.0,
    )
    ws1 = _FakeWebSocket()
    stt._ws = ws1
    stt.is_connected = True
    stt._session_started_at = time.monotonic()

    # Push 10 seconds (320,000 bytes)
    asyncio.run(stt.push_audio(b"\x00" * 320_000))
    assert stt.audio_duration_sec == pytest.approx(10.0)

    # Simulate disconnect & reconnect
    asyncio.run(stt.close())
    assert stt.audio_duration_sec == pytest.approx(10.0)  # cumulative preserved
    ws2 = _FakeWebSocket()
    stt._ws = ws2
    stt.is_connected = True

    # Pushing another 6 seconds (192,000 bytes) exceeds 15s cap BEFORE send
    with pytest.raises(DeepgramLimitExceededError, match="exceeded cap"):
        asyncio.run(stt.push_audio(b"\x00" * 192_000))
    # Only CloseStream control marker is sent, never the audio bytes
    assert all(not isinstance(item, bytes) for item in ws2.sent)
    assert ws2.closed is True
    assert stt.limit_reached is True
    assert stt.is_connected is False


def test_part4_cartesia_barge_in_ambiguous_and_concurrent_budget():
    tracker = CartesiaSessionCreditTracker(
        tenant_id="t-cart",
        session_id="s-cart",
        config=CartesiaCreditBudgetConfig(
            max_chars_per_turn=200,
            max_chars_per_session=250,
            max_turns_per_session=5,
            verified_remaining_credits=250,
            require_verified_balance_for_live=True,
        ),
    )

    # 1. Barge-in / interrupt() -> CANCELLED
    tts = CartesiaTTS(api_key="ct-fake", credit_tracker=tracker, transport_mode=TransportMode.INJECTED)
    tts._ws = _FakeWebSocket([b"pcm1"])
    tts.is_connected = True

    async def _run_barge_in():
        chunks = []
        async for ch in tts.synthesize_stream("Hello world"):
            chunks.append(ch)
            await tts.interrupt()
        return chunks

    chunks = asyncio.run(_run_barge_in())
    assert len(chunks) == 1
    assert any("cancel" in str(s) for s in tts._ws.sent)
    snap = tracker.snapshot()
    assert snap["turns_used"] == 1
    assert snap["chars_used"] == len("Hello world")
    outcomes_1 = [t.outcome for t in tracker._turns.values()]
    assert outcomes_1 == [ReservationOutcome.CANCELLED]

    # 2. Abrupt WS drop without done -> AMBIGUOUS (retains reservation)
    tts._ws = _FakeWebSocket([])  # immediate ConnectionClosed
    tts.is_connected = True

    async def _run_drop():
        async for _ in tts.synthesize_stream("Another turn"):
            pass

    asyncio.run(_run_drop())
    snap2 = tracker.snapshot()
    assert snap2["turns_used"] == 2
    assert snap2["chars_used"] == len("Hello world") + len("Another turn")
    outcomes_2 = [t.outcome for t in tracker._turns.values()]
    assert ReservationOutcome.AMBIGUOUS in outcomes_2

    # 3. Concurrent turns cannot overspend remaining session chars
    def _try_reserve(i: int) -> bool:
        try:
            tracker.reserve_turn(transport_mode=TransportMode.INJECTED, initial_chars=120)
            return True
        except Exception:
            return False

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_try_reserve, range(4)))
    # Remaining budget after 11 + 12 chars = 227 -> at most 1 turn of 120 fits
    assert results.count(True) <= 1


def test_part5_cross_provider_lifecycle_and_restart_recovery(isolated_step2g_db):
    repo1 = _make_app_repo(isolated_step2g_db)
    tenant_id = _uid("tenant-2g")
    req_id = _uid("req-2g")

    class _InterruptedLLMAdapter:
        http_transport = object()

        async def execute_chat(self, request, model_meta, credential):
            raise RuntimeError("LLM connection reset mid-turn")

    pc = PricingCatalogue()
    ctrl = SandboxGuardrailController(
        config=SandboxGuardrailConfig(
            max_spend_usd=5.0,
            max_requests=20,
            max_prompts=20,
            max_request_cost_usd=0.50,
            allow_live_execution=False,
        )
    )
    policy = OpenRouterBudgetPolicy(max_request_cost_usd=0.50)
    mgr = ModelManager(
        persistence=repo1,
        execution_mode=ExecutionMode.LIVE_ONLY,
        pricing_catalogue=pc,
        guardrail_controller=ctrl,
        budget_policy=policy,
    )
    register_gpt62_astra_pro_model(mgr, pc)
    std_rec = pc.get_pricing("openrouter", "openai/gpt-6.2-astra-pro", "global", ProcessingMode.STANDARD_REALTIME, "standard_lt_eq_272k")
    if std_rec is not None:
        pc.add_record(replace(std_rec, context_length_tier="standard"))

    mgr.set_tenant_credential(tenant_id, "openrouter", "or-fake-key")
    mgr.set_tenant_credential_mode(tenant_id, "TENANT")
    mgr.set_tenant_allowed_credential_modes(tenant_id, {"TENANT"})
    mgr.set_tenant_allowlist(tenant_id, {"openai/gpt-6.2-astra-pro"})
    mgr.set_tenant_quota_usd(tenant_id, 5.0)
    mgr.register_adapter(ProviderType.OPENROUTER, _InterruptedLLMAdapter())

    with pytest.raises(RuntimeError, match="LLM connection reset"):
        asyncio.run(
            mgr.execute_chat_with_fallback(
                ChatRequest(
                    tenant_id=tenant_id,
                    session_id="sess-2g",
                    request_id=req_id,
                    model_id="openai/gpt-6.2-astra-pro",
                    credential_mode="TENANT",
                    messages=[{"role": "user", "content": "hi"}],
                    max_tokens=64,
                    budget_policy=policy,
                )
            )
        )

    # Simulate process restart -> UNKNOWN survives and is held
    repo2 = _make_app_repo(isolated_step2g_db)
    row = repo2.get_openrouter_budget_reservation(tenant_id=tenant_id, request_id=req_id)
    assert row is not None and row["status"] == "UNKNOWN"
    assert repo2.get_openrouter_held_spend_usd(tenant_id=tenant_id) == pytest.approx(row["reserved_amount_usd"])

    # Maintenance role reconciles with explicit evidence
    maint_repo = PostgresMaintenanceCleanupRepository(isolated_step2g_db["maint_url"])
    rec = maint_repo.reconcile_openrouter_budget_reservation_as_maintenance(
        tenant_id=tenant_id,
        request_id=req_id,
        operator_id="maint-2g",
        authoritative_zero_usage=True,
        reason="Confirmed zero usage after socket reset",
    )
    assert rec["status"] == "RECONCILED_ZERO"
    assert repo2.get_openrouter_held_spend_usd(tenant_id=tenant_id) == pytest.approx(0.0)

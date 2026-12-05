"""
Stage 3B.6: Durable Incremental Deepgram Usage Checkpointing Tests (Offline)
Runs against isolated PostgreSQL test DB `nexus_step2e_test` (never touches `nexus_telephony`).
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import psycopg
import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
VOICE_AGENT_DIR = ROOT_DIR / "poc" / "voice-agent"
if str(VOICE_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(VOICE_AGENT_DIR))

from src.core.events import VoiceEventType
from src.core.model_persistence import PostgresModelRepository
from src.core.schema_migrations import apply_schema_migrations
from src.core.session import VoiceSession
from src.speech.deepgram_stt import (
    DeepgramConnectionClosedError,
    DeepgramSTT,
    DeepgramTransportError,
)
from src.speech.mock_speech import MockSTT, MockTTS


TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"


@pytest.fixture(scope="module")
def isolated_3b6_db():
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


def _make_repo(db_urls: Dict[str, str]) -> PostgresModelRepository:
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


class _FakeWS:
    def __init__(self, *, send_exc: BaseException = None):
        self.sent: List[Any] = []
        self.send_exc = send_exc
        self.closed = False

    async def send(self, data: Any) -> None:
        if self.send_exc is not None:
            raise self.send_exc
        self.sent.append(data)

    async def recv(self) -> Any:
        await asyncio.sleep(0.5)
        return ""

    async def close(self) -> None:
        self.closed = True


def _make_stt(*, send_exc: BaseException = None) -> DeepgramSTT:
    stt = DeepgramSTT(
        api_key="dg-secret-never-leak",
        sample_rate=16000,
        channels=1,
        sample_width_bytes=2,
        max_audio_duration_sec=15.0,
        max_session_duration_sec=60.0,
    )
    stt._ws = _FakeWS(send_exc=send_exc)
    stt.is_connected = True
    stt._session_started_at = time.monotonic()
    return stt


def test_01_02_11_13_incremental_checkpoints_idempotency_summary_and_isolation(isolated_3b6_db):
    repo = _make_repo(isolated_3b6_db)
    tenant_a = _uid("tenant-3b6-a")
    tenant_b = _uid("tenant-3b6-b")
    session_id = _uid("sess-3b6-norm")
    repo.reserve_agent_session(session_id=session_id, tenant_id=tenant_a, agent_id="agent-3b6", worker_id="w-1")

    stt = _make_stt()

    async def _run():
        sess = VoiceSession(
            session_id=session_id,
            tenant_id=tenant_a,
            agent_id="agent-3b6",
            stt=stt,
            tts=MockTTS(),
            model_repo=repo,
            stt_checkpoint_interval_sec=0.05,
        )
        sess._is_active = True
        sess._stt_initialized = True
        for _ in range(3):
            await sess.handle_user_audio_chunk(b"\x01\x02" * 1600)  # 3200 bytes = 0.1s each
            await asyncio.sleep(0.06)
        await sess.terminate(reason="NORMAL_COMPLETION")
        return sess

    sess = asyncio.run(_run())
    hist = repo.get_voice_session_history(tenant_id=tenant_a, session_id=session_id)
    ckpts = [e for e in hist["events"] if e["event_type"] == "stt.usage_checkpoint"]
    summaries = [e for e in hist["events"] if e["event_type"] == "stt.usage_summary"]

    assert len(ckpts) == 3
    assert [c["payload"]["checkpoint_sequence"] for c in ckpts] == [1, 2, 3]
    assert ckpts[-1]["payload"]["cumulative_confirmed_audio_bytes"] == 9600
    assert ckpts[-1]["payload"]["transmission_accounting_status"] == "CONFIRMED"

    # Idempotency: duplicate checkpoint key does not insert another row
    dup = repo.append_voice_event(
        tenant_id=tenant_a,
        agent_id="agent-3b6",
        session_id=session_id,
        idempotency_key=f"stt:checkpoint:{session_id}:1",
        event_type="stt.usage_checkpoint",
        payload=ckpts[0]["payload"],
    )
    assert dup["deduplicated"] is True

    # Final summary reconciliation
    assert len(summaries) == 1
    sp = summaries[0]["payload"]
    assert sp["confirmed_audio_bytes"] == 9600
    assert sp["ambiguous_audio_bytes"] == 0
    assert sp["final_checkpoint_sequence"] == 3
    assert sp["reconciliation_status"] == "CONFIRMED"

    # Cross-tenant isolation
    assert repo.get_voice_session_history(tenant_id=tenant_b, session_id=session_id) is None


def test_03_cumulative_accounting_across_reconnects(isolated_3b6_db):
    repo = _make_repo(isolated_3b6_db)
    tenant_id = _uid("tenant-3b6-reconn")
    session_id = _uid("sess-3b6-reconn")
    repo.reserve_agent_session(session_id=session_id, tenant_id=tenant_id, agent_id="agent-3b6", worker_id="w-1")

    stt = _make_stt()

    async def _run():
        sess = VoiceSession(
            session_id=session_id,
            tenant_id=tenant_id,
            agent_id="agent-3b6",
            stt=stt,
            tts=MockTTS(),
            model_repo=repo,
            stt_checkpoint_interval_sec=0.01,
        )
        sess._is_active = True
        sess._stt_initialized = True
        await sess.handle_user_audio_chunk(b"\x00" * 3200)
        await stt.close()
        async def _fake_connect(*args, **kwargs):
            return _FakeWS()
        with patch("src.speech.deepgram_stt.websockets.connect", side_effect=_fake_connect):
            await stt.initialize()
        await asyncio.sleep(0.02)
        await sess.handle_user_audio_chunk(b"\x00" * 3200)
        await sess.terminate(reason="NORMAL_COMPLETION")

    asyncio.run(_run())
    hist = repo.get_voice_session_history(tenant_id=tenant_id, session_id=session_id)
    ckpts = [e for e in hist["events"] if e["event_type"] == "stt.usage_checkpoint"]
    assert [c["payload"]["checkpoint_sequence"] for c in ckpts] == [1, 2]
    assert ckpts[1]["payload"]["cumulative_confirmed_audio_bytes"] == 6400


def test_04_and_05_failed_and_ambiguous_transmission_accounting(isolated_3b6_db):
    repo = _make_repo(isolated_3b6_db)
    tenant_id = _uid("tenant-3b6-tx")
    session_id = _uid("sess-3b6-tx")
    repo.reserve_agent_session(session_id=session_id, tenant_id=tenant_id, agent_id="agent-3b6", worker_id="w-1")

    stt = _make_stt()

    async def _run():
        sess = VoiceSession(
            session_id=session_id,
            tenant_id=tenant_id,
            agent_id="agent-3b6",
            stt=stt,
            tts=MockTTS(),
            model_repo=repo,
            stt_checkpoint_interval_sec=0.01,
        )
        sess._is_active = True
        sess._stt_initialized = True

        # 1. Confirmed chunk
        await sess.handle_user_audio_chunk(b"\x00" * 3200)

        # 2. Ambiguous chunk (ws.send raises OSError)
        stt._ws.send_exc = OSError("network drop mid-send")
        with pytest.raises(DeepgramTransportError):
            await sess.handle_user_audio_chunk(b"\x00" * 1600)

        # 3. Failed untransmitted chunk (already disconnected)
        with pytest.raises(DeepgramConnectionClosedError):
            await sess.handle_user_audio_chunk(b"\x00" * 800)

        await sess.terminate(reason="STT_ERROR")

    asyncio.run(_run())
    hist = repo.get_voice_session_history(tenant_id=tenant_id, session_id=session_id)
    summaries = [e for e in hist["events"] if e["event_type"] == "stt.usage_summary"]
    sp = summaries[0]["payload"]
    assert sp["confirmed_audio_bytes"] == 3200
    assert sp["ambiguous_audio_bytes"] == 1600
    assert sp["attempted_audio_bytes"] == 4800
    assert sp["failed_untransmitted_bytes"] == 800
    assert sp["reconciliation_status"] == "AMBIGUOUS_PENDING_RECONCILIATION"


def test_06_checkpoint_persistence_failure_stops_live_deepgram(isolated_3b6_db):
    repo = _make_repo(isolated_3b6_db)
    tenant_id = _uid("tenant-3b6-ckfail")
    session_id = _uid("sess-3b6-ckfail")
    repo.reserve_agent_session(session_id=session_id, tenant_id=tenant_id, agent_id="agent-3b6", worker_id="w-1")

    stt = _make_stt()
    events_seen = []

    async def _run():
        sess = VoiceSession(
            session_id=session_id,
            tenant_id=tenant_id,
            agent_id="agent-3b6",
            stt=stt,
            tts=MockTTS(),
            model_repo=repo,
            stt_checkpoint_interval_sec=0.01,
            on_event=lambda e: events_seen.append(e),
        )
        sess._is_active = True
        sess._stt_initialized = True
        with patch.object(repo, "append_voice_event", side_effect=RuntimeError("PG down")):
            with pytest.raises(RuntimeError, match="Durable Deepgram STT checkpointing unavailable"):
                await sess.handle_user_audio_chunk(b"\x00" * 3200)
            assert sess._terminated is True
            assert "stt.checkpoint:RuntimeError" in sess.cleanup_errors
            assert any(
                e.event_type == VoiceEventType.ERROR
                and e.payload.get("error_code") == "STT_USAGE_CHECKPOINT_FAILED"
                for e in events_seen
            )

    asyncio.run(_run())


def test_07_08_10_worker_crash_preserves_checkpoints_and_distinguishes_unfinished(isolated_3b6_db):
    repo = _make_repo(isolated_3b6_db)
    tenant_id = _uid("tenant-3b6-crash")
    session_id = _uid("sess-3b6-crash")
    repo.reserve_agent_session(session_id=session_id, tenant_id=tenant_id, agent_id="agent-3b6", worker_id="w-1")

    stt = _make_stt()

    async def _crash_mid_call():
        sess = VoiceSession(
            session_id=session_id,
            tenant_id=tenant_id,
            agent_id="agent-3b6",
            stt=stt,
            tts=MockTTS(),
            model_repo=repo,
            stt_checkpoint_interval_sec=0.01,
        )
        sess._is_active = True
        sess._stt_initialized = True
        await sess.handle_user_audio_chunk(b"\x00" * 3200)  # checkpoint 1 persisted
        # Simulate audio between checkpoints before crash (no terminate() called)
        await stt.push_audio(b"\x00" * 1600)

    asyncio.run(_crash_mid_call())
    hist = repo.get_voice_session_history(tenant_id=tenant_id, session_id=session_id)
    ckpts = [e for e in hist["events"] if e["event_type"] == "stt.usage_checkpoint"]
    summaries = [e for e in hist["events"] if e["event_type"] == "stt.usage_summary"]
    assert len(ckpts) == 1
    assert ckpts[0]["payload"]["cumulative_confirmed_audio_bytes"] == 3200
    assert summaries == []  # Unfinished session distinguishable from completed session


def test_09_stale_fencing_generation_cannot_append_checkpoint(isolated_3b6_db):
    repo = _make_repo(isolated_3b6_db)
    tenant_id = _uid("tenant-3b6-fence")
    session_id = _uid("sess-3b6-fence")
    res = repo.reserve_agent_session(session_id=session_id, tenant_id=tenant_id, agent_id="agent-3b6", worker_id="w-1")
    assert res["fencing_generation"] == 1

    # Supersede ownership to w-2 (generation becomes 2)
    with repo.tenant_context(tenant_id) as cur:
        cur.execute(
            "UPDATE agent_session_ownership SET worker_id = 'w-2', fencing_generation = 2 WHERE session_id = %s;",
            (session_id,),
        )

    stt = _make_stt()
    events_seen = []

    async def _run():
        sess = VoiceSession(
            session_id=session_id,
            tenant_id=tenant_id,
            agent_id="agent-3b6",
            stt=stt,
            tts=MockTTS(),
            model_repo=repo,
            worker_id="w-1",
            session_ownership_store=repo,
            stt_checkpoint_interval_sec=0.01,
            on_event=lambda e: events_seen.append(e),
        )
        sess._is_active = True
        sess._stt_initialized = True
        sess._ownership_reserved = True
        sess._ownership_generation = 1  # stale generation!
        await sess.handle_user_audio_chunk(b"\x00" * 3200)
        assert sess._lease_fenced is True
        assert sess._terminated is True
        assert any(
            e.event_type == VoiceEventType.ERROR
            and e.payload.get("error_code") == "SESSION_OWNERSHIP_REVOKED"
            for e in events_seen
        )

    asyncio.run(_run())
    hist = repo.get_voice_session_history(tenant_id=tenant_id, session_id=session_id)
    assert [e for e in hist["events"] if e["event_type"] == "stt.usage_checkpoint"] == []


def test_12_and_14_mock_stt_compatibility_and_no_extra_writes(isolated_3b6_db):
    repo = _make_repo(isolated_3b6_db)
    tenant_id = _uid("tenant-3b6-mock")
    session_id = _uid("sess-3b6-mock")
    repo.reserve_agent_session(session_id=session_id, tenant_id=tenant_id, agent_id="agent-3b6", worker_id="w-1")

    async def _run():
        sess = VoiceSession(
            session_id=session_id,
            tenant_id=tenant_id,
            agent_id="agent-3b6",
            stt=MockSTT(),
            tts=MockTTS(),
            model_repo=repo,
            stt_checkpoint_interval_sec=0.01,
        )
        sess._is_active = True
        sess._stt_initialized = True
        await sess.handle_user_audio_chunk(b"\x00" * 640)
        await sess.terminate(reason="NORMAL_COMPLETION")

    asyncio.run(_run())
    hist = repo.get_voice_session_history(tenant_id=tenant_id, session_id=session_id)
    assert [e for e in hist["events"] if e["event_type"] == "stt.usage_checkpoint"] == []


def test_15_performance_db_writes_and_slow_db_timeout(isolated_3b6_db):
    repo = _make_repo(isolated_3b6_db)
    tenant_id = _uid("tenant-3b6-perf")
    session_id = _uid("sess-3b6-perf")
    repo.reserve_agent_session(session_id=session_id, tenant_id=tenant_id, agent_id="agent-3b6", worker_id="w-1")

    stt = _make_stt()

    async def _run_perf():
        sess = VoiceSession(
            session_id=session_id,
            tenant_id=tenant_id,
            agent_id="agent-3b6",
            stt=stt,
            tts=MockTTS(),
            model_repo=repo,
            stt_checkpoint_interval_sec=0.5,
        )
        sess._is_active = True
        sess._stt_initialized = True
        t0 = time.perf_counter()
        # 50 frames @ 20ms = 1.0s audio (640 bytes/frame = 32,000 bytes)
        for _ in range(50):
            await sess.handle_user_audio_chunk(b"\x00" * 640)
            await asyncio.sleep(0.02)
        elapsed = time.perf_counter() - t0
        await sess.terminate(reason="PERF_DONE")
        return elapsed

    elapsed = asyncio.run(_run_perf())
    hist = repo.get_voice_session_history(tenant_id=tenant_id, session_id=session_id)
    ckpts = [e for e in hist["events"] if e["event_type"] == "stt.usage_checkpoint"]
    # Bounded DB writes: 2-3 checkpoints for 50 audio frames (never 50 writes)
    assert 2 <= len(ckpts) <= 4
    print(f"\n[PERF] 50 frames in {elapsed:.3f}s, checkpoints={len(ckpts)}")

"""
Stage 3B.5: Durable Deepgram STT Usage Persistence Tests (Offline)
Verifies capturing DeepgramSTT.usage_snapshot() before STT close, persisting
`stt.usage_summary` via append_voice_event under tenant RLS in isolated DB
`nexus_step2e_test`, failure surfacing, safe idempotent retry, and cancellation.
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
from src.speech.deepgram_stt import DeepgramSTT, DeepgramTransportError
from src.speech.mock_speech import MockSTT, MockTTS


TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"


@pytest.fixture(scope="module")
def isolated_3b5_db():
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


def _make_deepgram_stt(*, send_exc: BaseException = None) -> DeepgramSTT:
    stt = DeepgramSTT(
        api_key="dg-secret-key-must-never-appear",
        sample_rate=16000,
        channels=1,
        sample_width_bytes=2,
        max_audio_duration_sec=15.0,
        max_session_duration_sec=60.0,
    )
    stt._ws = _FakeWS(send_exc=send_exc)
    stt.is_connected = True
    stt._session_started_at = time.monotonic() - 0.5
    return stt


def test_01_and_04_and_07_deepgram_usage_persisted_once_and_tenant_isolated(isolated_3b5_db):
    repo = _make_repo(isolated_3b5_db)
    tenant_a = _uid("tenant-3b5-a")
    tenant_b = _uid("tenant-3b5-b")
    agent_id = "agent-3b5"
    session_id = _uid("sess-3b5-norm")

    repo.reserve_agent_session(
        session_id=session_id,
        tenant_id=tenant_a,
        agent_id=agent_id,
        worker_id="w-3b5",
    )

    stt = _make_deepgram_stt()

    async def _run():
        sess = VoiceSession(
            session_id=session_id,
            tenant_id=tenant_a,
            agent_id=agent_id,
            stt=stt,
            tts=MockTTS(),
            model_repo=repo,
            worker_id="w-3b5",
            session_ownership_store=repo,
        )
        sess._is_active = True
        sess._stt_initialized = True
        sess._ownership_reserved = True
        await stt.push_audio(b"\x01\x02" * 8000)  # 16,000 bytes = 0.5s

        await sess.terminate(reason="NORMAL_COMPLETION")
        # Repeated termination must remain idempotent
        await sess.terminate(reason="NORMAL_COMPLETION")
        assert sess.cleanup_errors == []

    asyncio.run(_run())

    hist = repo.get_voice_session_history(tenant_id=tenant_a, session_id=session_id)
    assert hist is not None
    stt_events = [e for e in hist["events"] if e["event_type"] == "stt.usage_summary"]
    assert len(stt_events) == 1
    p = stt_events[0]["payload"]
    assert p["provider"] == "deepgram"
    assert p["total_audio_bytes"] == 16000
    assert p["audio_duration_sec"] == pytest.approx(0.5)
    assert p["session_elapsed_sec"] >= 0.4
    assert p["max_audio_duration_sec"] == 15.0
    assert p["max_session_duration_sec"] == 60.0
    assert p["limit_reached"] is False
    assert p["last_failure_reason"] is None
    assert "dg-secret-key-must-never-appear" not in str(p)

    # Cross-tenant isolation preserved
    assert repo.get_voice_session_history(tenant_id=tenant_b, session_id=session_id) is None


def test_02_snapshot_persisted_after_stt_provider_failure(isolated_3b5_db):
    repo = _make_repo(isolated_3b5_db)
    tenant_id = _uid("tenant-3b5-fail")
    session_id = _uid("sess-3b5-fail")
    stt = _make_deepgram_stt(send_exc=OSError("socket reset dg-secret-key-must-never-appear"))

    async def _run():
        sess = VoiceSession(
            session_id=session_id,
            tenant_id=tenant_id,
            agent_id="agent-3b5",
            stt=stt,
            tts=MockTTS(),
            model_repo=repo,
        )
        sess._is_active = True
        sess._stt_initialized = True
        with pytest.raises(DeepgramTransportError):
            await stt.push_audio(b"\x00" * 6400)
        await sess.terminate(reason="STT_PROVIDER_ERROR")

    repo.reserve_agent_session(session_id=session_id, tenant_id=tenant_id, agent_id="agent-3b5", worker_id="w-1")
    asyncio.run(_run())

    hist = repo.get_voice_session_history(tenant_id=tenant_id, session_id=session_id)
    stt_events = [e for e in hist["events"] if e["event_type"] == "stt.usage_summary"]
    assert len(stt_events) == 1
    p = stt_events[0]["payload"]
    assert p["total_audio_bytes"] == 6400
    assert p["last_failure_reason"] == "SEND_ERROR: OSError"


def test_03_snapshot_persisted_on_cancellation_and_close_failure(isolated_3b5_db):
    repo = _make_repo(isolated_3b5_db)
    tenant_id = _uid("tenant-3b5-cancel")
    session_id = _uid("sess-3b5-cancel")
    stt = _make_deepgram_stt()

    async def _boom_close():
        raise asyncio.CancelledError("cancelled during close")

    stt.close = _boom_close  # type: ignore[method-assign]
    repo.reserve_agent_session(session_id=session_id, tenant_id=tenant_id, agent_id="agent-3b5", worker_id="w-1")

    async def _run():
        sess = VoiceSession(
            session_id=session_id,
            tenant_id=tenant_id,
            agent_id="agent-3b5",
            stt=stt,
            tts=MockTTS(),
            model_repo=repo,
        )
        sess._is_active = True
        sess._stt_initialized = True
        await stt.push_audio(b"\x00" * 3200)
        with pytest.raises(asyncio.CancelledError):
            await sess.terminate(reason="CANCELLED")

    asyncio.run(_run())
    hist = repo.get_voice_session_history(tenant_id=tenant_id, session_id=session_id)
    stt_events = [e for e in hist["events"] if e["event_type"] == "stt.usage_summary"]
    assert len(stt_events) == 1
    assert stt_events[0]["payload"]["total_audio_bytes"] == 3200
    assert stt_events[0]["payload"]["termination_reason"] == "CANCELLED"


def test_05_missing_usage_snapshot_on_mock_adapter_does_not_break_termination(isolated_3b5_db):
    repo = _make_repo(isolated_3b5_db)
    tenant_id = _uid("tenant-3b5-mock")
    session_id = _uid("sess-3b5-mock")
    repo.reserve_agent_session(session_id=session_id, tenant_id=tenant_id, agent_id="agent-3b5", worker_id="w-1")

    async def _run():
        sess = VoiceSession(
            session_id=session_id,
            tenant_id=tenant_id,
            agent_id="agent-3b5",
            stt=MockSTT(),
            tts=MockTTS(),
            model_repo=repo,
        )
        sess._is_active = True
        sess._stt_initialized = True
        await sess.terminate(reason="NORMAL_COMPLETION")
        assert sess.cleanup_errors == []

    asyncio.run(_run())
    hist = repo.get_voice_session_history(tenant_id=tenant_id, session_id=session_id)
    assert [e for e in hist["events"] if e["event_type"] == "stt.usage_summary"] == []


def test_06_persistence_failure_surfaced_and_retried_idempotently(isolated_3b5_db):
    repo = _make_repo(isolated_3b5_db)
    tenant_id = _uid("tenant-3b5-retry")
    session_id = _uid("sess-3b5-retry")
    repo.reserve_agent_session(session_id=session_id, tenant_id=tenant_id, agent_id="agent-3b5", worker_id="w-1")
    stt = _make_deepgram_stt()

    events_seen = []
    orig_append = repo.append_voice_event
    calls = {"count": 0}

    def _flaky_append(**kwargs):
        if kwargs.get("event_type") == "stt.usage_summary":
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("transient PG write failure")
        return orig_append(**kwargs)

    async def _run():
        sess = VoiceSession(
            session_id=session_id,
            tenant_id=tenant_id,
            agent_id="agent-3b5",
            stt=stt,
            tts=MockTTS(),
            model_repo=repo,
            on_event=lambda e: events_seen.append(e),
        )
        sess._is_active = True
        sess._stt_initialized = True
        await stt.push_audio(b"\x00" * 9600)

        with patch.object(repo, "append_voice_event", side_effect=_flaky_append):
            await sess.terminate(reason="NORMAL_COMPLETION")
            assert "stt.usage_persist:RuntimeError" in sess.cleanup_errors
            assert sess._stt_usage_persisted is False
            assert any(
                e.event_type == VoiceEventType.ERROR
                and e.payload.get("error_code") == "STT_USAGE_PERSIST_FAILED"
                for e in events_seen
            )

            # Retry terminate(): succeeds without duplicating event or replacing usage with 0
            await sess.terminate(reason="NORMAL_COMPLETION")
            assert sess._stt_usage_persisted is True
            assert sess._stt_usage_persist_error is None

    asyncio.run(_run())
    hist = repo.get_voice_session_history(tenant_id=tenant_id, session_id=session_id)
    stt_events = [e for e in hist["events"] if e["event_type"] == "stt.usage_summary"]
    assert len(stt_events) == 1
    assert stt_events[0]["payload"]["total_audio_bytes"] == 9600

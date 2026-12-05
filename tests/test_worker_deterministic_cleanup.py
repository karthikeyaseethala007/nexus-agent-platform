"""
Regression tests for deterministic PostgreSQL repository and LiveKit AudioStream cleanup.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
VOICE_AGENT_DIR = ROOT_DIR / "poc" / "voice-agent"
if str(VOICE_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(VOICE_AGENT_DIR))

from src.core import livekit_worker
from src.core.config_schema import load_and_validate_runtime_config
from src.core.livekit_worker import (
    WorkerRuntimeDependencies,
    bootstrap_worker_dependencies,
    consume_participant_audio,
    nexus_voice_entrypoint,
    run_worker_async,
)
from src.speech.mock_speech import MockSTT, MockTTS


def _make_fake_repo(*, close_exc: Exception = None):
    repo = MagicMock()
    repo.crypto = None
    repo.health_check.return_value = True
    repo.get_agent.return_value = None
    repo.close_calls = 0

    def _close():
        repo.close_calls += 1
        if close_exc is not None:
            raise close_exc

    repo.close.side_effect = _close
    return repo


def _make_fake_ctx():
    room = MagicMock()
    room.name = "room-clean-1"
    room.metadata = ""
    room.remote_participants = {}
    room.local_participant = MagicMock()
    room.local_participant.publish_track = MagicMock(return_value=asyncio.sleep(0))

    async def _connect(**kwargs):
        return None

    async def _disconnect():
        return None

    room.connect = _connect
    room.disconnect = _disconnect
    callbacks = {}

    def _on(event):
        def _reg(fn):
            callbacks[event] = fn
            return fn
        return _reg

    room.on = _on
    ctx = SimpleNamespace(room=room, job=SimpleNamespace(id="job-clean-1", metadata=""), connect=_connect)
    return ctx, callbacks


def test_01_internally_created_child_repository_closed_once(monkeypatch):
    monkeypatch.setenv("NEXUS_ENV", "development")
    monkeypatch.setenv("NEXUS_STT_PROVIDER", "mock")
    monkeypatch.setenv("NEXUS_TTS_PROVIDER", "mock")
    monkeypatch.setattr(livekit_worker, "_WORKER_DEPS", None)
    monkeypatch.setattr(livekit_worker, "_WORKER_COORDINATOR", None)

    fake_repo = _make_fake_repo()
    cfg = load_and_validate_runtime_config(role="worker")
    fake_deps = WorkerRuntimeDependencies(
        config=cfg,
        kms_provider=MagicMock(),
        model_repo=fake_repo,
        telephony_repo=MagicMock(),
        model_manager=MagicMock(),
        owns_model_repo=True,
    )
    ctx, _callbacks = _make_fake_ctx()

    with patch.object(livekit_worker, "bootstrap_worker_dependencies", return_value=fake_deps):
        with patch.object(livekit_worker, "LiveKitVoiceAgent", side_effect=RuntimeError("boom-before-join")):
            with pytest.raises(RuntimeError, match="boom-before-join"):
                asyncio.run(nexus_voice_entrypoint(ctx, stt=MockSTT(), tts=MockTTS()))

    assert fake_repo.close_calls == 1


def test_02_injected_repository_not_closed_by_child_entrypoint(monkeypatch):
    monkeypatch.setenv("NEXUS_ENV", "development")
    monkeypatch.setattr(livekit_worker, "_WORKER_DEPS", None)
    monkeypatch.setattr(livekit_worker, "_WORKER_COORDINATOR", None)

    fake_repo = _make_fake_repo()
    cfg = load_and_validate_runtime_config(role="worker")
    injected_deps = WorkerRuntimeDependencies(
        config=cfg,
        kms_provider=MagicMock(),
        model_repo=fake_repo,
        telephony_repo=MagicMock(),
        model_manager=MagicMock(),
        owns_model_repo=True,  # even if True, caller injected deps into entrypoint
    )
    ctx, _ = _make_fake_ctx()

    with patch.object(livekit_worker, "LiveKitVoiceAgent", side_effect=RuntimeError("boom-injected")):
        with pytest.raises(RuntimeError, match="boom-injected"):
            asyncio.run(nexus_voice_entrypoint(ctx, deps=injected_deps, stt=MockSTT(), tts=MockTTS()))

    assert fake_repo.close_calls == 0


def test_03_and_05_parent_repository_closed_after_active_jobs_finish(monkeypatch):
    monkeypatch.setenv("NEXUS_ENV", "development")
    monkeypatch.setenv("NEXUS_STT_PROVIDER", "mock")
    monkeypatch.setenv("NEXUS_TTS_PROVIDER", "mock")

    events = []
    fake_repo = _make_fake_repo()
    orig_close = fake_repo.close.side_effect

    def _tracked_close():
        events.append("repo_closed")
        orig_close()

    fake_repo.close.side_effect = _tracked_close
    cfg = load_and_validate_runtime_config(role="worker")
    owned_deps = WorkerRuntimeDependencies(
        config=cfg,
        kms_provider=MagicMock(),
        model_repo=fake_repo,
        telephony_repo=MagicMock(),
        model_manager=MagicMock(),
        owns_model_repo=True,
    )
    coord = MagicMock()
    coord.worker_id = "w-test"
    coord.start.return_value = None
    coord.begin_drain.return_value = None

    async def _coord_shutdown():
        events.append("coord_shutdown")

    coord.shutdown = _coord_shutdown

    async def _server_runner(_d, _c):
        events.append("job_started")
        await asyncio.sleep(0.02)
        assert fake_repo.close_calls == 0
        events.append("job_finished")

    with patch.object(livekit_worker, "bootstrap_worker_dependencies", return_value=owned_deps):
        asyncio.run(run_worker_async(coordinator=coord, server_runner=_server_runner))

    assert fake_repo.close_calls == 1
    assert events == ["job_started", "job_finished", "coord_shutdown", "repo_closed"]


def test_04_partial_init_failure_closes_owned_repo_and_preserves_exception(monkeypatch):
    monkeypatch.setenv("NEXUS_ENV", "development")
    monkeypatch.setenv("NEXUS_KMS_BACKEND", "local_dev")
    fake_repo = _make_fake_repo(close_exc=OSError("secondary close failure"))
    fake_kms = MagicMock()
    fake_kms.health_check.return_value = True

    with patch.object(livekit_worker, "PostgresModelRepository", return_value=fake_repo):
        with patch.object(livekit_worker, "PostgresTelephonyRepository", side_effect=RuntimeError("telephony-init-failed")):
            with pytest.raises(RuntimeError, match="telephony-init-failed"):
                bootstrap_worker_dependencies(kms_provider=fake_kms, verify_health=True)

    assert fake_repo.close_calls == 1


class _FakeAudioStream:
    def __init__(self, items):
        self._items = list(items)
        self.close_calls = 0

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._items:
            raise StopAsyncIteration
        item = self._items.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    async def aclose(self):
        self.close_calls += 1


def test_06_audiostream_closes_on_normal_completion():
    agent = MagicMock()
    agent.is_connected = True
    pushed = []

    async def _push(frame):
        pushed.append(frame)

    agent.push_audio_frame = _push
    stream = _FakeAudioStream(["f1", "f2"])
    asyncio.run(consume_participant_audio(agent, stream))
    assert pushed == ["f1", "f2"]
    assert stream.close_calls == 1


def test_07_audiostream_closes_on_cancellation():
    agent = MagicMock()
    agent.is_connected = True

    async def _push(frame):
        raise asyncio.CancelledError()

    agent.push_audio_frame = _push
    stream = _FakeAudioStream(["f1"])
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(consume_participant_audio(agent, stream))
    assert stream.close_calls == 1


def test_08_and_09_audiostream_closes_on_error_and_preserves_original_exception():
    agent = MagicMock()
    agent.is_connected = True

    async def _push(frame):
        raise ValueError("frame-processing-boom")

    agent.push_audio_frame = _push
    stream = _FakeAudioStream(["f1"])

    async def _failing_aclose():
        stream.close_calls += 1
        raise RuntimeError("aclose-secondary-boom")

    stream.aclose = _failing_aclose
    with pytest.raises(ValueError, match="frame-processing-boom"):
        asyncio.run(consume_participant_audio(agent, stream))
    assert stream.close_calls == 1


def test_10_to_16_sigterm_sigint_drain_ordering_and_idempotency(monkeypatch):
    import os
    import signal

    monkeypatch.setenv("NEXUS_ENV", "development")
    monkeypatch.setenv("NEXUS_STT_PROVIDER", "mock")
    monkeypatch.setenv("NEXUS_TTS_PROVIDER", "mock")

    for sig in (signal.SIGTERM, signal.SIGINT):
        events = []
        fake_repo = _make_fake_repo()
        orig_close = fake_repo.close.side_effect

        def _tracked_close():
            events.append("repo_closed")
            orig_close()

        fake_repo.close.side_effect = _tracked_close
        cfg = load_and_validate_runtime_config(role="worker")
        owned_deps = WorkerRuntimeDependencies(
            config=cfg,
            kms_provider=MagicMock(),
            model_repo=fake_repo,
            telephony_repo=MagicMock(),
            model_manager=MagicMock(),
            owns_model_repo=True,
        )

        coord = livekit_worker.WorkerCoordinator(
            worker_id=f"w-sig-{sig.name}",
            tenant_id="tenant-sig",
            model_repo=fake_repo,
        )
        coord.start = lambda: events.append("coord_start")
        orig_begin_drain = coord.begin_drain

        def _begin_drain():
            coord._draining = True
            events.append("begin_drain")

        coord.begin_drain = _begin_drain

        async def _coord_shutdown():
            events.append("coord_shutdown")

        coord.shutdown = _coord_shutdown

        stop_evt = None

        class _FakeAgentServer:
            def __init__(self):
                self.drain_calls = 0
                self.aclose_calls = 0

            async def run(self):
                nonlocal stop_evt
                stop_evt = asyncio.Event()
                await stop_evt.wait()
                events.append("server_run_exited")

            async def drain(self):
                self.drain_calls += 1
                events.append("server_drain_start")
                await asyncio.sleep(0.01)
                events.append("server_drain_done")

            async def aclose(self):
                self.aclose_calls += 1
                events.append("server_aclose")
                if stop_evt is not None:
                    stop_evt.set()

        fake_srv = _FakeAgentServer()

        async def _run():
            with patch.object(livekit_worker, "bootstrap_worker_dependencies", return_value=owned_deps):
                with patch.object(livekit_worker.AgentServer, "from_server_options", return_value=fake_srv):
                    task = asyncio.create_task(run_worker_async(coordinator=coord, worker_http_port=0))
                    await asyncio.sleep(0.03)
                    # Repeated signal delivery must be idempotent
                    os.kill(os.getpid(), sig)
                    os.kill(os.getpid(), sig)
                    await task

        asyncio.run(_run())
        assert coord.is_accepting_sessions is False
        assert fake_srv.drain_calls == 1
        assert fake_srv.aclose_calls == 1
        assert fake_repo.close_calls == 1
        assert events == [
            "coord_start",
            "begin_drain",
            "server_drain_start",
            "server_drain_done",
            "server_aclose",
            "server_run_exited",
            "coord_shutdown",
            "repo_closed",
        ]

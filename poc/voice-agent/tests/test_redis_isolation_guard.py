"""
Offline unit tests for Scratch Redis Isolation Guard and Stage 3K Redis executor.
Exercises negative checks (non-loopback, wrong port, missing opt-in, collision with
NEXUS_REDIS_URL, missing/mismatched scratch marker) and positive round-trip with
a fake in-memory Redis client.
"""

from __future__ import annotations

import json
import pytest

from src.core.external_acceptance import AcceptanceStatus, run_acceptance_harness
from src.core.redis_guard import (
    ISOLATED_TEST_REDIS_PORT,
    SCRATCH_REDIS_MARKER_KEY,
    SCRATCH_REDIS_MARKER_VALUE,
    IsolatedRedisIdentityError,
    assert_isolated_test_redis_url,
    assert_scratch_redis_marker_on_client,
)


class _FakeRedisClient:
    def __init__(self, initial: dict | None = None):
        self.data = dict(initial or {})
        self.deleted = []

    def ping(self):
        return True

    def get(self, key: str):
        return self.data.get(key)

    def exists(self, key: str) -> int:
        return 1 if key in self.data else 0

    def setex(self, key: str, ttl: int, value: str):
        self.data[key] = value
        return True

    def delete(self, key: str):
        self.deleted.append(key)
        self.data.pop(key, None)
        return 1


def test_redis_guard_blocks_missing_opt_in_non_loopback_wrong_port_and_collisions():
    valid_url = f"redis://:ScratchPass99@127.0.0.1:{ISOLATED_TEST_REDIS_PORT}/0"

    # 1. Missing destructive opt-in
    with pytest.raises(IsolatedRedisIdentityError, match="NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS=1"):
        assert_isolated_test_redis_url(valid_url, env={})

    # 2. Non-loopback host (never leaks password)
    with pytest.raises(IsolatedRedisIdentityError) as exc_host:
        assert_isolated_test_redis_url(
            f"rediss://:SecretRedis99@redis.prod.internal:{ISOLATED_TEST_REDIS_PORT}/0",
            env={"NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS": "1"},
        )
    assert "SecretRedis99" not in str(exc_host.value)

    # 3. Wrong port (e.g. default 6379)
    with pytest.raises(IsolatedRedisIdentityError, match=str(ISOLATED_TEST_REDIS_PORT)):
        assert_isolated_test_redis_url(
            "redis://:SecretRedis99@127.0.0.1:6379/0",
            env={"NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS": "1"},
        )

    # 4. Collision with NEXUS_REDIS_URL (localhost vs 127.0.0.1 on same port/db)
    with pytest.raises(IsolatedRedisIdentityError, match="NEXUS_REDIS_URL"):
        assert_isolated_test_redis_url(
            f"redis://:ScratchPass99@localhost:{ISOLATED_TEST_REDIS_PORT}/0",
            env={
                "NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS": "1",
                "NEXUS_REDIS_URL": f"rediss://:ProdPass99@127.0.0.1:{ISOLATED_TEST_REDIS_PORT}/0",
            },
        )


def test_redis_scratch_marker_verification_fails_closed():
    with pytest.raises(IsolatedRedisIdentityError, match="nexus:scratch_marker"):
        assert_scratch_redis_marker_on_client(_FakeRedisClient({}))

    with pytest.raises(IsolatedRedisIdentityError, match="nexus:scratch_marker"):
        assert_scratch_redis_marker_on_client(_FakeRedisClient({SCRATCH_REDIS_MARKER_KEY: "WRONG_VALUE"}))

    assert_scratch_redis_marker_on_client(_FakeRedisClient({SCRATCH_REDIS_MARKER_KEY: SCRATCH_REDIS_MARKER_VALUE}))


def test_redis_acceptance_blocks_fallback_and_passes_with_fake_scratch_client(monkeypatch):
    # Fallback to NEXUS_REDIS_URL must be blocked and secret redacted
    blocked = run_acceptance_harness(
        groups=["redis"],
        env={
            "NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS": "1",
            "NEXUS_REDIS_URL": "rediss://:ProdSecret99@prod-redis:6379/0",
        },
    )
    assert blocked["exit_code"] == 2
    redis_group = next(g for g in blocked["groups"] if g["group"] == "redis")
    assert redis_group["status"] == AcceptanceStatus.BLOCKED.value
    assert "ProdSecret99" not in json.dumps(blocked)

    # Positive offline run with fake Redis client carrying scratch marker
    fake_client = _FakeRedisClient({SCRATCH_REDIS_MARKER_KEY: SCRATCH_REDIS_MARKER_VALUE})
    monkeypatch.setattr("redis.Redis.from_url", lambda *a, **kw: fake_client)

    passed = run_acceptance_harness(
        groups=["redis"],
        env={
            "NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS": "1",
            "NEXUS_REDIS_TEST_URL": f"redis://:ScratchSecret99@127.0.0.1:{ISOLATED_TEST_REDIS_PORT}/0",
        },
    )
    assert passed["exit_code"] == 0
    assert passed["counts"]["PASS"] == 1
    serialized = json.dumps(passed)
    assert "ScratchSecret99" not in serialized
    assert len(fake_client.deleted) == 1


def test_redis_guard_blocks_query_tricks_ipv6_ffff_userinfo_unix_and_cross_db_collisions():
    # 1. db= / host= / port= query parameters rejected
    for bad_q in (
        f"redis://:Pass1@127.0.0.1:{ISOLATED_TEST_REDIS_PORT}/0?db=1",
        f"redis://:Pass1@127.0.0.1:{ISOLATED_TEST_REDIS_PORT}/0?host=prod-redis",
        f"redis://:Pass1@127.0.0.1:{ISOLATED_TEST_REDIS_PORT}/0?port=6379",
    ):
        with pytest.raises(IsolatedRedisIdentityError, match="prohibited query"):
            assert_isolated_test_redis_url(bad_q, env={"NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS": "1"})

    # 2. unix:// scheme rejected
    with pytest.raises(IsolatedRedisIdentityError, match="scheme"):
        assert_isolated_test_redis_url(
            "unix:///var/run/redis.sock",
            env={"NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS": "1"},
        )

    # 3. Userinfo tricks rejected (multiple @ or non-loopback target after @)
    with pytest.raises(IsolatedRedisIdentityError, match="userinfo"):
        assert_isolated_test_redis_url(
            f"redis://user@127.0.0.1@evil.internal:{ISOLATED_TEST_REDIS_PORT}/0",
            env={"NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS": "1"},
        )
    with pytest.raises(IsolatedRedisIdentityError, match="loopback"):
        assert_isolated_test_redis_url(
            f"redis://127.0.0.1:{ISOLATED_TEST_REDIS_PORT}@evil.internal:{ISOLATED_TEST_REDIS_PORT}/0",
            env={"NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS": "1"},
        )

    # 4. IPv6 [::1] and [::ffff:127.0.0.1] accepted when isolated, and collide across different DB numbers
    for ipv6_url in (
        f"redis://:Scratch1@[::1]:{ISOLATED_TEST_REDIS_PORT}/0",
        f"redis://:Scratch1@[::ffff:127.0.0.1]:{ISOLATED_TEST_REDIS_PORT}/2",
    ):
        assert assert_isolated_test_redis_url(
            ipv6_url,
            env={"NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS": "1"},
        ) == ipv6_url

    # 5. Same host/port with DIFFERENT database number still collides with protected vars (including LiveKit Redis)
    for prot_key, prot_val in (
        ("NEXUS_REDIS_URL", f"rediss://:Prod1@127.0.0.1:{ISOLATED_TEST_REDIS_PORT}/15"),
        ("LIVEKIT_REDIS_ADDRESS", f"localhost:{ISOLATED_TEST_REDIS_PORT}"),
    ):
        with pytest.raises(IsolatedRedisIdentityError, match=prot_key):
            assert_isolated_test_redis_url(
                f"redis://:Scratch1@[::ffff:127.0.0.1]:{ISOLATED_TEST_REDIS_PORT}/0",
                env={"NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS": "1", prot_key: prot_val},
            )


def test_redis_executor_missing_or_wrong_marker_causes_zero_writes(monkeypatch):
    class _SpyRedisClient(_FakeRedisClient):
        def __init__(self, initial=None):
            super().__init__(initial)
            self.setex_calls = []

        def setex(self, key: str, ttl: int, value: str):
            self.setex_calls.append((key, ttl, value))
            return super().setex(key, ttl, value)

    for initial_data in ({}, {SCRATCH_REDIS_MARKER_KEY: "WRONG_MARKER"}):
        spy = _SpyRedisClient(initial_data)
        monkeypatch.setattr("redis.Redis.from_url", lambda *a, **kw: spy)
        report = run_acceptance_harness(
            groups=["redis"],
            redis_mode="scratch",
            env={
                "NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS": "1",
                "NEXUS_REDIS_TEST_URL": f"redis://:ScratchSecret99@127.0.0.1:{ISOLATED_TEST_REDIS_PORT}/0",
            },
        )
        assert report["exit_code"] == 1
        assert spy.setex_calls == []
        assert spy.deleted == []


def test_redis_readonly_mode_never_writes_and_blocks_when_unconfigured(monkeypatch):
    # Unconfigured -> BLOCKED (exit_code=2) in both modes
    assert run_acceptance_harness(groups=["redis"], redis_mode="readonly", env={})["exit_code"] == 2
    assert run_acceptance_harness(groups=["redis"], redis_mode="scratch", env={})["exit_code"] == 2

    class _ReadOnlySpy(_FakeRedisClient):
        def setex(self, *args, **kwargs):
            raise AssertionError("readonly mode must never call setex")

        def delete(self, *args, **kwargs):
            raise AssertionError("readonly mode must never call delete")

    spy = _ReadOnlySpy({})
    monkeypatch.setattr("redis.Redis.from_url", lambda *a, **kw: spy)
    report = run_acceptance_harness(
        groups=["redis"],
        redis_mode="readonly",
        env={"NEXUS_REDIS_URL": "rediss://:ReadOnlySecret99@prod-redis.internal:6379/0"},
    )
    assert report["exit_code"] == 0
    assert report["counts"]["PASS"] == 1
    assert "ReadOnlySecret99" not in json.dumps(report)

"""
Offline Unit Tests for Stage 3K Gated External Acceptance Harness.
"""

from __future__ import annotations

import json

from src.core.external_acceptance import (
    ALL_ACCEPTANCE_GROUPS,
    AcceptanceStatus,
    main as acceptance_main,
    run_acceptance_harness,
)


def test_missing_prerequisites_produce_blocked_and_exit_code_2():
    report = run_acceptance_harness(env={})
    assert report["exit_code"] == 2
    assert report["counts"][AcceptanceStatus.PASS.value] == 0
    assert report["counts"][AcceptanceStatus.FAIL.value] == 0
    assert report["counts"][AcceptanceStatus.BLOCKED.value] == len(ALL_ACCEPTANCE_GROUPS)
    for g in report["groups"]:
        assert g["status"] == AcceptanceStatus.BLOCKED.value


def test_individual_group_selection_marks_others_not_run():
    report = run_acceptance_harness(groups=["redis"], env={})
    assert report["exit_code"] == 2
    by_name = {g["group"]: g for g in report["groups"]}
    assert by_name["redis"]["status"] == AcceptanceStatus.BLOCKED.value
    for g in ALL_ACCEPTANCE_GROUPS:
        if g != "redis":
            assert by_name[g]["status"] == AcceptanceStatus.NOT_RUN.value


def test_exit_codes_distinguish_pass_fail_and_blocked():
    # PASS -> 0
    env_redis = {
        "NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS": "1",
        "NEXUS_REDIS_TEST_URL": "rediss://:secretPass123@127.0.0.1:16379/0",
    }
    pass_report = run_acceptance_harness(
        groups=["redis"],
        env=env_redis,
        executors={"redis": lambda e: (True, "ok")},
    )
    assert pass_report["exit_code"] == 0
    assert pass_report["counts"]["PASS"] == 1

    # FAIL -> 1 (even if another group is BLOCKED)
    fail_report = run_acceptance_harness(
        groups=["redis", "postgres"],
        env=env_redis,
        executors={"redis": lambda e: (False, "failed")},
    )
    assert fail_report["exit_code"] == 1
    assert fail_report["counts"]["FAIL"] == 1
    assert fail_report["counts"]["BLOCKED"] == 1


def test_media_providers_blocked_without_explicit_paid_opt_in():
    env = {"OPENROUTER_API_KEY": "sk-or-v1-secretkey1234567890"}
    blocked = run_acceptance_harness(groups=["media-providers"], env=env, allow_paid_provider_calls=False)
    assert blocked["exit_code"] == 2
    g = next(x for x in blocked["groups"] if x["group"] == "media-providers")
    assert g["status"] == AcceptanceStatus.BLOCKED.value
    assert "charges" in (g["cost_warning"] or "").lower()

    dry = run_acceptance_harness(groups=["media-providers"], env=env, allow_paid_provider_calls=True, dry_run=True)
    g_dry = next(x for x in dry["groups"] if x["group"] == "media-providers")
    assert g_dry["status"] == AcceptanceStatus.NOT_RUN.value


def test_secret_redaction_in_harness_output_and_exceptions(capsys):
    secret_dsn = "postgresql://nexus_app:SuperSecretDb99@db.internal:5432/nexus"
    secret_redis = "rediss://:SuperSecretRedis99@redis.internal:6379/0"
    secret_sk = "sk-or-v1-secretkey1234567890abcdef"

    def _leaky_executor(env):
        raise RuntimeError(f"boom {secret_dsn} {secret_redis} {secret_sk}")

    report = run_acceptance_harness(
        groups=["redis"],
        env={
            "NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS": "1",
            "NEXUS_REDIS_TEST_URL": "rediss://:TestRedisPass@127.0.0.1:16379/0",
            "NEXUS_REDIS_URL": secret_redis,
            "OPENROUTER_API_KEY": secret_sk,
        },
        executors={"redis": _leaky_executor},
    )
    serialized = json.dumps(report)
    assert report["exit_code"] == 1
    for secret in ("SuperSecretDb99", "SuperSecretRedis99", secret_sk):
        assert secret not in serialized


def test_insecure_fallbacks_blocked():
    env_bad = {
        "NEXUS_KMS_BACKEND": "local_dev",
        "NEXUS_OIDC_ISSUER": "https://auth.example.com/realms/nexus",
        "NEXUS_OIDC_JWKS_URL": "https://auth.example.com/realms/nexus/certs",
        "NEXUS_OIDC_ALLOWED_ALGORITHMS": "HS256",
        "NEXUS_REDIS_URL": "rediss://:pass@redis:6379/0",
    }
    report = run_acceptance_harness(groups=["oci-kms", "oidc"], env=env_bad)
    by_name = {g["group"]: g for g in report["groups"]}
    assert by_name["oci-kms"]["status"] == AcceptanceStatus.BLOCKED.value
    assert by_name["oidc"]["status"] == AcceptanceStatus.BLOCKED.value


def test_every_group_selectable_independently():
    for target_group in ALL_ACCEPTANCE_GROUPS:
        report = run_acceptance_harness(groups=[target_group], env={})
        assert report["exit_code"] == 2
        by_name = {g["group"]: g for g in report["groups"]}
        assert by_name[target_group]["status"] == AcceptanceStatus.BLOCKED.value
        for other in ALL_ACCEPTANCE_GROUPS:
            if other != target_group:
                assert by_name[other]["status"] == AcceptanceStatus.NOT_RUN.value


def test_invalid_arguments_and_group_names_return_exit_code_3(capsys):
    rc_bad_group = acceptance_main(["--group", "nonexistent-group", "--json"])
    assert rc_bad_group == 3
    err = capsys.readouterr().err
    assert json.loads(err)["exit_code"] == 3

    rc_bad_flag = acceptance_main(["--unknown-flag"])
    assert rc_bad_flag == 3


def test_prerequisites_only_never_executes_live_runners():
    called = False

    def _should_not_run(env):
        nonlocal called
        called = True
        return True, "ran"

    report = run_acceptance_harness(
        groups=["redis"],
        env={
            "NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS": "1",
            "NEXUS_REDIS_TEST_URL": "rediss://:pass@127.0.0.1:16379/0",
        },
        prerequisites_only=True,
        executors={"redis": _should_not_run},
    )
    assert called is False
    assert report["exit_code"] == 2
    by_name = {g["group"]: g for g in report["groups"]}
    assert by_name["redis"]["status"] == AcceptanceStatus.NOT_RUN.value


def test_cli_json_output_in_unconfigured_env(capsys, monkeypatch):
    for k in (
        "NEXUS_DB_TEST_URL",
        "NEXUS_DB_RUNTIME_URL",
        "NEXUS_REDIS_URL",
        "NEXUS_KMS_BACKEND",
        "NEXUS_OIDC_ISSUER",
        "LIVEKIT_URL",
        "OPENROUTER_API_KEY",
    ):
        monkeypatch.delenv(k, raising=False)
    rc = acceptance_main(["--group", "postgres", "--json"])
    assert rc == 2
    out = capsys.readouterr().out
    parsed = json.loads(out)
    assert parsed["exit_code"] == 2
    assert parsed["counts"]["BLOCKED"] == 1
    assert parsed["counts"]["NOT_RUN"] == 6


def test_postgres_blocks_runtime_and_maintenance_fallback_without_connecting():
    env = {
        "NEXUS_DB_RUNTIME_URL": "postgresql://nexus_app:RuntimeSecret99@prod-db:5432/nexus_telephony",
        "NEXUS_DB_MAINTENANCE_URL": "postgresql://nexus_maintenance:MaintSecret99@prod-db:5432/nexus_telephony",
    }
    report = run_acceptance_harness(groups=["postgres"], env=env)
    serialized = json.dumps(report)
    assert report["exit_code"] == 2
    assert report["groups"][0]["status"] == AcceptanceStatus.BLOCKED.value
    assert "RuntimeSecret99" not in serialized
    assert "MaintSecret99" not in serialized


def test_postgres_blocks_wrong_dbname_and_host_port_db_collisions():
    # 1. Wrong database name
    env_wrong_db = {
        "NEXUS_DB_TEST_URL": "postgresql://nexus_app:TestSecret1@127.0.0.1:5433/nexus_telephony",
        "NEXUS_DB_TEST_MAINT_URL": "postgresql://nexus_maintenance:TestSecret2@127.0.0.1:5433/nexus_telephony",
    }
    r1 = run_acceptance_harness(groups=["postgres"], env=env_wrong_db)
    s1 = json.dumps(r1)
    assert r1["exit_code"] == 2
    assert r1["groups"][0]["status"] == AcceptanceStatus.BLOCKED.value
    assert "TestSecret1" not in s1 and "TestSecret2" not in s1

    # 2. Same host/port/db via localhost vs 127.0.0.1 on scratch port 5433
    for protected_key in ("NEXUS_DB_RUNTIME_URL", "NEXUS_DB_MAINTENANCE_URL", "NEXUS_DB_MIGRATION_URL"):
        env_collision = {
            "NEXUS_DB_TEST_URL": "postgresql://nexus_app:TestSecret3@localhost:5433/nexus_integration_test",
            "NEXUS_DB_TEST_MAINT_URL": "postgresql://nexus_maintenance:TestSecret4@127.0.0.1:5433/nexus_integration_test",
            protected_key: "postgresql://nexus_admin:ProdSecret5@127.0.0.1:5433/nexus_integration_test",
        }
        r2 = run_acceptance_harness(groups=["postgres"], env=env_collision)
        s2 = json.dumps(r2)
        assert r2["exit_code"] == 2
        assert r2["groups"][0]["status"] == AcceptanceStatus.BLOCKED.value
        assert protected_key in s2
        for sec in ("TestSecret3", "TestSecret4", "ProdSecret5"):
            assert sec not in s2


def test_postgres_acceptance_passes_only_validated_test_urls(monkeypatch):
    captured_env = {}

    def _fake_run_pytest(files, *, cwd, env):
        captured_env.update(env)
        return True, "ok"

    monkeypatch.setattr("src.core.external_acceptance._run_pytest_files", _fake_run_pytest)
    env = {
        "NEXUS_ALLOW_DESTRUCTIVE_TEST_DB": "1",
        "NEXUS_DB_TEST_URL": "postgresql://nexus_app:TestSecret6@127.0.0.1:5433/nexus_integration_test",
        "NEXUS_DB_TEST_MAINT_URL": "postgresql://nexus_maintenance:TestSecret7@127.0.0.1:5433/nexus_integration_test",
        "NEXUS_DB_RUNTIME_URL": "postgresql://nexus_app:ProdSecret8@10.0.0.5:5432/nexus_telephony",
        "NEXUS_DB_MAINTENANCE_URL": "postgresql://nexus_maintenance:ProdSecret9@10.0.0.5:5432/nexus_telephony",
        "NEXUS_DB_MIGRATION_URL": "postgresql://nexus_admin:ProdSecret10@10.0.0.5:5432/nexus_telephony",
    }
    report = run_acceptance_harness(groups=["postgres"], env=env)
    assert report["exit_code"] == 0
    assert "NEXUS_DB_TEST_URL" in captured_env
    assert "NEXUS_DB_TEST_MAINT_URL" in captured_env
    assert "NEXUS_DB_RUNTIME_URL" not in captured_env
    assert "NEXUS_DB_MAINTENANCE_URL" not in captured_env
    assert "NEXUS_DB_MIGRATION_URL" not in captured_env


def test_acceptance_report_includes_metadata_and_redacts_secrets():
    secret_env_val = "SuperSecretEnvValue12345"
    report = run_acceptance_harness(
        groups=["redis"],
        env={
            "NEXUS_ENV": f"staging-{secret_env_val}",
            "NEXUS_REDIS_URL": "rediss://:RedisSecret999@redis.internal:6379/0",
        },
        prerequisites_only=True,
    )
    meta = report["metadata"]
    assert meta["generated_at_utc"].endswith("Z")
    assert meta["python_version"]
    assert "git_commit" in meta
    assert secret_env_val not in meta["environment"]
    serialized = json.dumps(report)
    assert secret_env_val not in serialized
    assert "RedisSecret999" not in serialized


def test_exec_oidc_check_uses_real_builder_and_jwks_health_check(monkeypatch):
    import httpx
    from cryptography.hazmat.primitives.asymmetric import rsa
    from jwt.algorithms import RSAAlgorithm
    from src.core.auth import InMemoryJTIRevocationStore, build_oidc_authenticator_from_env

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk_dict = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk_dict["kid"] = "stage3k-oidc-kid-1"
    jwk_dict["use"] = "sig"
    jwk_dict["alg"] = "RS256"

    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"keys": [jwk_dict]})
    )
    mock_client = httpx.Client(transport=transport, follow_redirects=False)
    mem_store = InMemoryJTIRevocationStore()

    monkeypatch.setattr(
        "src.core.auth.build_oidc_authenticator_from_env",
        lambda revocation_store=None, http_client=None, env=None: build_oidc_authenticator_from_env(
            revocation_store=mem_store,
            http_client=mock_client,
            env=env,
        ),
    )

    env = {
        "NEXUS_OIDC_ISSUER": "https://auth.example.com/realms/nexus",
        "NEXUS_OIDC_JWKS_URL": "https://auth.example.com/realms/nexus/protocol/openid-connect/certs",
        "NEXUS_OIDC_ALLOWED_ALGORITHMS": "RS256",
        "NEXUS_REDIS_URL": "rediss://:pass@redis.internal:6379/0",
    }
    report = run_acceptance_harness(groups=["oidc"], env=env)
    assert report["exit_code"] == 0
    assert report["counts"]["PASS"] == 1
    oidc_group = next(g for g in report["groups"] if g["group"] == "oidc")
    assert "1 signing key(s)" in (oidc_group["output_summary"] or "")
    assert "src.core.auth.build_oidc_authenticator_from_env" in oidc_group["reused_targets"]


def test_livekit_group_reports_split_checks_and_skipped_audible_is_not_run():
    import secrets
    env = {
        "LIVEKIT_URL": "ws://127.0.0.1:7880",
        "LIVEKIT_API_KEY": f"lk_key_{secrets.token_hex(4)}",
        "LIVEKIT_API_SECRET": secrets.token_hex(16),
        "NEXUS_ACCEPTANCE_LIVE_SFU": "1",
    }
    report = run_acceptance_harness(
        groups=["livekit"],
        env=env,
        executors={"livekit": lambda _e: (True, "5 passed, 2 skipped in 5.37s")},
    )
    assert report["exit_code"] == 0
    assert report["counts"]["PASS"] == 1
    lk = next(g for g in report["groups"] if g["group"] == "livekit")
    assert lk["checks"] == {
        "livekit_mock_mode": "PASS",
        "livekit_audible_audio": "NOT_RUN",
    }

    report_real = run_acceptance_harness(
        groups=["livekit"],
        env={**env, "NEXUS_ACCEPTANCE_REAL_AUDIO": "1"},
        executors={"livekit": lambda _e: (True, "7 passed in 6.10s")},
    )
    lk_real = next(g for g in report_real["groups"] if g["group"] == "livekit")
    assert lk_real["checks"] == {
        "livekit_mock_mode": "PASS",
        "livekit_audible_audio": "PASS",
    }

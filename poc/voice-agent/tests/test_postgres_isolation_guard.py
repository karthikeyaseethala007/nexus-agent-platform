"""
Offline Security Tests for PostgreSQL Test Isolation Guard (Stage 3L.2+ Hardening).

Tests bypass vectors with fake URLs and zero database connections:
- Host aliases & IPv6
- DNS names & non-loopback hosts
- URL query parameter overrides
- PG* environment variables
- Multi-host URLs
- Unset production URLs with non-scratch port/host
- Enforcement across all 6 Postgres test files
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.core.db_config import RuntimeDatabaseIdentityError, assert_isolated_test_db_url
from src.core.external_acceptance import AcceptanceStatus, run_acceptance_harness


def test_blocks_dns_names_and_non_loopback_hosts_even_when_prod_unset():
    for url in (
        "postgresql://nexus_app:Secret1@prod-db.internal:5433/nexus_integration_test",
        "postgresql://nexus_app:Secret1@pgbouncer:5433/nexus_integration_test",
        "postgresql://nexus_app:Secret1@0.0.0.0:5433/nexus_integration_test",
        "postgresql://nexus_app:Secret1@localhost.localdomain:5433/nexus_integration_test",
        "postgresql://nexus_app:Secret1@10.20.30.40:5433/nexus_integration_test",
    ):
        with pytest.raises(RuntimeDatabaseIdentityError) as exc_info:
            assert_isolated_test_db_url(url, label="NEXUS_DB_TEST_URL", env={})
        assert "Secret1" not in str(exc_info.value)


def test_blocks_non_scratch_port_when_prod_unset():
    with pytest.raises(RuntimeDatabaseIdentityError):
        assert_isolated_test_db_url(
            "postgresql://nexus_app:Secret2@127.0.0.1:5432/nexus_integration_test",
            label="NEXUS_DB_TEST_URL",
            env={},
        )


def test_normalizes_ipv6_and_loopback_aliases_for_collision_detection():
    for alias in (
        "postgresql://nexus_app:Secret3@[::1]:5433/nexus_integration_test",
        "postgresql://nexus_app:Secret3@[::ffff:127.0.0.1]:5433/nexus_integration_test",
        "postgresql://nexus_app:Secret3@127.0.0.2:5433/nexus_integration_test",
        "postgresql://nexus_app:Secret3@LOCALHOST:5433/nexus_integration_test",
    ):
        with pytest.raises(RuntimeDatabaseIdentityError) as exc_info:
            assert_isolated_test_db_url(
                alias,
                label="NEXUS_DB_TEST_URL",
                env={"NEXUS_DB_RUNTIME_URL": "postgresql://nexus_app:ProdSec@127.0.0.1:5433/nexus_integration_test"},
            )
        assert "Secret3" not in str(exc_info.value)
        assert "ProdSec" not in str(exc_info.value)


def test_blocks_url_query_parameter_overrides():
    for bad_q in (
        "postgresql://nexus_app:Secret4@127.0.0.1:5433/nexus_integration_test?host=prod-db.internal",
        "postgresql://nexus_app:Secret4@127.0.0.1:5433/nexus_integration_test?hostaddr=10.0.0.5",
        "postgresql://nexus_app:Secret4@127.0.0.1:5433/nexus_integration_test?port=5432",
        "postgresql://nexus_app:Secret4@127.0.0.1:5433/nexus_integration_test?dbname=nexus_telephony",
        "postgresql://nexus_app:Secret4@127.0.0.1:5433/nexus_integration_test?service=prod_service",
    ):
        with pytest.raises(RuntimeDatabaseIdentityError) as exc_info:
            assert_isolated_test_db_url(bad_q, label="NEXUS_DB_TEST_URL", env={})
        assert "Secret4" not in str(exc_info.value)


def test_blocks_pg_env_vars_in_harness_and_guard():
    for pg_var, pg_val in (
        ("PGHOST", "prod-db.internal"),
        ("PGHOSTADDR", "10.0.0.5"),
        ("PGPORT", "5432"),
        ("PGDATABASE", "nexus_telephony"),
        ("PGSERVICE", "prod"),
    ):
        env = {
            "NEXUS_DB_TEST_URL": "postgresql://nexus_app:Secret5@127.0.0.1:5433/nexus_integration_test",
            "NEXUS_DB_TEST_MAINT_URL": "postgresql://nexus_maintenance:Secret6@127.0.0.1:5433/nexus_integration_test",
            pg_var: pg_val,
        }
        with pytest.raises(RuntimeDatabaseIdentityError):
            assert_isolated_test_db_url(env["NEXUS_DB_TEST_URL"], label="NEXUS_DB_TEST_URL", env=env)

        report = run_acceptance_harness(groups=["postgres"], env=env)
        serialized = json.dumps(report)
        assert report["exit_code"] == 2
        assert report["groups"][0]["status"] == AcceptanceStatus.BLOCKED.value
        assert "Secret5" not in serialized and "Secret6" not in serialized


def test_blocks_multi_host_urls():
    for multi in (
        "postgresql://nexus_app:Secret7@127.0.0.1:5433,prod-db.internal:5432/nexus_integration_test",
        "host=127.0.0.1,prod-db.internal port=5433 dbname=nexus_integration_test",
    ):
        with pytest.raises(RuntimeDatabaseIdentityError) as exc_info:
            assert_isolated_test_db_url(multi, label="NEXUS_DB_TEST_URL", env={})
        assert "Secret7" not in str(exc_info.value)


def test_all_six_postgres_test_files_enforce_isolated_guard():
    tests_dir = Path(__file__).resolve().parent
    pg_files = (
        "test_stage3h5_postgres.py",
        "test_stage3h4_postgres.py",
        "test_stage3h3_postgres.py",
        "test_stage3f3_postgres.py",
        "test_phase2c_postgres.py",
        "test_phase2d_persistence_stress.py",
    )
    for fname in pg_files:
        text = (tests_dir / fname).read_text(encoding="utf-8")
        assert "assert_isolated_test_db_url" in text, f"{fname} does not enforce assert_isolated_test_db_url"

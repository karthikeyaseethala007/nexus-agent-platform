"""Phase 3B.2 P0.5 static deployment configuration and security tests."""

from __future__ import annotations

import configparser
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCKER_DIR = REPO_ROOT / "poc" / "voice-agent" / "docker"
INFRA_DIR = REPO_ROOT / "infra" / "terraform"


def test_dockerfile_python312_non_root_and_pinned_deps():
    df = (DOCKER_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.12-slim-bookworm" in df
    assert "USER nexus" in df
    assert "NEXUS_BIND_HOST=0.0.0.0" in df
    assert "EXPOSE 8080 9090" in df
    assert "/api/readiness" in df
    # Ensure no floating '>=' package ranges or hash-bypass fallbacks in Dockerfile
    assert "--require-hashes" in df
    assert "||" not in df
    for line in df.splitlines():
        if line.strip().startswith("RUN pip") or "pip install" in line:
            assert ">=" not in line, f"Unpinned '>=' dependency range found in Dockerfile: {line}"
            assert "||" not in line, f"Hash-verification fallback prohibited: {line}"

    req = (REPO_ROOT / "poc" / "voice-agent" / "requirements.lock").read_text(encoding="utf-8")
    assert "Python 3.12 Linux" in req
    assert "macOS" not in req and "Python 3.14" not in req
    assert req.count("--hash=sha256:") >= 1000
    for expected_pkg in ("fastapi==", "uvicorn==", "redis==", "oci==", "httpx==", "psycopg=="):
        assert expected_pkg in req


def test_compose_security_profiles_no_dev_flags_and_network_isolation():
    raw = (DOCKER_DIR / "docker-compose.yml").read_text(encoding="utf-8")
    compose = yaml.safe_load(raw)
    assert "--dev" not in compose["services"]["livekit-server"].get("command", [])

    assert compose["networks"]["nexus_internal"]["internal"] is True
    services = compose["services"]
    for name in ("caddy", "postgres", "pgbouncer", "redis", "livekit-server", "nexus-control-plane", "nexus-voice-worker"):
        assert name in services

    # Profiles (DEC-005)
    assert set(services["postgres"]["profiles"]) == {"local", "test", "integration"}
    assert set(services["nexus-control-plane"]["profiles"]) == {"local", "test", "integration"}
    assert set(services["caddy"]["profiles"]) == {"local", "integration"}

    # Hardening on app & worker containers
    for svc_name in ("nexus-control-plane", "nexus-voice-worker", "pgbouncer", "redis", "livekit-server"):
        svc = services[svc_name]
        assert "ALL" in svc["cap_drop"]
        assert "no-new-privileges:true" in svc["security_opt"]
        assert svc["read_only"] is True
        # Metrics port 9090 must never be published on host ports
        for port_mapping in svc.get("ports", []):
            assert "9090" not in str(port_mapping)

    # Redis auth enabled
    redis_cmd = " ".join(services["redis"]["command"])
    assert "--requirepass" in redis_cmd

    # Control plane & worker strictly separate services resolving to real modules
    worker_cmd = " ".join(services["nexus-voice-worker"]["command"])
    assert "src.core.livekit_worker" in worker_cmd
    assert "src.core.agent" not in worker_cmd
    assert (REPO_ROOT / "poc" / "voice-agent" / "src" / "core" / "livekit_worker.py").is_file()


def test_caddy_livekit_pgbouncer_and_pghba_hardening():
    caddy = (DOCKER_DIR / "Caddyfile").read_text(encoding="utf-8")
    assert "tls1.3" in caddy
    assert "Strict-Transport-Security" in caddy
    assert "respond @blocked_metrics 403" in caddy
    assert "replace token REDACTED" in caddy

    lk_raw = (DOCKER_DIR / "livekit.yaml").read_text(encoding="utf-8")
    lk = yaml.safe_load(lk_raw)
    assert all("devkey" not in str(k).lower() for k in lk.get("keys", {}).keys())
    assert lk["port"] == 7880
    assert lk["rtc"]["port_range_start"] == 50000
    assert lk["rtc"]["port_range_end"] == 50100

    cfg = configparser.ConfigParser()
    cfg.read(DOCKER_DIR / "pgbouncer" / "pgbouncer.ini")
    assert cfg["pgbouncer"]["pool_mode"] == "transaction"
    assert cfg["pgbouncer"]["auth_type"] == "scram-sha-256"
    assert cfg["pgbouncer"]["server_reset_query"] == "DISCARD ALL"
    assert int(cfg["pgbouncer"]["default_pool_size"]) == 25
    assert int(cfg["pgbouncer"]["max_client_conn"]) == 250

    hba = "\n".join(
        line for line in (DOCKER_DIR / "postgres" / "pg_hba.conf").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )
    assert "scram-sha-256" in hba
    assert " trust" not in hba.lower()
    assert " md5" not in hba.lower()
    assert "host    all             all             0.0.0.0/0               reject" in hba


def test_env_template_has_no_static_secrets_and_iac_exists():
    env_txt = (DOCKER_DIR / ".env.production.example").read_text(encoding="utf-8")
    assert "NEXUS_MODEL_EXECUTION_MODE=LIVE_ONLY" in env_txt
    assert "NEXUS_OIDC_AUDIENCE=nexus-api" in env_txt
    assert "NEXUS_OIDC_TENANT_CLAIM=tenant_id" in env_txt
    assert "NEXUS_ENABLE_DEV_SIMULATION=false" in env_txt
    assert "NEXUS_METRICS_PORT=9090" in env_txt
    assert "NEXUS_KMS_BACKEND=oci_vault" in env_txt
    assert "NEXUS_OCI_KMS_KEY_ID=" in env_txt
    assert "NEXUS_OCI_KMS_CRYPTO_ENDPOINT=" in env_txt
    assert "NEXUS_OCI_KMS_MGMT_ENDPOINT=" in env_txt
    assert "NEXUS_OCI_KMS_AUTH_MODE=" in env_txt
    assert "NEXUS_STREAM_TOKEN_SECRET=" in env_txt
    assert "OCI_VAULT_" not in env_txt
    assert "sk-or-v1-" not in env_txt

    for tf_name in (
        "oci_control_plane.tf",
        "hetzner_media_plane.tf",
        "network_firewalls.tf",
        "wireguard_mesh.conf.tpl",
        "backups_and_secrets.tf",
    ):
        assert (INFRA_DIR / tf_name).is_file(), f"Missing IaC template: {tf_name}"

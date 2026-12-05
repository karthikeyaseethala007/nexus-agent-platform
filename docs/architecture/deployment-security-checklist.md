# Nexus Agent Platform — Deployment Security Checklist (Phase 3B.2 P0.5)

| Control | Implementation Artifact | Verification Status |
|---|---|---|
| Non-root container user (`nexus`, UID 10001) | [Dockerfile](../../poc/voice-agent/docker/Dockerfile) | Verified statically |
| Pinned `requirements.lock` (no `>=` floats) | [Dockerfile](../../poc/voice-agent/docker/Dockerfile), [requirements.lock](../../poc/voice-agent/requirements.lock) | Verified statically |
| Python 3.12 container target (`DEC-007`) | [Dockerfile](../../poc/voice-agent/docker/Dockerfile) | Container build/runtime **BLOCKED** locally (no Docker daemon; host venv is Python 3.14.6) |
| LiveKit `--dev` flag removed (`livekit.yaml`) | [docker-compose.yml](../../poc/voice-agent/docker/docker-compose.yml), [livekit.yaml](../../poc/voice-agent/docker/livekit.yaml) | Verified statically |
| PgBouncer `pool_mode=transaction` + `DISCARD ALL` | [pgbouncer.ini](../../poc/voice-agent/docker/pgbouncer/pgbouncer.ini) | Runtime pooling **BLOCKED** locally; config verified statically |
| PostgreSQL `scram-sha-256` HBA + no trust/md5 | [pg_hba.conf](../../poc/voice-agent/docker/postgres/pg_hba.conf) | Verified statically |
| Redis authentication (`--requirepass`) & internal net | [docker-compose.yml](../../poc/voice-agent/docker/docker-compose.yml) | Runtime Redis **BLOCKED** locally (no `redis-server`); config verified statically |
| Caddy TLS 1.3 edge + public `/metrics` denial | [Caddyfile](../../poc/voice-agent/docker/Caddyfile) | Verified statically |
| Internal metrics port `:9090` never published | [docker-compose.yml](../../poc/voice-agent/docker/docker-compose.yml), [network_firewalls.tf](../../infra/terraform/network_firewalls.tf) | Verified statically & via ASGI test |
| Container `cap_drop: [ALL]`, `read_only: true`, `no-new-privileges` | [docker-compose.yml](../../poc/voice-agent/docker/docker-compose.yml) | Verified statically |
| Zero hardcoded credentials in `.env.production.example` & Compose | [.env.production.example](../../poc/voice-agent/docker/.env.production.example) | Verified statically |
| OCI control plane & Hetzner media plane IaC templates (`DEC-005`) | [infra/terraform/](../../infra/terraform/) | Declarative templates written; cloud apply out of scope |

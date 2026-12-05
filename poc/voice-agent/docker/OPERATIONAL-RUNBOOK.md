# Nexus Agent Platform: Hardened Operational Runbook (Phase 3B.2 Baseline)

This operational runbook documents startup, database migration, KEK rotation, secret management, failure recovery, and security verification for the Phase 3B.2 hardened deployment.

---

## 1. Separated Architecture Topology

```
                        +-------------------------------------+
                        |          Public Internet            |
                        +-------------------------------------+
                                | HTTPS / WSS       | WebRTC / SIP-TLS
                                v                   v
                    +--------------------+   +--------------------+
                    |  Caddy TLS 1.3     |   | LiveKit SFU + TURN |
                    |  (Edge Reverse     |   | (Hetzner Media     |
                    |   Proxy, no /metrics)  |  Plane, no --dev)  |
                    +--------------------+   +--------------------+
                                | HTTP (private net)    ^
                                v                       | WireGuard
                    +--------------------+              |
                    | nexus-control-plane| <------------+
                    | FastAPI ASGI :8080 |
                    | Internal Metrics   | <--- Prometheus via 10.200.0.0/24 ONLY (:9090)
                    +--------------------+
                                |
           +--------------------+--------------------+
           v                                         v
+--------------------+                    +--------------------+
| PgBouncer (:6432)  |                    | Redis (:6379)      |
| DISCARD ALL +      |                    | JTI Revocation +   |
| scram-sha-256      |                    | requirepass Auth   |
+--------------------+                    +--------------------+
           |
           v
+--------------------+
| PostgreSQL 16      |
| FORCE RLS + SCRAM  |
+--------------------+
```

---

## 2. Pre-Flight Requirements

1. Ensure target runtime image uses **Python 3.12 (`python:3.12-slim-bookworm`)** with exact pinned versions from `poc/voice-agent/requirements.lock`.
2. Verify all secrets in `.env.production` come from OCI Vault / Secret Manager:
   - `NEXUS_OIDC_ISSUER`, `NEXUS_OIDC_JWKS_URL`, `NEXUS_OIDC_AUDIENCE=nexus-api`, `NEXUS_OIDC_TENANT_CLAIM=tenant_id`
   - `NEXUS_KMS_PROVIDER=oci_vault`, `OCI_VAULT_CRYPTO_ENDPOINT`, `OCI_VAULT_KEY_ID`
   - `OPENROUTER_API_KEY`, `NEXUS_MODEL_EXECUTION_MODE=LIVE_ONLY`
   - `NEXUS_REDIS_PASSWORD`, `NEXUS_METRICS_AUTH_TOKEN`
   - `NEXUS_DB_RUNTIME_URL` pointing to `nexus_app` via `pgbouncer:6432`
3. Verify out-of-band `pgbouncer/userlist.txt` exists with `SCRAM-SHA-256` verifiers (never commit `userlist.txt`).
4. Verify `NEXUS_ENABLE_DEV_SIMULATION=false` and `livekit-server` uses `--config /etc/livekit.yaml` (NEVER `--dev`).

---

## 3. Schema Migration & Startup Procedure (Separated Admin vs Runtime Identity)

Runtime API and voice worker containers **MUST NEVER** receive superuser (`nexus_admin`) credentials.

```bash
# 1. Bring up PostgreSQL and Redis on nexus_internal
docker compose --profile local up -d postgres redis

# 2. Execute declarative migrations out-of-band using nexus_admin ONLY
NEXUS_DB_MIGRATION_URL="postgresql://nexus_admin:<ADMIN_PW>@127.0.0.1:5432/nexus_telephony" \
  python -c "import os; from src.core.schema_migrations import apply_schema_migrations; apply_schema_migrations(os.environ['NEXUS_DB_MIGRATION_URL'])"

# 3. Start PgBouncer, Control Plane ASGI, LiveKit SFU, Voice Worker, and Caddy
docker compose --profile local up -d pgbouncer livekit-server nexus-control-plane nexus-voice-worker caddy
```

---

## 4. Health, Readiness, & Internal Metrics Verification

```bash
# Public ingress health/readiness (via Caddy HTTPS):
curl -fsS https://localhost:8443/api/readiness

# Confirm /metrics is blocked (HTTP 403) on public ingress:
curl -s -o /dev/null -w "%{http_code}\n" https://localhost:8443/metrics  # Expect 403

# Internal Prometheus scrape (private container / WireGuard network ONLY):
docker compose --profile local exec nexus-control-plane \
  curl -fsS -H "Authorization: Bearer ${NEXUS_METRICS_AUTH_TOKEN}" http://127.0.0.1:9090/metrics | head
```

---

## 5. Resumable Master KEK Rotation & Legacy `v1` Audit (DEC-002 / DEC-004)

1. Provision new root KEK / version in OCI Vault (`nexus_root_kek`).
2. Run controlled transactional batch rotation via dedicated maintenance identity (`nexus_maintenance`) in chunks of 500–1000 rows (`model_tenant_keys` and `telephony_tenant_credentials` DEK re-wrapping; existing `v1` records remain readable until re-encrypted).
3. Monitor `nexus_legacy_v1_credential_reads_total` and `nexus_kek_rotation_jobs`; once legacy `v1` read count reaches zero over a full billing cycle, disable `NEXUS_ALLOW_LEGACY_V1_READ=false`.

---

## 6. Ambiguous Carrier Timeout & Worker Drain

- On HTTP 504 or read timeout from Twilio/Exotel, recipient locks remain in `AMBIGUOUS_TIMEOUT` (`telephony_recipient_locks`) until reconciled via carrier Call Details REST lookup.
- Before scaling down workers, send `SIGTERM` so active WebSocket bridges complete teardown and flush buffers (`bridge.close()`).

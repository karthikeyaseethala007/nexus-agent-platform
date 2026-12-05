# Nexus Agent Platform: Reliability, Failover & Disaster Recovery Design
## Health Probes, Graceful Draining, Idempotency Quarantine & Recovery Runbooks

- **Document ID:** `NEXUS-OPS-001`
- **Phase:** 3A.2 (Architecture Corrections and Infrastructure Design Validation)
- **Status:** APPROVED TARGET DESIGN
- **Last Updated:** 2026-11-22
- **Related Documents:** `consolidated-target-architecture.md`, `infrastructure-topology.md`, `database-connection-budget.md`

---

## 1. Executive Summary & Recovery Ground Rules

This document specifies the operational reliability, failover mechanics, and disaster recovery procedures for the **Nexus Agent Platform**.

### Mandatory Design Discipline:
> [!IMPORTANT]
> **Tested vs. Proposed Behavior Distinction:**
> - **Empirically Verified in Phase 2D:** Multi-worker PostgreSQL connection recovery, recipient row-level lock serialization, stale lock auto-expiration (after 30s), and database reconnection backoff under stress were empirically verified across 2,760 test sessions.
> - **Proposed Targets Requiring Phase 3B Validation:** The stated **Recovery Point Objective (RPO $\le 1\text{ hour}$)** and **Recovery Time Objective (RTO $\le 15\text{ minutes}$)** are **proposed architectural design targets**. They are **NOT** claimed as achieved until formal, timed restoration drills are executed on staging hardware in Phase 3B.

---

## 2. Health, Liveness & Readiness Architecture

To prevent deadlocks and false-positive container restarts, probes are strictly decoupled:

```mermaid
flowchart TD
    subgraph ProbeTypes ["Decoupled Probe Strategy"]
        Liveness["Liveness Probe (/api/health)\n- Shallow HTTP 200 check\n- Returns within < 5 ms\n- Triggers container restart on failure"]
        Readiness["Readiness Probe (/api/readiness)\n- Deep dependency validation\n- Checks PostgreSQL pool connectivity\n- Checks Redis ping & LiveKit registration\n- Drops container from proxy routing if failing"]
        Metrics["Telemetry Probe (/metrics)\n- Prometheus 0.0.4 text scrape\n- Exposes active conns, pool timeouts, latencies"]
    end
```

### Probe Configuration Table:
| Service Container | Probe Type | Target Endpoint / Command | Interval | Timeout | Unhealthy Threshold | Action on Failure |
| :--- | :--- | :--- | :---: | :---: | :---: | :--- |
| **Nexus Control API** | Liveness | `GET http://127.0.0.1:8000/api/health` | 10s | 2s | 3 consecutive | Docker restarts container |
| **Nexus Control API** | Readiness | `GET http://127.0.0.1:8000/api/readiness`| 15s | 5s | 2 consecutive | Caddy drops container from upstream |
| **LiveKit SFU** | Liveness | `GET http://127.0.0.1:7880/` | 10s | 2s | 3 consecutive | Systemd / Docker restarts SFU |
| **Voice Agent Worker** | Liveness | Python worker heartbeat thread | 5s | 2s | 2 consecutive | Worker process self-terminates |
| **PostgreSQL 16** | Readiness | `pg_isready -h 127.0.0.1 -p 5432` | 10s | 3s | 2 consecutive | Blocks dependent container boot |
| **Redis 7** | Readiness | `redis-cli ping` (expect `PONG`) | 10s | 2s | 2 consecutive | Degrades to in-memory mode |

---

## 3. Graceful Worker Shutdown & Connection Draining

Terminating a voice agent worker while callers are actively speaking causes jarring call disconnects and customer dissatisfaction. Nexus enforces a **30-Second Graceful Connection Drain**:

```mermaid
sequenceDiagram
    autonumber
    actor Admin as Platform Orchestrator / Host
    participant Worker as Voice Agent Worker
    participant SFU as LiveKit SFU Core
    participant Room as Active Call Room

    Admin->>Worker: Send SIGTERM (docker compose stop)
    Worker->>Worker: Set status = DRAINING
    Worker->>SFU: Deregister from Task Queue (Reject new room dispatches)
    Note over Worker,Room: Active call continues uninterrupted
    Worker->>Worker: Wait for active call to conclude (up to 30 seconds)
    alt Call Concludes Within 30s
        Room->>Worker: Participant Disconnected (Call Completed)
        Worker->>Worker: Flush transcripts, close DB pool, emit exit 0
    else Timeout Exceeded (30s)
        Worker->>Room: Synthesize graceful handoff ("Call disconnected, please call back")
        Worker->>Worker: Force close media tracks, close DB pool, exit 0
    end
```

---

## 4. Failure Scenarios & Self-Healing Mechanics

### 4.1 Database Disconnect & Pool Recovery
- **Empirical Behavior (Phase 2D):** If PostgreSQL temporarily drops or experiences a connection spike, `psycopg_pool` enters an automatic reconnection backoff loop (intervals: 250ms, 500ms, 1,000ms, up to 10s).
- Active workers hold in-memory audio buffers for up to 5 seconds. Once the database reconnects, the connection pool seamlessly re-establishes connections without crashing the worker process.

### 4.2 Redis Cache Failure (Non-Authoritative Invariant)
- **Architectural Fallback:** Because Redis stores only transient data, a total Redis failure does **NOT** compromise durable platform state.
- **Degraded Operations:**
  * Rate limiting falls back to local in-process token buckets.
  * Worker presence heartbeats fall back to direct LiveKit SFU room assignments.
  * Distributed locks fall back to PostgreSQL row-level locks (`SELECT ... FOR UPDATE` on `telephony_recipient_locks`).

### 4.3 Ambiguous Carrier Timeout Reconciliation (HTTP 504 / Network Split)
- When initiating an outbound call, if the carrier gateway (Twilio or Exotel) encounters an HTTP 504 Gateway Timeout or network drop, the state of the call is ambiguous (the recipient's phone may be ringing even though our server received an error).
- **Quarantine Procedure:**
  1. The idempotency record is immediately committed to PostgreSQL in `AMBIGUOUS_TIMEOUT` status.
  2. The recipient lock is retained to prevent the system from double-dialing the customer.
  3. A background reconciliation task polls the carrier REST API after 30 seconds (`GET /Calls/{CallSid}`).
  4. If the call was actually created by the carrier, the record is updated to `IN_PROGRESS`; if not found, the lock is released and the status transitions to `FAILED`.

---

## 5. Backup & Disaster Recovery Procedures

### 5.1 Proposed Target Recovery Metrics (Subject to Phase 3B Validation)
- **Target RPO (Recovery Point Objective):** $\mathbf{\le 1\text{ hour}}$ (Maximum data loss window in the event of total datacenter destruction).
- **Target RTO (Recovery Time Objective):** $\mathbf{\le 15\text{ minutes}}$ (Maximum downtime duration required to spin up cold infrastructure and restore databases).

### 5.2 Automated Backup Schedule:
1. **Daily Encrypted Database Snapshots:** Nightly cron at 02:00 UTC executes `pg_dump -Fc` with AES-256 encryption, streaming directly to off-site object storage (Cloudflare R2 or OCI Object Storage).
2. **Continuous WAL Archiving:** PostgreSQL Write-Ahead Logs (WAL) are shipped to object storage every 15 minutes, enabling Point-in-Time Recovery (PITR).
3. **Weekly Restoration Verification:** An automated script pulls the latest backup into a temporary sandbox container, runs `pg_restore`, and executes integrity smoke tests to prove the archive is non-corrupt.

### 5.3 Disaster Recovery Runbook: Cold Restore from Object Storage
```bash
#!/usr/bin/env bash
# runbooks/restore_database.sh
set -euo pipefail

BACKUP_FILE="${1:-latest}"
RESTORE_DIR="/tmp/nexus_restore"
mkdir -p "${RESTORE_DIR}"

echo "==> Step 1: Downloading encrypted backup from object storage..."
rclone copy "r2:nexus-backups/daily/${BACKUP_FILE}.dump.gpg" "${RESTORE_DIR}/"

echo "==> Step 2: Decrypting archive..."
gpg --decrypt --batch --passphrase-file /etc/nexus/backup_key.txt \
    "${RESTORE_DIR}/${BACKUP_FILE}.dump.gpg" > "${RESTORE_DIR}/restore.dump"

echo "==> Step 3: Terminating active database connections..."
docker exec -i nexus_postgres psql -U nexus_admin -d postgres -c \
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = 'nexus_staging';"

echo "==> Step 4: Recreating database and restoring schema..."
docker exec -i nexus_postgres dropdb -U nexus_admin --if-exists nexus_staging
docker exec -i nexus_postgres createdb -U nexus_admin nexus_staging
docker exec -i nexus_postgres pg_restore -U nexus_admin -d nexus_staging \
    --clean --if-exists "${RESTORE_DIR}/restore.dump"

echo "==> Step 5: Executing database sanity checks..."
docker exec -i nexus_postgres psql -U nexus_admin -d nexus_staging -c \
    "SELECT count(*) FROM tenants; SELECT count(*) FROM agents;"

rm -rf "${RESTORE_DIR}"
echo "==> Restoration completed successfully."
```

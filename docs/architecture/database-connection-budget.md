# Nexus Agent Platform: PostgreSQL Connection Budget & Pool Architecture
## Multi-Replica Connection Math, Memory Footprints & Transaction-Scoped Pool Invariants

- **Document ID:** `NEXUS-DB-001`
- **Phase:** 3A.2.1 (Validation Findings Remediation)
- **Status:** APPROVED TARGET DESIGN
- **Last Updated:** 2026-11-22
- **Related Documents:** `resource-capacity-model.md`, `multi-tenant-data-model.md`, `tenant-isolation-rbac.md`

---

## 1. The Core Sizing Formula & Mathematical Proof

In PostgreSQL, each client connection spawns an independent backend process with its own private memory footprint (`work_mem`, stack, buffer descriptors). Blindly multiplying connection pools across container replicas inevitably exhausts database connection limits or triggers kernel Out-of-Memory (OOM) killer events.

The platform enforces this immutable mathematical budget invariant across all deployment scenarios:

$$\sum_{i=1}^{K} \left( \text{Replicas}_i \times \text{MaxPool}_i \right) + \text{Reserved}_{\text{Admin}} + \text{Reserved}_{\text{Superuser}} \le \text{max\_connections}$$

---

## 2. Memory Footprint Calculation per PostgreSQL Connection

$$\text{RAM}_{\text{total}} = \text{shared\_buffers} + \left( \text{max\_connections} \times \left( \text{RSS}_{\text{base}} + \text{work\_mem} \times \text{ops} \right) \right)$$

- **`shared_buffers`:** Configured at $2,048\text{ MB}$ (25% of the Control Node's 12 GB RAM allotment).
- **`RSS_base` (Process Base RSS):** $\approx 8.5\text{ MB}$ per backend process.
- **`work_mem`:** Set to $16\text{ MB}$ for hash joins, index sorts, and pgvector cosine distance computations.
- **RAM per Connection (Peak Analytic Query):** $8.5\text{ MB} + 16\text{ MB} = \mathbf{24.5\text{ MB}}$.
- **RAM per Connection (Standard Primary Key Query):** $\mathbf{\approx 10.5\text{ MB}}$.

### Memory Footprint by `max_connections` Setting:
| `max_connections` | Baseline Process RAM | Peak Query RAM Overhead | Total Dedicated Engine RAM | Feasibility on 12 GB Node |
| :---: | :---: | :---: | :---: | :---: |
| **50** | 525 MB | 1,225 MB | ~3.3 GB | **EXCELLENT** (Scenario 1) |
| **100** | 1,050 MB | 2,450 MB | ~4.5 GB | **OPTIMAL** (Scenario 2 - Recommended) |
| **200** | 2,100 MB | 4,900 MB | ~6.9 GB | ⚠️ Requires dedicated host or PgBouncer |

---

## 3. Scenario-by-Scenario Connection Budgets

### 3.1 Scenario 1: Small Personal Deployment (All-in-One Node)
- **Target `max_connections`:** **50**

| Subsystem / Service | Container Replicas | Min Pool per Container | Max Pool per Container | Total Client Conns | Pool Timeout | Connection Max Age |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Nexus API (`server.py`)** | 1 | 2 | 5 | 5 | 5.0s | 1,800s (30m) |
| **Nexus Voice Worker** | 1 | 2 | 10 | 10 | 10.0s | 1,800s (30m) |
| **Background Worker** | 1 | 1 | 3 | 3 | 10.0s | 1,800s (30m) |
| **n8n Workflow Spine** | 1 | 2 | 5 | 5 | 10.0s | 3,600s (1h) |
| **Prometheus Exporter** | 1 | 1 | 2 | 2 | 2.0s | 300s (5m) |
| **Administrative CLI / Migrations**| CLI | — | — | 2 | Interactive | Deployment only |
| **Superuser Emergency Reserve**| Engine | — | — | 3 | — | `superuser_reserved_connections` |
| **TOTAL ACTIVE CLIENT CONNS** | — | — | — | **30** | — | — |
| **SAFETY BUFFER HEADROOM** | — | — | — | **20 (40% cushion)**| — | Available for query bursts |

---

### 3.2 Scenario 2: Small Business Deployment (Recommended Staging Target)
- **Target `max_connections`:** **100**

| Subsystem / Service | Container Replicas | Min Pool per Container | Max Pool per Container | Total Client Conns | Pool Timeout | Connection Max Age |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Nexus API Replicas** | 2 | 2 | 5 | 10 | 5.0s | 1,800s (30m) |
| **Voice Worker Replicas** | 2 | 3 | 15 | 30 | 10.0s | 1,800s (30m) |
| **Background Worker Replicas**| 2 | 1 | 4 | 8 | 10.0s | 1,800s (30m) |
| **n8n Workflow Engine** | 1 | 3 | 10 | 10 | 10.0s | 3,600s (1h) |
| **Prometheus Telemetry Scraper**| 1 | 1 | 2 | 2 | 2.0s | 300s (5m) |
| **Automated Migrations (Alembic)**| Host | — | — | 2 | 30.0s | Deployment only |
| **Stale Lock Recovery Daemon** | 1 | 1 | 2 | 2 | 5.0s | 600s |
| **Superuser Emergency Reserve**| Engine | — | — | 3 | — | `superuser_reserved_connections` |
| **Burst Headroom Reserve** | — | — | — | 3 | — | Transient spike absorption |
| **TOTAL POTENTIAL CONNS** | — | — | — | **70** | — | — |
| **SAFETY BUFFER HEADROOM** | — | — | — | **30 (30% cushion)**| — | Within default max_connections=100 |

---

### 3.3 Scenario 3: Larger Multi-Tenant Pilot (PgBouncer Multiplexed)
- In Scenario 3, scaling to 3 API replicas, 4 Voice Workers, 4 Background Workers, and browser workers yields:
  $$\text{Unmanaged Client Conns} = (3 \times 10) + (4 \times 25) + (4 \times 10) + 15 + 10 = \mathbf{195\text{ client connections}}$$
- Rather than bloating PostgreSQL `max_connections` to 250 (which would consume > 5 GB RAM on connection overhead), we deploy **PgBouncer** in **Transaction Pooling Mode**:

```mermaid
flowchart LR
    subgraph Clients ["Client Applications (195 Client Connections)"]
        API["3x Nexus API Replicas (30 conns)"]
        VW["4x Voice Workers (100 conns)"]
        BG["4x Background Workers (40 conns)"]
        N8N["n8n Workflow Spine (15 conns)"]
        Other["Admin / Prometheus (10 conns)"]
    end

    subgraph Pooler ["PgBouncer (Transaction Pooling)"]
        PGB["PgBouncer Daemon (Port 6432)\n- default_pool_size = 25\n- max_client_conn = 250\n- pool_mode = transaction"]
    end

    subgraph DB ["PostgreSQL 16 Engine"]
        PG_CORE["PostgreSQL (max_connections = 50)\n- Active Backend Processes: ~25-30\n- Total RAM on conns: < 750 MB"]
    end

    Clients -->|Direct Connections| PGB
    PGB -->|Multiplexed Connection Pool| PG_CORE
```

---

## 4. Connection Pool Checkout, Return & Rollback Behavior

To prevent multi-tenant context leakage across pooled database connections, all application connection pools (`psycopg_pool`) adhere to strict transaction and reset protocols:

### 4.1 Safe Transaction Wrapper Protocol:
1. Every database operation executes inside an explicit transaction block:
   ```sql
   BEGIN;
   SET LOCAL app.current_tenant_id = '<validated_uuid>';
   -- Parameterized application queries execute here with RLS enforcement
   COMMIT;
   ```
2. **Transaction Rollback:** If an unhandled exception or database error aborts the query, the database engine executes `ROLLBACK`. The `SET LOCAL` parameter is tied strictly to the transaction lifecycle; on rollback, it is erased immediately by the PostgreSQL kernel.

### 4.2 Pool Return Sanitization:
Upon returning a physical connection to the pool, the pool executes a reset callback:
```sql
RESET ALL;
SET SESSION AUTHORIZATION DEFAULT;
```
This guarantees that no persistent session variables, prepared statements, or temporary tables can ever bleed across connection checkouts between different tenants.

---

## 5. Redis Non-Authoritative Invariant

> [!CRITICAL] Mandatory Architectural Rule
> **Redis 7 MUST NEVER become the authoritative store for durable session, message, memory, or audit data.**

### Authorized Uses of Redis:
1. **Distributed Locks:** Short-lived atomic mutual exclusion (`SET lock:<resource> <worker_id> NX EX 10`) for multi-worker race prevention.
2. **Rate Limiting:** Token bucket sliding window counters for ingress API throttling.
3. **LiveKit Worker Heartbeats:** Ephemeral worker registration keys with 10-second TTLs.
4. **Transient Caching:** Model alias mapping cache with 60-second TTL.

### Prohibited Uses of Redis:
- ❌ **Call Transcripts & Chat Messages:** Must be written directly to PostgreSQL `messages`.
- ❌ **Call Session States:** Primary status transitions (`initiated`, `in_progress`, `completed`) must be committed to PostgreSQL `telephony_call_sessions`.
- ❌ **Recipient Locks & Idempotency:** Must reside in PostgreSQL (`telephony_recipient_locks`, `telephony_idempotency_records`) using row-level locking (`SELECT ... FOR UPDATE`) to guarantee ACID durability across server restarts.
- ❌ **Semantic Memory:** Vectors and text chunks must be stored in PostgreSQL with `pgvector`.

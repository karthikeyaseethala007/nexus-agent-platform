# Nexus Agent Platform: Tenant Isolation & RBAC Specification
## Multi-Tenant Security Boundaries, Safe Transaction Scoping, Envelope Encryption & Isolation Test Plan

- **Document ID:** `NEXUS-SEC-002`
- **Phase:** 3A.2.1 (Validation Findings Remediation)
- **Status:** APPROVED TARGET DESIGN
- **Last Updated:** 2026-11-22
- **Related Documents:** `consolidated-target-architecture.md`, `multi-tenant-data-model.md`, `threat-model.md`

---

## 1. Architectural Tenant Isolation Strategy

Nexus enforces a **Dual-Layer Defense-in-Depth Isolation Model**. Tenant security does not rely solely on developers appending `WHERE tenant_id = ...` to queries, nor does it rely on naive database session variables. Both layers operate in tandem:

```
[Inbound Request / Webhook] 
       │
       ▼
┌─────────────────────────────────────────────────────────────┐
│ LAYER 1: API Gateway & Application Middleware               │
│ - Validates cryptographic JWT claims (iss, aud, exp, tid)   │
│ - Rejects client-supplied tenant_id overrides (HTTP 403)    │
│ - Enforces Role-Based Access Control (RBAC) permissions     │
│ - Attaches validated tenant context to request.state.tenant │
└─────────────────────────────────────────────────────────────┘
       │
       ▼
┌─────────────────────────────────────────────────────────────┐
│ LAYER 2: Transaction-Scoped PostgreSQL RLS Engine           │
│ - Pool checkout executes inside explicit transaction block: │
│   BEGIN;                                                    │
│   SET LOCAL app.current_tenant_id = '<validated_tid>';      │
│ - PostgreSQL kernel blocks rows where tenant_id != setting  │
│ - COMMIT / ROLLBACK automatically resets tenant context     │
│ - Pool return executes DISCARD ALL to prevent session bleed │
└─────────────────────────────────────────────────────────────┘
```

---

## 2. Authentication, Authorization & Session Lifecycle

### 2.1 JWT Verification Standards
Every API request must present a signed JSON Web Token (Ed25519 or HS256) evaluated against strict cryptographic and claim criteria:
1. **Signature Verification:** Verified using the platform public key or master secret.
2. **Issuer (`iss`):** Must match `https://auth.nexusagent.io`.
3. **Audience (`aud`):** Must match `nexus-api-runtime`.
4. **Expiration (`exp`):** Hard maximum lifetime of 3,600 seconds (1 hour). Expired tokens are immediately rejected with HTTP 401 (`ERR_TOKEN_EXPIRED`).
5. **Not Before (`nbf`):** Enforces clock skew tolerance $\le 5\text{ seconds}$.
6. **Issued At (`iat`):** Rejects tokens issued in the future.
7. **Unique Token Identifier (`jti`):** Checked against Redis revocation blacklist to support instantaneous session invalidation / logout.
8. **Tenant ID (`tid`):** Verified against the user's active memberships in `tenant_memberships`.

### 2.2 Ingress Validation & Zero-Trust Rule
> [!CRITICAL] Zero Client Trust Rule
> **Clients are NEVER permitted to dictate tenant identity.**
> 1. If an incoming HTTP request contains a `tenant_id` query parameter or JSON body field that differs from the authenticated `tid` claim in the verified JWT, the API Gateway immediately rejects the request with **HTTP 403 Forbidden** (`ERR_TENANT_MISMATCH`).
> 2. For webhook callbacks (Twilio, Exotel, Telegram, WhatsApp), tenant identity is determined server-side by mapping the receiving phone number or webhook path to `credential_vault` using cryptographic signature verification.

### 2.3 Service-to-Service Authentication
Internal microservices communicating across nodes (e.g. Control API to LiveKit SFU, or Voice Workers to PostgreSQL) use **asymmetric Ed25519 service assertion tokens**:
- Lifetime: strictly 60 seconds.
- Claims: `{"sub": "svc:voice-worker-01", "aud": "nexus-internal", "tid": "<target_tenant_id>"}`.
- Authenticated at the transport layer via kernel-level WireGuard mesh encryption (`10.10.0.0/24`).

---

## 3. Transaction-Scoped PostgreSQL Isolation (Safe RLS)

### 3.1 The Flaw in Naive `SET LOCAL` Usage
A critical vulnerability in multi-tenant connection pooling occurs when `SET LOCAL` is executed outside an explicit transaction block:
- In autocommit mode, `SET LOCAL` has no effect or raises a warning, leaving queries completely un-scoped.
- If standard `SET app.current_tenant_id = ...` is used, the setting persists on the physical connection. If that connection is returned to the pool without being sanitized, the next checkout (potentially for a different tenant) inherits the previous tenant's identity!

### 3.2 The Safe Transaction-Scoped Wrapper Pattern
To guarantee mathematical tenant isolation across connection pool reuse, Nexus enforces this mandatory Python transaction pattern:

```python
# src/core/db.py: Mandatory Transaction-Scoped Tenant Context Wrapper
from contextlib import asynccontextmanager
from psycopg_pool import AsyncConnectionPool

class TenantDatabaseSession:
    def __init__(self, pool: AsyncConnectionPool, tenant_id: str):
        self.pool = pool
        self.tenant_id = tenant_id

    @asynccontextmanager
    async def transaction(self):
        async with self.pool.connection() as conn:
            # 1. Explicitly begin transaction block
            async with conn.transaction():
                # 2. Scope tenant variable strictly to this transaction
                await conn.execute(
                    "SET LOCAL app.current_tenant_id = %s;", 
                    (self.tenant_id,)
                )
                try:
                    yield conn
                except Exception:
                    # 3. On exception, transaction rolls back automatically,
                    # clearing the transaction-scoped tenant variable
                    raise
            # 4. Connection Pool Return Sanitization:
            # psycopg_pool reset handler executes DISCARD ALL or RESET ALL
            # ensuring zero session state leaks into the pool
```

### 3.3 Connection Pool Return Behavior
- The connection pool configuration enforces a reset callback upon returning connections:
  ```python
  async def reset_connection(conn):
      await conn.execute("RESET ALL; SET SESSION AUTHORIZATION DEFAULT;")
  ```
- This ensures that even if an unhandled crash interrupts execution, stale tenant session context is purged before the socket is checked out by another worker.

### 3.4 Administrative Access & Maintenance Isolation
- **Application Roles:** The runtime connects as `nexus_app_role`, which possesses `NOBYPASSRLS`. It is physically incapable of querying rows across tenants.
- **Migration & Admin Role:** Schema migrations (Alembic) and maintenance jobs execute as `nexus_migration_role`, which is restricted to deployment maintenance windows and prohibited from serving live HTTP client traffic.

---

## 4. Memory & Knowledge Base Isolation

### 4.1 Vector Indexing vs. Access Control
> [!CRITICAL] Mandatory Architectural Clarification
> **An HNSW vector index is NOT a physical isolation mechanism.**
> An HNSW (Hierarchical Navigable Small World) index is an approximate nearest-neighbor graph search data structure designed purely for metric distance indexing. It has **zero security boundaries**.
> In Nexus, isolation is enforced exclusively by:
> 1. **PostgreSQL Row-Level Security (RLS)** filtering query candidates at the relational engine level.
> 2. **Parameterized compound SQL queries** restricting the candidate pool before or during index scans:
>    ```sql
>    SELECT id, content, 1 - (embedding <=> $1) AS similarity
>    FROM semantic_memories
>    WHERE tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid
>      AND (access_scope = 'tenant_wide' OR user_id = $2)
>    ORDER BY embedding <=> $1
>    LIMIT 10;
>    ```

### 4.2 Document & Memory Lifecycle
- **Tenant Scoping:** All vector records in `semantic_memories` and `knowledge_chunks` carry a compound foreign key `(tenant_id, id)`.
- **Cryptographic Purging (Right to be Forgotten):** When a tenant or document collection is deleted, cascading relational foreign keys purge all chunk vectors from disk and trigger VACUUM to reclaim storage.

---

## 5. Credential Protection: Standard Envelope Encryption

To secure sensitive carrier API tokens (Twilio Auth Tokens, Exotel API Tokens) and third-party credentials, Nexus implements an industry-standard **Envelope Encryption Architecture** using **AES-256-GCM**:

```mermaid
flowchart TD
    subgraph KMS ["Key Management Infrastructure"]
        KEK["Master Key-Encryption Key (KEK)\n- 256-bit AES key\n- Managed via KMS / Environment Vault\n- Never touches persistent disk"]
    end

    subgraph TenantKeyStore ["Database: tenant_keys"]
        WrappedDEK["Wrapped Data-Encryption Key (wrapped_dek)\n- Unique 256-bit AES DEK per tenant\n- Encrypted under KEK using AES-256-GCM\n- Carries KEK version and DEK salt"]
    end

    subgraph DataStore ["Database: credential_vault"]
        Payload["Encrypted Credential Payload\n- Encrypted under tenant DEK using AES-256-GCM\n- 12-byte cryptographically secure random nonce\n- 16-byte authentication tag"]
    end

    KEK -->|Unwraps on Demand| WrappedDEK
    WrappedDEK -->|Provides Plaintext DEK in Memory| Payload
```

### 5.1 Cryptographic Primitives & Specifications:
1. **Master Key-Encryption Key (KEK):** A 256-bit AES key loaded into memory at container boot via a secure environment variable or external KMS (HashiCorp Vault / AWS KMS). The KEK is never written to disk or the database.
2. **Tenant Data-Encryption Key (DEK):** Each tenant has a unique 256-bit AES key generated using a cryptographically secure pseudorandom number generator (CSPRNG).
3. **Envelope Wrapping:** The tenant DEK is encrypted under the KEK using AES-256-GCM and stored in `tenant_keys` (`wrapped_dek`, `kek_identifier`, `dek_version`).
4. **Data Encryption (Payloads):** Credential payloads (API keys, carrier tokens) are encrypted with the tenant's DEK:
   - **Nonce:** A fresh 12-byte cryptographically secure random nonce is generated per encryption operation. Nonces are **never reused**.
   - **Auth Tag:** A 16-byte GCM authentication tag guarantees ciphertext integrity and authenticity.
5. **Key Rotation & Revocation:**
   - **KEK Rotation:** Re-encrypts all wrapped DEKs under a new KEK without re-encrypting the underlying credential payloads.
   - **DEK Rotation:** Generates a new DEK version for a tenant, re-encrypts the tenant's credentials, and securely zeroes the old DEK from memory.
   - **Instant Revocation:** Deleting a tenant's wrapped DEK from `tenant_keys` immediately renders all that tenant's stored credentials cryptographically unrecoverable.
6. **Credential Access Auditing:** Every DEK unwrapping operation emits an immutable audit event to `audit_logs` recording `actor_id`, `timestamp`, and `credential_alias`.

---

## 6. Multi-Tenant Isolation Test Plan

> [!IMPORTANT]
> **Separation of Existing Tests vs. Proposed Test Plan:**
> The current 130 passing tests in `poc/voice-agent/tests/` validate the single-tenant voice pipeline, codecs, and PostgreSQL connection stress.
> The **16 test cases below constitute the formal Multi-Tenant Isolation Test Plan** to be authored and executed in Phase 3B alongside the multi-tenant runtime implementation.

| Test ID | Test Case Objective | Method & Validation Assertion | Status |
| :---: | :--- | :--- | :---: |
| **MT-01** | Tenant A cannot read Tenant B's agents | Authenticate as Tenant A; query `/api/v1/agents/{b_agent_id}`. Assert **HTTP 404 / 403** and zero metadata returned. | Proposed (Phase 3B) |
| **MT-02** | Tenant A cannot modify Tenant B's agents | Authenticate as Tenant A; execute `PUT /api/v1/agents/{b_agent_id}`. Assert **HTTP 403 Forbidden** and DB unchanged. | Proposed (Phase 3B) |
| **MT-03** | Tenant A cannot access Tenant B's sessions | Query `/api/v1/runtime/conversations/{b_session_id}` as Tenant A. Assert **HTTP 404 / 403** and transcript blocked. | Proposed (Phase 3B) |
| **MT-04** | Tenant A cannot retrieve Tenant B's memories | Perform vector query with Tenant A JWT. Assert zero Tenant B embeddings returned in results. | Proposed (Phase 3B) |
| **MT-05** | Tenant A cannot retrieve Tenant B's knowledge docs | Execute RAG search as Tenant A. Assert zero chunks from Tenant B collections appear in citations. | Proposed (Phase 3B) |
| **MT-06** | Tenant A cannot use Tenant B's credentials | Initiate outbound call from Tenant A using Tenant B's provider alias. Assert **HTTP 403 / 404** rejection. | Proposed (Phase 3B) |
| **MT-07** | Tenant A cannot execute Tenant B's workflows | Trigger n8n integration webhook with mismatched tenant token. Assert execution blocked. | Proposed (Phase 3B) |
| **MT-08** | Forged tenant IDs are rejected | Client passes Tenant B in JSON body with Tenant A JWT. Assert **HTTP 403 `ERR_TENANT_MISMATCH`**. | Proposed (Phase 3B) |
| **MT-09** | Missing tenant claims are rejected | Submit request with JWT missing `tid` claim. Assert **HTTP 401 Unauthorized (`ERR_INVALID_TOKEN`)**. | Proposed (Phase 3B) |
| **MT-10** | Expired or invalid tokens are rejected | Submit request with expired JWT (`exp < now`). Assert **HTTP 401 Unauthorized (`ERR_TOKEN_EXPIRED`)**. | Proposed (Phase 3B) |
| **MT-11** | Connection pool reuse does not leak tenant context | Check out connection as Tenant A; return to pool. Check out as Tenant B. Assert `current_setting` is sanitized. | Proposed (Phase 3B) |
| **MT-12** | Transaction rollback clears tenant context | Abort transaction with unhandled error. Verify `SET LOCAL` is cleared on subsequent pool checkouts. | Proposed (Phase 3B) |
| **MT-13** | Background jobs preserve correct tenant identity | Enqueue async RAG chunking job for Tenant A. Verify worker executes strictly within Tenant A RLS context. | Proposed (Phase 3B) |
| **MT-14** | Vector searches cannot return cross-tenant records | Direct SQL similarity scan across `semantic_memories`. Verify RLS blocks all rows where `tenant_id != current`. | Proposed (Phase 3B) |
| **MT-15** | Voice room & token authorization enforce boundaries | Client attempts to join LiveKit room `nexus-vox-b` with Tenant A token. Assert room access denied by SFU. | Proposed (Phase 3B) |
| **MT-16** | Agent delegation cannot inherit unauthorized permissions| Subagent A delegates to Subagent B. Assert delegation cannot exceed maximum depth or invoke unapproved MCP tools.| Proposed (Phase 3B) |

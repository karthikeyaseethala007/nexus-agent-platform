# Nexus Agent Platform: Multi-Tenant Data Model & Schema Specification
## Unified Relational & Vector Schema for Personal & Business Tenants

- **Document ID:** `NEXUS-DATA-001`
- **Phase:** 3A.2.1 (Validation Findings Remediation)
- **Status:** APPROVED TARGET DESIGN
- **Last Updated:** 2026-11-22
- **Related Documents:** `consolidated-target-architecture.md`, `tenant-isolation-rbac.md`

---

## 1. Multi-Tenant Architectural Model

To eliminate the operational overhead of maintaining separate platform editions, Nexus implements a **Shared Database, Shared Schema with Logical Isolation** architecture, fortified by **Row-Level Security (RLS)** and **Application-Level Authorization Gates**.

### 1.1 Tenant Types & Unified Ownership Hierarchy
The data model cleanly supports two primary tenant operational archetypes without altering database schemas:

1. **Personal Tenant (`tenant_type = 'personal'`):**
   - Created automatically upon user registration.
   - 1:1 relationship with an individual human owner.
   - Simplified access control: The user is automatically granted `tenant_owner` privileges.
   - Ideal for developers, power users, and independent creators running personal assistants.
2. **Business Tenant (`tenant_type = 'business'`):**
   - Represents an enterprise organization, company, or division.
   - 1:N relationship with multiple organizational members.
   - Supports granular Role-Based Access Control (RBAC), team hierarchies, shared agent rosters, and centralized corporate billing.

```mermaid
erDiagram
    TENANTS ||--o{ USERS : "owns / belongs to"
    TENANTS ||--o{ TENANT_MEMBERSHIPS : "contains"
    USERS ||--o{ TENANT_MEMBERSHIPS : "holds"
    TENANTS ||--o{ TENANT_KEYS : "holds wrapped DEK"
    TENANTS ||--o{ AGENTS : "registers"
    AGENTS ||--o{ AGENT_VERSIONS : "tracks"
    TENANTS ||--o{ CONVERSATIONS : "owns"
    CONVERSATIONS ||--o{ MESSAGES : "contains"
    TENANTS ||--o{ SEMANTIC_MEMORIES : "isolates"
    TENANTS ||--o{ KNOWLEDGE_COLLECTIONS : "owns"
    KNOWLEDGE_COLLECTIONS ||--o{ KNOWLEDGE_CHUNKS : "indexes"
    TENANTS ||--o{ CREDENTIAL_VAULT : "encrypts via DEK"
    TENANTS ||--o{ TELEPHONY_SESSIONS : "records"
    TENANTS ||--o{ USAGE_LEDGER : "attributes"
    TENANTS ||--o{ AUDIT_LOGS : "logs"

    TENANTS {
        uuid id PK
        string type "personal | business"
        string name
        string slug
        string status
        jsonb settings
        timestamp created_at
    }

    TENANT_KEYS {
        uuid id PK
        uuid tenant_id FK
        string kek_identifier
        bytea wrapped_dek
        integer dek_version
    }

    USERS {
        uuid id PK
        string email
        string password_hash
        string full_name
        boolean is_active
        timestamp created_at
    }

    TENANT_MEMBERSHIPS {
        uuid id PK
        uuid tenant_id FK
        uuid user_id FK
        string role "owner | admin | member | viewer"
        jsonb permissions
        timestamp created_at
    }
```

---

## 2. Complete Relational & Vector Schema DDL (PostgreSQL 16)

```sql
-- ============================================================================
-- NEXUS AGENT PLATFORM: UNIFIED MULTI-TENANT DDL SPECIFICATION
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS "pgcrypto";
CREATE EXTENSION IF NOT EXISTS "vector";

-- ----------------------------------------------------------------------------
-- 1. TENANTS & USER IDENTITY
-- ----------------------------------------------------------------------------

CREATE TABLE tenants (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_type VARCHAR(32) NOT NULL CHECK (tenant_type IN ('personal', 'business', 'system')),
    name VARCHAR(255) NOT NULL,
    slug VARCHAR(64) NOT NULL UNIQUE,
    status VARCHAR(32) NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended', 'pending_deletion')),
    plan_tier VARCHAR(32) NOT NULL DEFAULT 'standard' CHECK (plan_tier IN ('free', 'starter', 'standard', 'enterprise')),
    monthly_budget_ceiling_usd NUMERIC(10, 4) NOT NULL DEFAULT 100.0000,
    settings JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE users (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    email VARCHAR(255) NOT NULL UNIQUE,
    password_hash VARCHAR(255) NOT NULL,
    full_name VARCHAR(255) NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    is_platform_admin BOOLEAN NOT NULL DEFAULT FALSE,
    default_tenant_id UUID REFERENCES tenants(id) ON DELETE SET NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE tenant_memberships (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role VARCHAR(32) NOT NULL CHECK (role IN ('owner', 'admin', 'member', 'viewer', 'service_account')),
    custom_permissions JSONB NOT NULL DEFAULT '[]'::jsonb,
    joined_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_tenant_user UNIQUE (tenant_id, user_id)
);

CREATE INDEX idx_tenant_memberships_user ON tenant_memberships (user_id);
CREATE INDEX idx_tenant_memberships_tenant ON tenant_memberships (tenant_id);

-- ----------------------------------------------------------------------------
-- 2. ENVELOPE ENCRYPTION: TENANT KEYS (DEK STORE)
-- ----------------------------------------------------------------------------

CREATE TABLE tenant_keys (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    kek_identifier VARCHAR(64) NOT NULL, -- Master KEK ID / version in KMS or secret store
    wrapped_dek BYTEA NOT NULL, -- 256-bit AES DEK encrypted under KEK via AES-256-GCM
    dek_nonce BYTEA NOT NULL, -- 12-byte CSPRNG nonce used for DEK wrapping
    dek_auth_tag BYTEA NOT NULL, -- 16-byte GCM authentication tag for wrapped DEK
    dek_version INTEGER NOT NULL DEFAULT 1,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_tenant_dek_version UNIQUE (tenant_id, dek_version)
);

CREATE INDEX idx_tenant_keys_tenant ON tenant_keys (tenant_id, is_active);

-- ----------------------------------------------------------------------------
-- 3. AGENT REGISTRY & DECLARATIVE CONFIGURATION
-- ----------------------------------------------------------------------------

CREATE TABLE agents (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    name VARCHAR(255) NOT NULL,
    slug VARCHAR(64) NOT NULL,
    description TEXT,
    visibility VARCHAR(32) NOT NULL DEFAULT 'private' CHECK (visibility IN ('private', 'tenant_shared', 'system_template')),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_by UUID REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_tenant_agent_slug UNIQUE (tenant_id, slug)
);

CREATE TABLE agent_versions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id UUID NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    version_tag VARCHAR(32) NOT NULL, -- e.g. '1.0.0'
    system_prompt TEXT NOT NULL,
    model_alias VARCHAR(64) NOT NULL DEFAULT 'tier_fast_chat',
    temperature NUMERIC(3, 2) NOT NULL DEFAULT 0.70,
    max_tokens INTEGER NOT NULL DEFAULT 4096,
    allowed_mcp_servers JSONB NOT NULL DEFAULT '[]'::jsonb,
    allowed_mcp_tools JSONB NOT NULL DEFAULT '[]'::jsonb,
    forbidden_tools JSONB NOT NULL DEFAULT '[]'::jsonb,
    max_delegation_depth INTEGER NOT NULL DEFAULT 3,
    speech_config JSONB NOT NULL DEFAULT '{"vad": "silero", "stt": "deepgram", "tts": "cartesia"}'::jsonb,
    approval_policies JSONB NOT NULL DEFAULT '{}'::jsonb,
    is_published BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_agent_version UNIQUE (agent_id, version_tag)
);

CREATE INDEX idx_agents_tenant ON agents (tenant_id);
CREATE INDEX idx_agent_versions_agent ON agent_versions (agent_id);

-- ----------------------------------------------------------------------------
-- 4. UNIFIED CONVERSATIONS, SESSIONS & MESSAGES
-- ----------------------------------------------------------------------------

CREATE TABLE conversations (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    agent_id UUID NOT NULL REFERENCES agents(id) ON DELETE RESTRICT,
    user_id UUID REFERENCES users(id) ON DELETE SET NULL,
    channel VARCHAR(32) NOT NULL CHECK (channel IN ('web_chat', 'browser_voice', 'telegram', 'whatsapp', 'twilio_pstn', 'exotel_pstn', 'api')),
    channel_session_ref VARCHAR(255), -- External CallSid, Telegram ChatId, or WhatsApp Phone
    status VARCHAR(32) NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'completed', 'failed')),
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    started_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    ended_at TIMESTAMPTZ
);

CREATE TABLE messages (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    conversation_id UUID NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    sender_type VARCHAR(32) NOT NULL CHECK (sender_type IN ('user', 'agent', 'system', 'tool')),
    sender_id VARCHAR(255),
    content TEXT NOT NULL,
    content_redacted TEXT, -- Masked PII for compliance/auditing
    tool_calls JSONB,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd NUMERIC(10, 6) NOT NULL DEFAULT 0.000000,
    latency_ms INTEGER,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX idx_conversations_tenant ON conversations (tenant_id, started_at DESC);
CREATE INDEX idx_conversations_channel_ref ON conversations (tenant_id, channel, channel_session_ref);
CREATE INDEX idx_messages_conversation ON messages (conversation_id, created_at ASC);
CREATE INDEX idx_messages_tenant ON messages (tenant_id);

-- ----------------------------------------------------------------------------
-- 5. PERSISTENT SEMANTIC MEMORY & KNOWLEDGE RAG (pgvector)
-- ----------------------------------------------------------------------------

CREATE TABLE semantic_memories (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    user_id UUID REFERENCES users(id) ON DELETE CASCADE,
    agent_id UUID REFERENCES agents(id) ON DELETE CASCADE,
    memory_type VARCHAR(32) NOT NULL DEFAULT 'semantic' CHECK (memory_type IN ('working', 'episodic', 'semantic', 'fact')),
    content TEXT NOT NULL,
    embedding VECTOR(1536), -- Sized for text-embedding-3-small (1536 dims)
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    confidence_score NUMERIC(4, 3) NOT NULL DEFAULT 1.000,
    access_scope VARCHAR(32) NOT NULL DEFAULT 'user_private' CHECK (access_scope IN ('user_private', 'agent_shared', 'tenant_wide')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMPTZ
);

-- HNSW Vector Index for Vector Similarity (Candidate Acceleration, NOT an isolation boundary)
CREATE INDEX idx_semantic_memories_embedding ON semantic_memories 
USING hnsw (embedding vector_cosine_ops) 
WITH (m = 16, ef_construction = 64);

CREATE INDEX idx_semantic_memories_tenant_scope ON semantic_memories (tenant_id, access_scope, user_id);

CREATE TABLE knowledge_collections (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    name VARCHAR(255) NOT NULL,
    description TEXT,
    embedding_model VARCHAR(64) NOT NULL DEFAULT 'tier_embedding',
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE knowledge_chunks (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    collection_id UUID NOT NULL REFERENCES knowledge_collections(id) ON DELETE CASCADE,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    document_title VARCHAR(255) NOT NULL,
    chunk_index INTEGER NOT NULL,
    content TEXT NOT NULL,
    embedding VECTOR(1536),
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX idx_knowledge_chunks_embedding ON knowledge_chunks 
USING hnsw (embedding vector_cosine_ops) 
WITH (m = 16, ef_construction = 64);

CREATE INDEX idx_knowledge_chunks_tenant_coll ON knowledge_chunks (tenant_id, collection_id);

-- ----------------------------------------------------------------------------
-- 6. CREDENTIAL VAULT (Encrypted under Tenant DEK via AES-256-GCM)
-- ----------------------------------------------------------------------------

CREATE TABLE credential_vault (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    dek_version INTEGER NOT NULL DEFAULT 1,
    provider VARCHAR(64) NOT NULL, -- 'twilio', 'exotel', 'deepgram', 'anthropic', 'openai'
    credential_alias VARCHAR(64) NOT NULL,
    encrypted_payload BYTEA NOT NULL, -- Ciphertext containing API keys/tokens encrypted via tenant DEK
    nonce BYTEA NOT NULL, -- 12-byte CSPRNG initialization vector (never reused)
    auth_tag BYTEA NOT NULL, -- 16-byte GCM authentication tag
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_tenant_provider_alias UNIQUE (tenant_id, provider, credential_alias)
);

CREATE INDEX idx_credential_vault_tenant ON credential_vault (tenant_id);

-- ----------------------------------------------------------------------------
-- 7. DURABLE TELEPHONY, IDEMPOTENCY & CARRIER CONCURRENCY
-- ----------------------------------------------------------------------------

CREATE TABLE telephony_call_sessions (
    call_id VARCHAR(64) PRIMARY KEY, -- Twilio CallSid or Exotel CallSid
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    carrier VARCHAR(32) NOT NULL CHECK (carrier IN ('twilio', 'exotel', 'sip_gateway', 'livekit_webrtc')),
    direction VARCHAR(16) NOT NULL CHECK (direction IN ('inbound', 'outbound')),
    from_number VARCHAR(32) NOT NULL,
    to_number VARCHAR(32) NOT NULL,
    livekit_room_name VARCHAR(128) NOT NULL,
    status VARCHAR(32) NOT NULL CHECK (status IN ('initiated', 'ringing', 'in_progress', 'completed', 'busy', 'failed', 'no_answer')),
    recording_url TEXT,
    recording_duration_sec INTEGER DEFAULT 0,
    cost_telephony_usd NUMERIC(10, 6) DEFAULT 0.000000,
    cost_ai_usd NUMERIC(10, 6) DEFAULT 0.000000,
    started_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    ended_at TIMESTAMPTZ
);

CREATE TABLE telephony_recipient_locks (
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    recipient_number VARCHAR(32) NOT NULL,
    locked_by_call_id VARCHAR(64) NOT NULL,
    acquired_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant_id, recipient_number)
);

CREATE TABLE telephony_idempotency_records (
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    idempotency_key VARCHAR(128) NOT NULL,
    call_id VARCHAR(64),
    status VARCHAR(32) NOT NULL CHECK (status IN ('PENDING', 'COMMITTED', 'AMBIGUOUS_TIMEOUT', 'FAILED')),
    response_payload JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant_id, idempotency_key)
);

CREATE TABLE telephony_webhook_events (
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    event_id VARCHAR(128) NOT NULL,
    carrier VARCHAR(32) NOT NULL,
    event_type VARCHAR(64) NOT NULL,
    payload JSONB NOT NULL,
    processed_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant_id, event_id)
);

CREATE INDEX idx_telephony_call_sessions_tenant ON telephony_call_sessions (tenant_id, started_at DESC);

-- ----------------------------------------------------------------------------
-- 8. USAGE, COST METERING & AUDIT LOGS
-- ----------------------------------------------------------------------------

CREATE TABLE usage_ledger (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    user_id UUID REFERENCES users(id) ON DELETE SET NULL,
    agent_id UUID REFERENCES agents(id) ON DELETE SET NULL,
    resource_type VARCHAR(64) NOT NULL CHECK (resource_type IN ('llm_tokens', 'stt_seconds', 'tts_characters', 'telephony_minutes', 'mcp_invocations')),
    resource_provider VARCHAR(64) NOT NULL,
    quantity NUMERIC(12, 4) NOT NULL,
    unit_rate_usd NUMERIC(12, 6) NOT NULL,
    total_cost_usd NUMERIC(10, 6) NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE audit_logs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    actor_user_id UUID REFERENCES users(id) ON DELETE SET NULL,
    action VARCHAR(64) NOT NULL,
    resource_type VARCHAR(64) NOT NULL,
    resource_id VARCHAR(255) NOT NULL,
    ip_address INET,
    user_agent TEXT,
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX idx_usage_ledger_tenant_period ON usage_ledger (tenant_id, recorded_at);
CREATE INDEX idx_audit_logs_tenant ON audit_logs (tenant_id, created_at DESC);

-- ----------------------------------------------------------------------------
-- 9. TRANSACTION-SCOPED ROW-LEVEL SECURITY (RLS) POLICIES
-- ----------------------------------------------------------------------------

ALTER TABLE tenants ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenant_keys ENABLE ROW LEVEL SECURITY;
ALTER TABLE agents ENABLE ROW LEVEL SECURITY;
ALTER TABLE conversations ENABLE ROW LEVEL SECURITY;
ALTER TABLE messages ENABLE ROW LEVEL SECURITY;
ALTER TABLE semantic_memories ENABLE ROW LEVEL SECURITY;
ALTER TABLE knowledge_chunks ENABLE ROW LEVEL SECURITY;
ALTER TABLE credential_vault ENABLE ROW LEVEL SECURITY;
ALTER TABLE telephony_call_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE usage_ledger ENABLE ROW LEVEL SECURITY;

CREATE POLICY tenant_isolation_tenants ON tenants
    FOR ALL USING (id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid);

CREATE POLICY tenant_isolation_tenant_keys ON tenant_keys
    FOR ALL USING (tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid);

CREATE POLICY tenant_isolation_agents ON agents
    FOR ALL USING (tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid);

CREATE POLICY tenant_isolation_conversations ON conversations
    FOR ALL USING (tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid);

CREATE POLICY tenant_isolation_messages ON messages
    FOR ALL USING (tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid);

CREATE POLICY tenant_isolation_memories ON semantic_memories
    FOR ALL USING (tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid);

CREATE POLICY tenant_isolation_knowledge ON knowledge_chunks
    FOR ALL USING (tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid);

CREATE POLICY tenant_isolation_vault ON credential_vault
    FOR ALL USING (tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid);

CREATE POLICY tenant_isolation_calls ON telephony_call_sessions
    FOR ALL USING (tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid);

CREATE POLICY tenant_isolation_usage ON usage_ledger
    FOR ALL USING (tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid);
```

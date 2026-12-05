# Nexus Agent Platform — Control-Plane Authentication & API Architecture (Phase 3B.2 P0.1)

- **Decisions Enforced:** `DEC-001` (FastAPI + Uvicorn ASGI), `DEC-003` (Keycloak OIDC/JWKS RS256 + canonical `tenant_id` + `nexus-api` audience), `DEC-006` (internal-only metrics listener on port `9090`).

## 1. Control-Plane vs. Media-Plane Separation
- **Control Plane (`src/web/server.py`):** Runs FastAPI + Uvicorn ASGI (default loopback `127.0.0.1:8080`, container ingress configured via `NEXUS_BIND_HOST` behind Caddy). Handles OIDC authentication, tenant authorization, tool approval/rejection/cancellation, encrypted credential management, LiveKit token minting, and carrier webhooks.
- **Metrics Listener (`create_metrics_app`):** Runs as an isolated ASGI listener on `127.0.0.1:9090` (internal WireGuard/Prometheus scrape network only). `/metrics` is intentionally absent on `:8080`.
- **Media Runtime (`src/core/livekit_worker.py`):** Connects to LiveKit SFU separately without exposing HTTP webhook/approval endpoints or holding user IdP signing keys.

## 2. OIDC / JWKS Verification Contract (`src/core/auth.py`)
- `OIDCPrincipalAuthenticator` pins **`RS256`** (`allowed_algorithms=("RS256",)`), rejecting `alg=none` and symmetric `HS*` confusion attempts.
- **Required claims:** `sub`, `tenant_id` (canonical; **`tid` is rejected and never accepted as a fallback**), `permissions`, `jti`, `exp`, `iat`, `nbf`, `iss` (configurable Keycloak realm URL), `aud` (`nexus-api` default).
- **Bounds & Outage Behavior:** Clock skew tolerance (`nbf`/`exp`/`iat`) capped at `<= 5s`; max token TTL `<= 3600s`. `JWKSKeyResolver` caches keys, refreshes once (rate-limited) on unknown `kid`, serves within bounded grace if IdP is unreachable, and **fails closed** (HTTP 503) past grace expiry.
- **Revocation:** Checked on every protected route via `JTIRevocationStore` (`RedisJTIRevocationStore` in staging/production; explicit `InMemoryJTIRevocationStore` in unit tests). Outages fail closed (HTTP 503).

## 3. Authorization & Human Approvals (`src/web/security_middleware.py`)
- **Zero Client Trust:** Any caller-supplied `tenant_id` in query parameters or JSON body that conflicts with `principal.tenant_id` is rejected with HTTP `403` (`ERR_TENANT_MISMATCH`).
- **Human Approvals:** `POST /api/v1/tools/{id}/approve|reject|cancel` forbid caller-supplied `approver_id` (`extra="forbid"`), pass the raw bearer JWT into `PostgresModelRepository`, enforce Separation of Duties (`approved_by != requested_by`), argument/tool fingerprint verification, expiration (`410`), and replay prevention (`409`).
- **Trusted Proxies:** `reconstruct_external_url` honors `X-Forwarded-Proto/Host` strictly when socket peer IP matches `NEXUS_TRUSTED_PROXY_IPS`.
- **Dev Simulation:** `/api/simulate_turn` returns `404` outside explicit `NEXUS_ENV=development` + `NEXUS_ENABLE_DEV_SIMULATION=true`, and still requires a valid JWT.

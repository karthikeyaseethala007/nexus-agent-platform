# Phase 3B.1.1 — Architecture Decision Log (Approved Phase 3B.2 Baseline)

- **Last Updated:** 2026-11-25
- **Approval Basis:** Project Owner Phase 3B.2 Implementation Authorization (incorporating `DEC-001`–`DEC-009`)
- **Note:** `phase-3b-1-1-decision-log-resolved-proposal.md` and `phase-3b-1-1-decision-resolution-addendum.md` were absent at Phase 3B.2 start; per owner authorization, the decisions below are formally approved directly into this log without requiring those files.

| ID | Topic | Approved Decision | Status |
| :--- | :--- | :--- | :--- |
| `DEC-001` | HTTP framework | Replace `ThreadingHTTPServer` in `src/web/server.py` with **FastAPI + Uvicorn ASGI**, separated from LiveKit media workers. | **Approved** |
| `DEC-002` | KMS backend | Implement provider-neutral `KMSProvider` abstraction with explicit local test/dev provider and **OCI Vault KMS** adapter (`oci` SDK). Live OCI calls prohibited in Phase 3B.2; fail closed on KMS errors. | **Approved** |
| `DEC-003` | OIDC provider | **Keycloak OIDC/JWKS** using strict **`RS256`** initially; canonical `tenant_id` claim (`tid` NOT accepted as alternative); audience `nexus-api`; configurable issuer URL & JWKS URL; fail closed on missing/invalid claims or Redis `jti` outage. | **Approved** |
| `DEC-004` | Legacy ciphertext | Temporary audited **`v1` dual-read** compatibility with **`v2`-only new writes** (`nexcred:v2` binding `tenant_id`, domain, provider/carrier, field, version in AEAD AAD). Preserve all existing `v1` DB records untouched; test migration on isolated test data only. | **Approved** |
| `DEC-005` | Staging topology | **All-in-one local Docker Compose profile** (`local`, `test`, `integration`); **OCI control plane + Hetzner media plane** split via WireGuard for staging deployment definitions/IaC (no cloud provisioning in Phase 3B.2). | **Approved** |
| `DEC-006` | Metrics | Separate internal-only Prometheus metrics listener on port **9090** (not exposed on public API/Caddy edge). | **Approved** |
| `DEC-007` | Python runtime | **Python 3.12** target for Docker images, Linux lockfiles, and CI runtime. Interim local tests run on project `.venv` (`Python 3.14.6`); Python 3.12 runtime compatibility remains explicitly unverified until executed in a Python 3.12 environment. | **Approved** |
| `DEC-008` | LLM gateway | **OpenRouter** (`https://openrouter.ai/api/v1`) as primary/default inference gateway. Direct provider adapters are future alternatives, not automatic fallback paths; no silent `MockProviderAdapter` fallback in `LIVE_ONLY`. | **Confirmed** |
| `DEC-009` | OpenRouter credentials | Support explicit `CENTRAL` (central Nexus key with tenant quotas/attribution) and `TENANT` (tenant's own encrypted OpenRouter key) modes; no silent switching; encrypted and tenant-scoped; fail closed if missing/invalid. | **Confirmed** |

## Local Environment Exceptions Recorded at Approval
- **Redis:** Not installed locally; P0.1/P0.2 unit & ASGI tests use an explicit in-memory Redis revocation adapter, while live Redis daemon integration checks are marked `BLOCKED`.
- **Docker:** Not installed locally; P0.5 Dockerfiles, Compose profiles, Caddyfile, PgBouncer, and `livekit.yaml` are statically validated (`yaml`/Compose schema & script checks), while Compose/PgBouncer/Caddy runtime smoke tests are marked `BLOCKED`.
- **Python 3.12:** Not installed locally (`.venv` is Python 3.14.6); Dockerfiles target `python:3.12-slim-bookworm` with compatibility explicitly marked unverified in 3.12 runtime.

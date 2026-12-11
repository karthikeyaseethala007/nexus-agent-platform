# Live External Acceptance Handoff Checklists

**Status:** All `7` external acceptance groups (`postgres`, `redis`, `oci-kms`, `oidc`, `model-manager`, `livekit`, `media-providers`) remain **`BLOCKED`** pending external infrastructure, credentials, authorizations, formal compliance sign-off, and independent security review.
**Solo-Maintainer Ownership:** Nexus has one **Project Maintainer** who owns engineering, implementation, local testing, configuration, and acceptance coordination (and may fulfill the OCI, IdP, DBA, and Provider operational checklists below wherever authorized access exists). **Independent Security Review** remains an external gate. See [EXTERNAL_ACCEPTANCE_OWNERS.md](file:///Users/karthikeya.s/Documents/agent/docs/EXTERNAL_ACCEPTANCE_OWNERS.md).
**Security Rule:** Never place real passwords, API keys, private keys, or secret tokens in this document or in git.

---

## 1. Database & Cache Checklist (`postgres`, `redis`, `model-manager`)
- [ ] Complete independent security review of `docs/POSTGRES_SECURITY_REVIEW_PACKAGE.md`.
- [ ] Provision isolated ephemeral scratch DB `nexus_integration_test` on `127.0.0.1:5433` (confirm no tunnel/proxy to shared/prod DB).
- [ ] Create `nexus_scratch_marker` table and row (`marker_key='isolated_integration_test'`, `marker_value='NEXUS_EPHEMERAL_SCRATCH_DB'`) and grant `SELECT` to `nexus_app` and `nexus_maintenance`.
- [ ] Supply runtime/maintenance/out-of-band migration secret references via Vault (never plaintext in repo):
  - `NEXUS_DB_TEST_URL`, `NEXUS_DB_TEST_MAINT_URL` (for `postgres` group; requires `NEXUS_ALLOW_DESTRUCTIVE_TEST_DB=1`)
  - `NEXUS_DB_RUNTIME_URL` (for `model-manager` group / `__nexus_central__`)
- [ ] Provision ephemeral Redis 7 instance and supply `NEXUS_REDIS_URL` (for `redis` and `oidc` groups).

## 2. OCI Vault KMS Checklist (`oci-kms`, `model-manager`)
- [ ] Confirm `NEXUS_KMS_BACKEND=oci_vault` target environment.
- [ ] Provide non-secret OCI identifiers and HTTPS endpoints:
  - `NEXUS_OCI_KMS_KEY_ID` (`ocid1.key...`)
  - `NEXUS_OCI_KMS_CRYPTO_ENDPOINT` (`https://...`)
  - `NEXUS_OCI_KMS_MGMT_ENDPOINT` (`https://...`)
  - `NEXUS_OCI_VAULT_ID` (`ocid1.vault...`)
- [ ] Confirm authorized OCI execution identity (instance principal, resource principal, or local OCI profile) and IAM policies for KMS encrypt/decrypt/Vault read.

## 3. Identity Provider (OIDC) Checklist (`oidc`)
- [ ] Confirm Keycloak / OIDC tenant configuration uses `RS256` (fail-closed against `HS256` / `none`).
- [ ] Supply HTTPS OIDC configuration:
  - `NEXUS_OIDC_ISSUER` (`https://...`)
  - `NEXUS_OIDC_JWKS_URL` (`https://...`)
  - `NEXUS_OIDC_AUDIENCE`
  - `NEXUS_OIDC_ALLOWED_ALGORITHMS=RS256`
- [ ] Confirm Redis connectivity (`NEXUS_REDIS_URL`) for JTI revocation checks.

## 4. LiveKit & Paid Provider Checklist (`livekit`, `media-providers`)
- [ ] Confirm target runtime environment (`NEXUS_ENV`) and start authorized LiveKit SFU + token server only during approved acceptance window.
- [ ] Supply non-secret LiveKit endpoint (`LIVEKIT_URL` `ws://` or `wss://`) and Vault-injected `LIVEKIT_API_KEY` / `LIVEKIT_API_SECRET`.
- [ ] Explicitly authorize live SFU acceptance (`NEXUS_ACCEPTANCE_LIVE_SFU=1`).
- [ ] For `media-providers`: obtain explicit billing authorization (`--allow-paid-provider-calls`) and inject required provider keys (`OPENROUTER_API_KEY`, `DEEPGRAM_API_KEY`, `CARTESIA_API_KEY`, `ELEVENLABS_API_KEY`, `OPENAI_API_KEY`) via runtime secret store only.

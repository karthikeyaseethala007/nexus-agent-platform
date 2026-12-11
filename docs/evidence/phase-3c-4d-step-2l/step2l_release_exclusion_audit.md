# Step 2L Release Exclusion Audit
## Phase 3C.4D Step 2L

**Methods:** Filesystem inspection + `git ls-files` + `git check-ignore -v` after updating `.gitignore`.  
**No files were deleted and the Git index was not modified.**

---

## Exclusion Verification Table (`VERIFIED`)

| Required Exclusion | Exists in Tree? | Tracked? | `.gitignore` Rule (Verified via `git check-ignore`) |
|---|---|---|---|
| `poc/voice-agent/bin/livekit-server` | Yes (53.7 MB binary) | Untracked | `.gitignore:139:poc/voice-agent/bin/` (**Added & Verified**) |
| Root ZIP bundles (`nexus-phase-*.zip`, `poc/voice-agent/*.zip`) | Yes (15+ root ZIPs, 2 PoC ZIPs) | Untracked | `.gitignore:143-144` (**Added & Verified**) |
| Root SHA-256 bundles (`PHASE_3B_2_9*.sha256`) | Yes (2 files) | Untracked | `.gitignore:145:PHASE_3B_*.sha256` (**Added & Verified**) |
| Root manifest/bundle docs (`nexus-phase-*-manifest.txt`, `nexus_phase_3a_3_1_remediation_bundle.md`) | Yes (11+ files) | Untracked | `.gitignore:146-147` (**Added & Verified**) |
| `.env` / `.env.*` (except `.env.example`) | None present | Untracked | `.gitignore:16-18` (Existing & Verified) |
| Credentials, tokens, keys, certs (`*.pem`, `*.key`, `*.crt`, `secrets/`) | None present | Untracked | `.gitignore:19-28` (Existing & Verified) |
| Local SQLite DBs & journals (`*.db`, `*.sqlite*`, `*-wal`, `*-shm`, `*-journal`) | None present | Untracked | `.gitignore:89-100` (Existing & Verified) |
| Logs, recordings, transcripts (`*.log`, `*.wav`, `*.pcm`, `*.raw`) | None present | Untracked | `.gitignore:104, 140-142` (`*.log` existing; audio added) |
| Terraform state & local config (`*.tfstate*`, `.terraform/`, `terraform.tfvars`) | None present | Untracked | `.gitignore:132-136` (**Added & Verified**; `!terraform.tfvars.example` preserved) |
| Private operational evidence (`docs/evidence/**`, `phase-*-results/**`) | Yes | Untracked | `OWNER_REVIEW_REQUIRED` (excluded from public release allowlist; kept local) |

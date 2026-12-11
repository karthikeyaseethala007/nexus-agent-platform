# CLAUDE.md — Nexus Agent Platform

Project-level agent instructions for this repository. Adapted from a reference
ruleset (concise explanations, conventional commits, show the verify command,
composition over inheritance) to this repo's actual Python stack — the
reference's npm/React rules do not apply here.

## Precedence (read first)

- [`GEMINI.md`](GEMINI.md) is the authoritative baseline and wins on any
  conflict with this file, skills, or workflows. Read it, plus
  [`.specify/memory/constitution.md`](.specify/memory/constitution.md),
  before any change.
- Summary of the binding guardrails (GEMINI.md / constitution govern if this
  summary and they disagree):
  - Local only: no `git push`, no new remotes, no `gh`/`glab`/`codex` calls.
  - No commits, branches, installs, or external/paid provider calls without
    explicit user approval for that task.
  - No DB/infra mutations, service/container startup, migrations, or
    destructive Postgres tests (`NEXUS_ALLOW_DESTRUCTIVE_TEST_DB`) without
    explicit approval.
  - Strict secret hygiene: never print, generate, rotate, or open secrets.
  - Never weaken tests or security controls (OIDC RS256, fail-closed Redis
    JTI revocation, KMS envelope encryption, Postgres FORCE RLS, role
    separation, tenant isolation, HITL gates) to get a pass.
  - Truthful reporting: `BLOCKED`/`NOT_RUN`/mocked checks are never passes;
    label agent-run results `SELF-VERIFIED`.

## Stack

- Python >= 3.11 (see `pyproject.toml`), FastAPI + Pydantic v2, psycopg 3
  (PostgreSQL 16+ / pgvector), PyJWT, httpx/aiohttp/websockets.
- Voice/telephony PoC under `poc/voice-agent/`: LiveKit Agents with
  Deepgram/Cartesia/ElevenLabs plugins, Silero VAD.

## Layout

- `tests/` — root test suite; `poc/voice-agent/tests/` — voice-agent suite
  (`testpaths` in `pytest.ini` / `pyproject.toml` covers both).
- `poc/voice-agent/src/` — `core/`, `speech/`, `telephony/`, `web/`,
  `voice_engine/`, `tools/`, `harness2/`.
- `docs/` — architecture, review, and phase reports. `.specify/` — Spec-Kit
  artifacts (constitution in `.specify/memory/`).

## Commands

There is no npm build here. Verify changes with pytest:

```sh
python -m pytest tests/<targeted_file>.py -q      # targeted offline regression
python -m pytest poc/voice-agent/tests/<file>.py -q
python -m pytest -q                                   # full offline baseline (tests/ + poc/voice-agent/tests/)
```

- `asyncio_mode = auto`; markers: `unit` (zero external services) and
  `integration` (requires PostgreSQL — only run when explicitly authorized).
- Before any approved local commit: targeted tests + offline baseline +
  `gitleaks --redact` (per constitution).

## Working rules

- Keep explanations concise; show the exact terminal command used to verify.
- Conventional commit format (`type(scope): subject`) — but only commit when
  the constitution's explicit-approval gate for the task is met.
- Prefer composition over inheritance.
- Preserve existing comments/docstrings outside the change scope.
- Feature scope is frozen: no new feature work or edits without explicit
  user approval (constitution §V).

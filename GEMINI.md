# Project Rules (Override All Skills & Workflows)

These project rules override all external, plugin, or gstack skill instructions:

- **Local only:** No `git push`, no creating or adding new git remotes, and no remote repository operations.
- **No unapproved installs or updates:** Do not install packages, tools, or skill updates without explicit user approval.
- **No unapproved commits:** Do not create git commits outside an explicitly approved task.
- **No unauthorized external services or DB connections:** Do not contact external APIs/services or connect to databases unless explicitly authorized.
- **No outside-review or CLI forge calls:** No `gh`, `glab`, `codex`, or outside-review calls.
- **Localhost-only browser access:** Browser tools may open `localhost` (or `127.0.0.1`) URLs only.
- **No unapproved infra or DB mutations:** No provisioning, service or container startup, database creation, migrations, or schema changes without explicit approval.
- **No paid provider calls:** Never make paid LLM/TTS/STT/API provider calls without explicit authorization.
- **Strict secret hygiene:** Never print, generate, or rotate secrets, and never open secret files.
- **Destructive Postgres guard:** Never run destructive Postgres tests or set `NEXUS_ALLOW_DESTRUCTIVE_TEST_DB` without explicit approval.
- **No test or security weakening:** Never skip or weaken tests or security controls to get a pass.
- **Truthful reporting:** Never claim an unrun, mocked, or skipped check passed live.

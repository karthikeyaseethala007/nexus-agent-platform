# Spec-Kit (`specify-cli`) Installation Record

**Date:** 2026-12-07
**Project Root:** `/Users/karthikeya.s/Documents/agent`

---

## 1. Installed Version & Source

- **Package:** `specify-cli==1.4.8`
- **Source:** Official `github/spec-kit` repository pinned to release tag `v1.4.8` (commit `4ffb98d96e958f51492544e31a6edeee2f029cfd`)
- **Install Command:**
  ```bash
  uv tool install specify-cli --from git+https://github.com/github/spec-kit.git@v1.4.8
  ```
- **Executable Path:** `/Users/karthikeya.s/.local/bin/specify` (managed under `uv` tools directory)
- **Integration Key:** `agy` (Antigravity), script type `sh`

---

## 2. Project Initialization Command & Files Added

- **Command Executed:**
  ```bash
  /Users/karthikeya.s/.local/bin/specify init --here --force --non-interactive --ignore-agent-tools --integration agy --script sh
  ```
- **Files Added (Tracked in `.specify/`):**
  - `.specify/.gitignore`
  - `.specify/init-options.json`
  - `.specify/integration.json`
  - `.specify/integrations/agy.manifest.json`, `.specify/integrations/speckit.manifest.json`
  - `.specify/memory/.constitution-template.json`, `.specify/memory/constitution.md`
  - `.specify/scripts/bash/{check-prerequisites.sh,common.sh,create-new-feature.sh,markdown_sections.py,resolve-template.sh,setup-plan.sh,setup-tasks.sh}`
  - `.specify/templates/{checklist,constitution,plan,spec,tasks}-template.md`
  - `.specify/workflows/speckit/workflow.yml`, `.specify/workflows/workflow-registry.json`
- **Files Added (Ignored in `.agents/skills/` via `.gitignore:164`):**
  - `.agents/skills/speckit-{analyze,checklist,clarify,constitution,converge,implement,plan,specify,tasks}/SKILL.md`
- **Settings / Extension Status:**
  - `git` extension was **not** installed (no `before_specify` branch-creation hook).
  - `SPECKIT_AGY_ALLOW_ALL_TOOLS` and `SPECKIT_INTEGRATION_AGY_ALLOW_ALL_TOOLS` were **not** set.
  - Existing `GEMINI.md` (`sha256: 3db67a0fd99e880ab804a0ffe924739c87e41ac63930fe37efd8ba4e1e314acf`) and all 15 `.agents/skills/gstack*` symlinks were untouched.

---

## 3. Security & Governance Findings

- **Network Access:** `specify init` scaffolds solely from bundled CLI assets (zero network calls during `init`; no `curl`/`wget` calls in `.specify/scripts/` or `.specify/workflows/`).
- **Git Mutations:** `specify init` created no git branches, commits, or `.git` modifications.
- **Rule Precedence:** Repository `GEMINI.md` and project guardrails **override** all Spec-Kit skills, templates, and workflows (no `git push`, no remotes, no unapproved installs/commits, no unauthorized DB/external/paid calls).

---

## 4. Update & Uninstall Procedure

- **Update (pinned tag only):**
  ```bash
  uv tool install --force specify-cli --from git+https://github.com/github/spec-kit.git@vX.Y.Z
  ```
- **Uninstall:**
  ```bash
  uv tool uninstall specify-cli
  rm -rf .specify .agents/skills/speckit-*
  ```

# gstack Skill Inventory (Antigravity IDE + CLI)

Installed from `/Users/karthikeya.s/gstack` (`v1.108.0.0`, commit `41750a2f55bce2636aad7a718440f50dfeab18e1`).
Workspace IDE skills live in `/Users/karthikeya.s/Documents/agent/.agents/skills/`; CLI skills live in `~/.gemini/antigravity-cli/skills/`.

| Skill | Phase | Availability | External Auth / Gate | Purpose |
|---|---|---|---|---|
| `gstack` | Router | IDE + CLI | No | Root gstack router and shared reference assets |
| `gstack-office-hours` | `discover` | IDE + CLI | No | Structured product/problem discovery and design doc generation |
| `gstack-plan-ceo-review` | `plan` | IDE + CLI | No | Founder/product scope & strategy review |
| `gstack-plan-eng-review` | `plan` | IDE + CLI | No | Architecture, data flow, failure modes, and test-plan review |
| `gstack-plan-design-review` | `design` | IDE | No | Interactive UI/UX plan review and visual/a11y critique |
| `gstack-autoplan` | `plan` | IDE + CLI | No | Automated multi-perspective plan review pipeline |
| `gstack-review` | `review` | IDE + CLI | No | Pre-landing diff review for production bugs and security gaps |
| `gstack-qa-only` | `qa` | IDE | No | Report-only QA verification with evidence and repro steps |
| `gstack-qa` | `qa` | IDE + CLI | No | Full test-fix-verify QA loop against running app or test suite |
| `gstack-test-audit` | `qa` | IDE | No | Audit test coverage, assertion strength, and regression gaps |
| `gstack-health` | `qa` | IDE | No | Code quality and repository health diagnostics |
| `gstack-document-release` | `release` | IDE | No | Post-change documentation sync and release notes verification |
| `gstack-ship` | `release` | IDE + CLI | **Gated** (`GITHUB_PUSH_PROHIBITED`) | Release readiness & PR/push workflow (blocked by Nexus local-only policy unless authorized) |
| `gstack-retro` | `retro` | IDE | No | Engineering retrospective and verified outcome synthesis |
| `gstack-careful` | `safety` | IDE + CLI | No | Advisory guardrails before destructive shell/file operations |
| `gstack-freeze` | `safety` | IDE + CLI | No | Restrict edits to a specific directory boundary |
| `gstack-unfreeze` | `safety` | IDE + CLI | No | Lift directory edit boundary set by `gstack-freeze` |
| `gstack-guard` | `safety` | IDE | No | Combined careful + freeze safety mode |
| `gstack-upgrade` | `maintenance` | IDE + CLI | **Gated** (`EXTERNAL_AUTH_OR_NETWORK_REQUIRED`) | Upgrade local gstack installation (requires explicit authorization) |

## Unavailable Requested Skills in Upstream `v1.108.0.0`
- `cso` and `investigate` are not present in `/Users/karthikeya.s/gstack` at commit `41750a2f55bce2636aad7a718440f50dfeab18e1`, so they were not installed or fabricated.

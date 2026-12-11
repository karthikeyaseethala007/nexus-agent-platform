# gstack + Nexus Harness 2 Integration

## 1. Architecture & Separation of Responsibilities
`gstack` does **not** replace Harness 2. Each system has a distinct, complementary role:

- **Nexus Harness 2 (`poc/voice-agent/src/harness2/`):**
  - Primary orchestrator for task discovery (`IntelligentTaskPlanner`), engineering memory (`EngineeringMemoryStore`), failure diagnosis (`AutonomousDebugger`), evaluation (`ContinuousEvaluator`), regression gating (`RegressionChecker`), self-improvement (`SelfImprovementEngine`), and Nexus security enforcement (`SafetyEngine`).
- **gstack (`~/gstack`, `.agents/skills/gstack-*`):**
  - Provides specialist engineering workflows for discovery (`gstack-office-hours`), planning (`gstack-plan-ceo-review`, `gstack-plan-eng-review`, `gstack-plan-design-review`, `gstack-autoplan`), pre-landing code review (`gstack-review`), QA (`gstack-qa-only`, `gstack-qa`, `gstack-test-audit`, `gstack-health`), documentation/release (`gstack-document-release`, `gstack-ship`), retrospective (`gstack-retro`), and advisory safety boundaries (`gstack-careful`, `gstack-freeze`, `gstack-unfreeze`, `gstack-guard`).

## 2. Implemented Bridge (`src/harness2/gstack_bridge.py`)
- **Module:** [gstack_bridge.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/harness2/gstack_bridge.py)
- **Exports:** `GstackBridge`, `GstackWorkflow` in [__init__.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/harness2/__init__.py)
- **CLI Subcommand:** `python -m src.harness2 workflows [--phase <phase>] [--json]` in [cli.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/harness2/cli.py)

### Category & Phase Mapping
| Harness 2 Task Category | Recommended gstack Workflows |
|---|---|
| `security` | `gstack-review`, `gstack-careful`, `gstack-guard` |
| `correctness` | `gstack-plan-eng-review`, `gstack-review` |
| `testing` | `gstack-qa-only`, `gstack-test-audit`, `gstack-qa` |
| `documentation` | `gstack-document-release` |
| `infrastructure` | `gstack-health` |
| `BLOCKED` (any category) | `gstack-qa-only`, `gstack-health` |

## 3. Security & Policy Guardrails
- `GstackBridge.check_workflow_gate()` enforces Nexus local-only constraints:
  - `gstack-ship` is blocked (`GITHUB_PUSH_PROHIBITED`) unless explicitly authorized.
  - `gstack-upgrade` is gated (`EXTERNAL_AUTH_OR_NETWORK_REQUIRED`) unless explicitly authorized.
  - External Codex/Claude outside-review steps are not invoked automatically (neither CLI is installed, and `TELEMETRY: off`).
  - Existing Nexus DB, OCI, KMS, and OIDC invariants in `SafetyEngine` remain unchanged.

## 4. Verification Results
- **Harness 2 Validation Suite (`tests/test_harness2.py`):**
  - Command: `.venv/bin/pytest tests/test_harness2.py -v`
  - Result: `10 passed in 0.16s` (includes `test_13_gstack_bridge_discovery_and_gating`).
- **Nexus Offline Test Baseline:**
  - Command: `.venv/bin/pytest --ignore=tests/test_harness2.py --ignore=tests/test_live_sfu_integration.py -q`
  - Result: `246 passed, 34 skipped in 10.84s`.
  - Note: Running without `--ignore=tests/test_live_sfu_integration.py` fails on the 3 live SFU integration tests (`ConnectionRefusedError` on `127.0.0.1:8080`) because no live SFU server is running.

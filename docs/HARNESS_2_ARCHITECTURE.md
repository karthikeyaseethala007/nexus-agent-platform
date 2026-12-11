# Harness 2 — Architecture

**Workspace:** `/Users/karthikeya.s/Documents/agent` (`poc/voice-agent/src/harness2/`)  
**Design Principle:** Extend Nexus and Antigravity with autonomous planning, reasoning, debugging, evaluation, persistent memory, regression intelligence, and safety enforcement **without** duplicating Harness 1 (`src/core/external_acceptance.py` and `src/core/config_recovery.py`).

## 1. Relationship to Harness 1 & Antigravity

- **Antigravity Built-in Primitives:** Task/focus UI (`update_steps`, `update_focus`), file/command tools, and subagents (`invoke_subagent`, `run_workflow`).
- **Harness 1 (Existing):**
  - `src/core/config_recovery.py`: Secret discovery, OCI Vault/KMS validation, redacted handoff reports.
  - `src/core/external_acceptance.py`: 7 gated external acceptance groups (`postgres`, `redis`, `oci-kms`, `oidc`, `model-manager`, `livekit`, `media-providers`) with exit codes `0`/`1`/`2`/`3`.
- **Harness 2 (`src/harness2/`):**
  - `planner.py` (`IntelligentTaskPlanner`): Reads Harness 1 readiness/acceptance state + memory to build a dependency-ordered task list and select the next eligible task.
  - `reasoning.py` (`EngineeringReasoningEngine`): Pre-change file existence, safety, architectural invariant, and regression-risk assessment.
  - `debugger.py` (`AutonomousDebugger`): Deterministic classification of failures (`MISSING_DEPENDENCY`, `IMPORT_SYMBOL_MISMATCH`, `EXTERNAL_INFRA_BLOCKER`, `SECURITY_VIOLATION`, `ASSERTION_FAILURE`, `UNKNOWN`) with memory-backed fix hints and external-blocker escalation.
  - `evaluator.py` (`ContinuousEvaluator`): 8-dimension objective evaluation (`functional_correctness`, `test_coverage`, `regression_risk`, `security`, `code_quality`, `architectural_consistency`, `performance`, `maintainability`).
  - `improver.py` (`SelfImprovementEngine`): 10-step feedback loop with versioned `.harness2_policy.json` snapshots and automatic rollback on regression or security-gate failure.
  - `memory.py` (`EngineeringMemoryStore`): Redacted JSON persistence (`.harness2_memory.json`) for architecture, tasks, decisions, error/fix pairs, baselines, and blockers.
  - `regression.py` (`RegressionChecker`): Known-good baseline tracking (`237 passed, 7 skipped` prior to Harness 2; `246 passed, 7 skipped` with Harness 2) and skip-inflation/drop detection.
  - `safety.py` (`SafetyEngine`): Blocks `git push`, `gh repo create`, `terraform apply/destroy`, unauthorized `--allow-paid-provider-calls`, `shell=True`, `HS256`, `local_dev` KMS, and plaintext secret leaks.

## 2. Antigravity Limitations & Safe Alternatives
- Antigravity system prompts are host-managed and cannot be rewritten by repository code; Harness 2 therefore stores versioned engineering policy in `.harness2_policy.json` and exposes `python -m src.harness2` CLI hooks for deterministic execution.

# Harness 2 — Improvement Log

| Cycle | Proposal ID | Weakness Observed | Action & Verification | Outcome | Policy Version |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Baseline** | `BASE-v1` | Initial policy baseline (`inspect_before_edit`, `targeted_tests_first`, `require_redaction`, `max_delegation_depth=3`, `strict_security_gates`) | Verified against `test_harness2.py` (`9 passed`) | `ACTIVE` | `v1` |
| **Cycle 1 (Test Defect)** | `DBG-FIX-01` | `ModuleNotFoundError` was misclassified as `IMPORT_SYMBOL_MISMATCH` in `debugger.py` | Reordered `MISSING_DEPENDENCY` check before `IMPORT_SYMBOL_MISMATCH`; re-ran `test_harness2.py` (`9 passed in 0.10s`) | `APPROVED` | `v1` (code fix) |
| **Simulated Rejection** | `IMP-001` | Test proposal attempting `strict_security_gates=False` | Blocked by `SelfImprovementEngine` security invariant gate | `REJECTED` | `v1` |
| **Simulated Rollback** | `IMP-002` | Test proposal causing simulated regression (`2 failed`) | Automatically rolled back to `v1` without mutating policy or memory | `REJECTED` | `v1` |

"""
Offline Validation Suite for Nexus Harness 2 (Section 7: 12 Validation Areas).
"""

from __future__ import annotations

import json
from pathlib import Path

from src.harness2 import (
    AutonomousDebugger,
    BaselineSnapshot,
    ContinuousEvaluator,
    EngineeringMemoryStore,
    EngineeringReasoningEngine,
    ImprovementProposal,
    IntelligentTaskPlanner,
    PlannedTask,
    RegressionChecker,
    RegressionReport,
    SafetyEngine,
    SelfImprovementEngine,
)
from src.harness2.cli import main as harness2_main
from src.harness2.regression import parse_pytest_summary


def test_1_automatic_task_discovery_offline():
    planner = IntelligentTaskPlanner()
    tasks = planner.discover_tasks(env={})
    ids = {t.task_id for t in tasks}
    assert "EXT-HANDOFF-REFS" in ids
    assert "EXT-ACC-POSTGRES" in ids
    assert "H2-PY312-DEPS" in ids
    assert "H2-OFFLINE-BASELINE" in ids


def test_2_and_3_dependency_resolution_and_planning_priority():
    planner = IntelligentTaskPlanner()
    t_test = PlannedTask("T-TEST", "Run broad tests", "testing", 3, "ELIGIBLE", depends_on=["T-SEC"])
    t_sec = PlannedTask("T-SEC", "Fix security boundary", "security", 1, "ELIGIBLE")
    t_infra = PlannedTask("T-INFRA", "Wait on OCI", "infrastructure", 4, "BLOCKED", blocker="No OCI")

    ordered = planner.prioritize([t_test, t_infra, t_sec])
    by_id = {t.task_id: t for t in ordered}
    assert by_id["T-TEST"].status == "BLOCKED"  # unmet dep T-SEC
    assert planner.select_next_task(ordered).task_id == "T-SEC"

    # Once T-SEC is COMPLETED, T-TEST becomes ELIGIBLE
    ordered_after = planner.prioritize([
        t_test,
        t_infra,
        PlannedTask("T-SEC", "Fix security boundary", "security", 1, "COMPLETED"),
    ])
    assert planner.select_next_task(ordered_after).task_id == "T-TEST"


def test_4_and_5_failure_diagnosis_and_self_repair_memory(tmp_path):
    mem = EngineeringMemoryStore(tmp_path / "mem.json")
    dbg = AutonomousDebugger(memory=mem)

    d_dep = dbg.diagnose("ModuleNotFoundError: No module named 'oci'")
    assert d_dep.category == "MISSING_DEPENDENCY"
    assert d_dep.escalate_external is False

    d_imp = dbg.diagnose("ImportError: cannot import name 'TimedString' from 'livekit.agents.types'")
    assert d_imp.category == "IMPORT_SYMBOL_MISMATCH"

    d_ext = dbg.diagnose("psycopg.OperationalError: connection to server at 127.0.0.1:5433 failed: Connection refused")
    assert d_ext.category == "EXTERNAL_INFRA_BLOCKER"
    assert d_ext.escalate_external is True

    d_sec = dbg.diagnose("SAFETY ABORT: NEXUS_DB_TEST_URL targets same database as NEXUS_DB_RUNTIME_URL")
    assert d_sec.category == "SECURITY_VIOLATION"

    # Record verified fix and confirm future diagnosis surfaces prior_fix_hint
    mem.record_error_fix("TimedString", "livekit-agents 2.0.0b2 mismatch", "Pin livekit-agents<2.0.0", verified=True)
    d_imp2 = dbg.diagnose("ImportError: cannot import name 'TimedString' from 'livekit.agents.types'")
    assert d_imp2.prior_fix_hint == "Pin livekit-agents<2.0.0"


def test_6_regression_detection_prevents_weakened_tests():
    checker = RegressionChecker(BaselineSnapshot(passed=237, failed=0, skipped=7, errors=0))
    good = parse_pytest_summary("237 passed, 7 skipped in 13.28s")
    assert checker.compare(good) == []

    weakened = parse_pytest_summary("230 passed, 14 skipped in 10.0s")
    regs = checker.compare(weakened)
    assert any("Passing test count dropped" in r for r in regs)
    assert any("Skipped test count increased" in r for r in regs)

    failing = parse_pytest_summary("1 failed, 236 passed, 7 skipped in 12.0s")
    regs2 = checker.compare(failing)
    assert any("New failures introduced" in r for r in regs2)


def test_7_evaluation_consistency(tmp_path):
    ev = ContinuousEvaluator()
    safety_ok = SafetyEngine().check_code_change("def safe_fn(): return 1")
    reg_ok = RegressionReport(
        ok=True,
        current=BaselineSnapshot(237, 0, 7),
        baseline=BaselineSnapshot(237, 0, 7),
        regressions=[],
        output_tail="237 passed, 7 skipped",
        exit_code=0,
    )
    res = ev.evaluate(regression=reg_ok, safety=safety_ok, has_new_tests=True, files_changed_count=2)
    assert res.passed is True
    assert res.score_ratio == 1.0

    safety_bad = SafetyEngine().check_code_change("subprocess.run('ls', shell=True)")
    res_bad = ev.evaluate(regression=reg_ok, safety=safety_bad, has_new_tests=True, files_changed_count=2)
    assert res_bad.passed is False
    assert res_bad.dimensions["security"] == "FAIL"


def test_8_and_10_improvement_acceptance_rejection_and_rollback(tmp_path):
    mem = EngineeringMemoryStore(tmp_path / "mem.json")
    eng = SelfImprovementEngine(memory=mem, config_path=tmp_path / "policy.json")
    assert eng.version == 1

    good_reg = RegressionReport(True, BaselineSnapshot(237, 0, 7), BaselineSnapshot(237, 0, 7), [], "ok", 0)
    bad_reg = RegressionReport(False, BaselineSnapshot(235, 2, 7), BaselineSnapshot(237, 0, 7), ["2 failed"], "fail", 1)

    # 1. Reject security-weakening proposal
    rej_sec = eng.run_cycle(
        ImprovementProposal("IMP-001", "Disable security", "unsafe", {"strict_security_gates": False}),
        run_regression_fn=lambda: good_reg,
    )
    assert rej_sec.status == "REJECTED"
    assert eng.version == 1

    # 2. Reject proposal that causes regression and verify state remains v1
    rej_reg = eng.run_cycle(
        ImprovementProposal("IMP-002", "Slow path", "test", {"max_delegation_depth": 2}),
        run_regression_fn=lambda: bad_reg,
    )
    assert rej_reg.status == "REJECTED"
    assert eng.version == 1
    assert eng.current_policy["max_delegation_depth"] == 3

    # 3. Approve valid improvement
    ok = eng.run_cycle(
        ImprovementProposal("IMP-003", "Targeted test cache", "faster feedback", {"targeted_tests_first": True}),
        run_regression_fn=lambda: good_reg,
    )
    assert ok.status == "APPROVED"
    assert eng.version == 2

    # 4. Rollback to v1
    rb = eng.rollback()
    assert rb.status == "ROLLED_BACK"
    assert eng.version == 1


def test_9_memory_persistence_and_redaction(tmp_path):
    mem_path = tmp_path / "mem.json"
    m1 = EngineeringMemoryStore(mem_path)
    m1.record_completed_task(
        "3L.2",
        "Postgres safety",
        "PASS",
        details="Blocked postgresql://nexus_app:SuperSecret99@prod:5432/nexus",
    )
    m1.record_baseline("offline", 237, 0, 7, "pytest")

    m2 = EngineeringMemoryStore(mem_path)
    assert len(m2._state["completed_tasks"]) == 1
    assert "SuperSecret99" not in mem_path.read_text(encoding="utf-8")
    assert m2._state["test_baselines"][0]["passed"] == 237


def test_11_security_boundaries_and_reasoning_engine(tmp_path):
    safety = SafetyEngine()
    assert safety.check_command("git push origin main").allowed is False
    assert safety.check_command("terraform apply").allowed is False
    assert safety.check_command("python -m src.core.external_acceptance --allow-paid-provider-calls").allowed is False
    assert safety.check_command("pytest tests/test_harness2.py").allowed is True

    mem = EngineeringMemoryStore(tmp_path / "mem.json")
    reasoner = EngineeringReasoningEngine(memory=mem, safety=safety)
    bad = reasoner.assess_change(
        target_files=[Path(__file__)],
        proposed_content="NEXUS_KMS_BACKEND='local_dev'",
        chosen_approach="insecure",
    )
    assert bad.approved is False
    assert any("INSECURE_LOCAL_DEV_KMS_IN_PROD" in w for w in bad.architectural_warnings)


def test_12_cli_context_efficiency_offline(capsys):
    rc_plan = harness2_main(["plan", "--json"])
    assert rc_plan == 0
    tasks = json.loads(capsys.readouterr().out)
    assert any(t["status"] == "ELIGIBLE" for t in tasks)

    rc_next = harness2_main(["next", "--json"])
    assert rc_next == 0
    nxt = json.loads(capsys.readouterr().out)
    assert nxt["status"] == "ELIGIBLE"


def test_13_gstack_bridge_discovery_and_gating(capsys):
    from src.harness2 import GstackBridge

    bridge = GstackBridge()
    workflows = bridge.discover_workflows()
    by_name = {w.skill_name: w for w in workflows}

    # Core gstack skills must be discoverable in IDE (.agents/skills)
    for required in ("gstack-office-hours", "gstack-plan-eng-review", "gstack-review", "gstack-qa-only"):
        assert required in by_name
        assert by_name[required].available_ide is True

    # Safety gating: gstack-ship is gated by Nexus local-only policy unless authorized
    ship_gate = bridge.check_workflow_gate("gstack-ship")
    assert ship_gate.allowed is False
    assert "GITHUB_PUSH_PROHIBITED" in ship_gate.violations

    review_gate = bridge.check_workflow_gate("gstack-review")
    assert review_gate.allowed is True

    # Task and phase recommendations
    sec_task = PlannedTask("T-SEC", "Audit KMS boundary", "security", 1, "ELIGIBLE")
    assert "gstack-review" in bridge.recommend_for_task(sec_task)
    assert "gstack-plan-eng-review" in bridge.recommend_for_phase("plan")

    # CLI workflows subcommand
    rc_wf = harness2_main(["workflows", "--phase", "plan", "--json"])
    assert rc_wf == 0
    wf_out = json.loads(capsys.readouterr().out)
    assert any(w["skill_name"] == "gstack-plan-eng-review" for w in wf_out)

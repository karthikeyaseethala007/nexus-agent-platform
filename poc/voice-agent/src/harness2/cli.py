"""
Harness 2 CLI Entry Point (`python -m src.harness2`).
"""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from typing import Optional, Sequence

from src.harness2.debugger import AutonomousDebugger
from src.harness2.gstack_bridge import GstackBridge
from src.harness2.memory import EngineeringMemoryStore
from src.harness2.planner import IntelligentTaskPlanner
from src.harness2.safety import SafetyEngine


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Nexus Harness 2 — Autonomous Engineering Intelligence CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan", help="Discover and prioritize tasks without network calls.")
    p_plan.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_next = sub.add_parser("next", help="Select the highest-priority eligible local task.")
    p_next.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_debug = sub.add_parser("diagnose", help="Classify a failure log and recommend remediation.")
    p_debug.add_argument("--text", required=True, help="Failure text or pytest summary.")

    p_safety = sub.add_parser("safety-check", help="Check a command against Nexus safety boundaries.")
    p_safety.add_argument("--command", required=True, help="Command string to validate.")

    p_mem = sub.add_parser("memory", help="Inspect persisted Harness 2 engineering memory summary.")
    p_mem.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_wf = sub.add_parser("workflows", help="Inspect integrated gstack specialist workflows.")
    p_wf.add_argument("--phase", help="Filter or recommend workflows for a lifecycle phase.")
    p_wf.add_argument("--json", action="store_true", help="Emit JSON output.")

    args = parser.parse_args(argv)
    mem = EngineeringMemoryStore()

    if args.command == "plan":
        planner = IntelligentTaskPlanner()
        completed = [t["task_id"] for t in mem._state.get("completed_tasks", [])]
        tasks = planner.discover_tasks(completed_ids=completed)
        payload = [asdict(t) for t in tasks]
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            for t in tasks:
                print(f"[{t.status:9s}] (P{t.priority}) {t.task_id}: {t.title}")
        return 0

    if args.command == "next":
        planner = IntelligentTaskPlanner()
        completed = [t["task_id"] for t in mem._state.get("completed_tasks", [])]
        nxt = planner.select_next_task(planner.discover_tasks(completed_ids=completed))
        if args.json:
            print(json.dumps(asdict(nxt) if nxt else None, indent=2))
        else:
            print(f"Next eligible task: {nxt.task_id} — {nxt.title}" if nxt else "No eligible local tasks.")
        return 0

    if args.command == "diagnose":
        res = AutonomousDebugger(memory=mem).diagnose(args.text)
        print(json.dumps(asdict(res), indent=2))
        return 0

    if args.command == "safety-check":
        res = SafetyEngine().check_command(args.command)
        print(json.dumps(asdict(res), indent=2))
        return 0 if res.allowed else 1

    if args.command == "memory":
        summary = {
            "completed_tasks": len(mem._state.get("completed_tasks", [])),
            "decisions": len(mem._state.get("decisions", [])),
            "errors_and_fixes": len(mem._state.get("errors_and_fixes", [])),
            "test_baselines": len(mem._state.get("test_baselines", [])),
            "blockers": len(mem._state.get("blockers", [])),
        }
        print(json.dumps(summary, indent=2))
        return 0

    if args.command == "workflows":
        bridge = GstackBridge()
        items = bridge.discover_workflows()
        if args.phase:
            rec = set(bridge.recommend_for_phase(args.phase))
            items = [w for w in items if w.skill_name in rec or w.phase == args.phase.strip().lower()]
        payload = [asdict(w) for w in items]
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            for w in items:
                loc = "IDE+CLI" if (w.available_ide and w.available_cli) else ("IDE" if w.available_ide else ("CLI" if w.available_cli else "MISSING"))
                print(f"[{loc:7s}] ({w.phase:11s}) {w.skill_name}: {w.purpose}")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())

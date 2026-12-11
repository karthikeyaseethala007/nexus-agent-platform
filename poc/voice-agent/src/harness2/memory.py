"""
Harness 2 Persistent Engineering Memory.

Stores non-secret structured engineering state (architecture, completed tasks,
decisions, error/fix history, baselines, blockers, and next tasks) on disk so
future turns avoid repeatedly rediscovering unchanged project context.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.core.config_recovery import redact_secret_text

DEFAULT_MEMORY_PATH = Path(__file__).resolve().parents[2] / ".harness2_memory.json"


def _default_state() -> Dict[str, Any]:
    return {
        "schema_version": "1.0",
        "updated_at": time.time(),
        "architecture": {},
        "completed_tasks": [],
        "decisions": [],
        "errors_and_fixes": [],
        "known_limitations": [],
        "test_baselines": [],
        "blockers": [],
        "next_tasks": [],
        "metrics_history": [],
    }


class EngineeringMemoryStore:
    """Thread-safe/atomic JSON-backed engineering memory store (never stores secrets)."""

    def __init__(self, path: Optional[Path | str] = None) -> None:
        self.path = Path(path) if path is not None else DEFAULT_MEMORY_PATH
        self._state: Dict[str, Any] = self._load()

    def _load(self) -> Dict[str, Any]:
        if not self.path.exists():
            return _default_state()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                base = _default_state()
                base.update(data)
                return base
        except Exception:
            pass
        return _default_state()

    def save(self) -> None:
        self._state["updated_at"] = time.time()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state, indent=2, sort_keys=False), encoding="utf-8")
        tmp.replace(self.path)

    def snapshot(self) -> Dict[str, Any]:
        return json.loads(json.dumps(self._state))

    def restore(self, snap: Dict[str, Any]) -> None:
        self._state = json.loads(json.dumps(snap))
        self.save()

    def set_architecture(self, summary: Dict[str, Any]) -> None:
        self._state["architecture"] = summary
        self.save()

    def record_completed_task(self, task_id: str, title: str, outcome: str, details: str = "") -> None:
        self._state["completed_tasks"].append(
            {
                "task_id": task_id,
                "title": title,
                "outcome": outcome,
                "details": redact_secret_text(details),
                "timestamp": time.time(),
            }
        )
        self.save()

    def record_decision(self, decision_id: str, summary: str, rationale: str) -> None:
        self._state["decisions"].append(
            {
                "decision_id": decision_id,
                "summary": redact_secret_text(summary),
                "rationale": redact_secret_text(rationale),
                "timestamp": time.time(),
            }
        )
        self.save()

    def record_error_fix(self, signature: str, root_cause: str, fix: str, verified: bool) -> None:
        self._state["errors_and_fixes"].append(
            {
                "signature": redact_secret_text(signature),
                "root_cause": redact_secret_text(root_cause),
                "fix": redact_secret_text(fix),
                "verified": bool(verified),
                "timestamp": time.time(),
            }
        )
        self.save()

    def record_baseline(self, name: str, passed: int, failed: int, skipped: int, command: str) -> None:
        self._state["test_baselines"].append(
            {
                "name": name,
                "passed": int(passed),
                "failed": int(failed),
                "skipped": int(skipped),
                "command": command,
                "timestamp": time.time(),
            }
        )
        self.save()

    def set_blockers(self, blockers: List[Dict[str, Any]]) -> None:
        self._state["blockers"] = blockers
        self.save()

    def set_next_tasks(self, tasks: List[Dict[str, Any]]) -> None:
        self._state["next_tasks"] = tasks
        self.save()

    def record_metrics(self, metrics: Dict[str, Any]) -> None:
        self._state["metrics_history"].append({**metrics, "timestamp": time.time()})
        self.save()

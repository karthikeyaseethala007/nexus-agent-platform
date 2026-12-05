"""
Dedicated Production Maintenance Runner for Distributed Session Lease Recovery.

Runs as a separate process/service from LiveKit voice workers and ASGI control-plane,
authenticating strictly as `nexus_maintenance` with least-privilege DB access.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import time
from dataclasses import asdict, dataclass
from typing import Any, Callable, Dict, Optional

try:
    import psycopg
except ImportError:
    psycopg = None  # type: ignore

from src.core.db_config import (
    MaintenanceAuthorizationError,
    RuntimeDatabaseIdentityError,
    get_maintenance_db_url,
    redact_exception_message,
    verify_maintenance_identity,
)
from src.core.model_persistence import (
    PostgresModelRepository,
    SessionOwnershipError,
    _execute_reclaim_abandoned_reservations,
)
from src.core.observability import GLOBAL_METRICS

logger = logging.getLogger("nexus.maintenance_runner")


class MaintenanceRunnerModeError(RuntimeError):
    """Raised when MaintenanceRunner is invoked in application/test mode without explicit opt-in."""


@dataclass(frozen=True)
class MaintenanceRunnerConfig:
    maintenance_mode_enabled: bool = False
    interval_sec: float = 15.0
    grace_period_sec: float = 5.0
    batch_size: int = 100
    connect_timeout_sec: int = 5
    statement_timeout_ms: int = 5000
    max_retries: int = 2
    retry_base_delay_sec: float = 0.25
    shutdown_timeout_sec: float = 10.0
    worker_grace_sec: float = 10.0
    stale_execution_timeout_sec: float = 60.0
    operation_timeout_sec: float = 30.0
    reconcile_workers_enabled: bool = True
    recover_executions_enabled: bool = True
    actor_name: str = "session_reservation_reaper"

    def __post_init__(self) -> None:
        if self.interval_sec <= 0:
            raise ValueError("interval_sec must be strictly positive.")
        if self.grace_period_sec < 0:
            raise ValueError("grace_period_sec must be non-negative.")
        if self.batch_size <= 0:
            raise ValueError("batch_size must be strictly positive.")
        if self.connect_timeout_sec <= 0:
            raise ValueError("connect_timeout_sec must be strictly positive.")
        if self.statement_timeout_ms <= 0:
            raise ValueError("statement_timeout_ms must be strictly positive.")
        if self.max_retries < 0:
            raise ValueError("max_retries must be non-negative.")
        if self.retry_base_delay_sec < 0:
            raise ValueError("retry_base_delay_sec must be non-negative.")
        if self.worker_grace_sec < 0:
            raise ValueError("worker_grace_sec must be non-negative.")
        if self.stale_execution_timeout_sec <= 0:
            raise ValueError("stale_execution_timeout_sec must be strictly positive.")
        if self.operation_timeout_sec <= 0:
            raise ValueError("operation_timeout_sec must be strictly positive.")
        if not (self.actor_name or "").strip():
            raise ValueError("actor_name must be non-empty.")

    @classmethod
    def from_env(cls) -> "MaintenanceRunnerConfig":
        raw_enabled = os.getenv("NEXUS_MAINTENANCE_RUNNER", "false").strip().lower()
        raw_rw = os.getenv("NEXUS_MAINT_RECONCILE_WORKERS", "true").strip().lower()
        raw_re = os.getenv("NEXUS_MAINT_RECOVER_EXECUTIONS", "true").strip().lower()
        return cls(
            maintenance_mode_enabled=raw_enabled in ("1", "true", "yes"),
            interval_sec=float(os.getenv("NEXUS_MAINT_INTERVAL_SEC", "15.0")),
            grace_period_sec=float(os.getenv("NEXUS_MAINT_GRACE_PERIOD_SEC", "5.0")),
            batch_size=int(os.getenv("NEXUS_MAINT_BATCH_SIZE", "100")),
            connect_timeout_sec=int(os.getenv("NEXUS_MAINT_CONNECT_TIMEOUT_SEC", "5")),
            statement_timeout_ms=int(os.getenv("NEXUS_MAINT_STATEMENT_TIMEOUT_MS", "5000")),
            max_retries=int(os.getenv("NEXUS_MAINT_MAX_RETRIES", "2")),
            retry_base_delay_sec=float(os.getenv("NEXUS_MAINT_RETRY_DELAY_SEC", "0.25")),
            shutdown_timeout_sec=float(os.getenv("NEXUS_MAINT_SHUTDOWN_TIMEOUT_SEC", "10.0")),
            worker_grace_sec=float(os.getenv("NEXUS_MAINT_WORKER_GRACE_SEC", "10.0")),
            stale_execution_timeout_sec=float(os.getenv("NEXUS_MAINT_EXEC_TIMEOUT_SEC", "60.0")),
            operation_timeout_sec=float(os.getenv("NEXUS_MAINT_OP_TIMEOUT_SEC", "30.0")),
            reconcile_workers_enabled=raw_rw in ("1", "true", "yes"),
            recover_executions_enabled=raw_re in ("1", "true", "yes"),
            actor_name=os.getenv("NEXUS_MAINT_ACTOR", "session_reservation_reaper"),
        )


@dataclass
class MaintenanceMetrics:
    sweeps_started: int = 0
    sweeps_completed: int = 0
    sweeps_failed: int = 0
    sweeps_skipped_overlap: int = 0
    sweeps_skipped_contended: int = 0
    reservations_examined: int = 0
    reservations_reclaimed: int = 0
    reservations_skipped: int = 0
    reconciled_workers: int = 0
    recovered_sessions: int = 0
    recovered_tool_executions: int = 0
    last_sweep_duration_ms: float = 0.0
    db_failures: int = 0
    auth_failures: int = 0
    consecutive_failed_sweeps: int = 0
    last_successful_sweep_at: Optional[float] = None

    def snapshot(self) -> Dict[str, Any]:
        return asdict(self)


def _is_permanent_auth_or_schema_error(exc: Exception) -> bool:
    if isinstance(exc, (MaintenanceAuthorizationError, RuntimeDatabaseIdentityError, SessionOwnershipError)):
        return True
    if psycopg is not None:
        perm_types = tuple(
            t
            for t in (
                getattr(psycopg.errors, "InsufficientPrivilege", None),
                getattr(psycopg.errors, "UndefinedTable", None),
                getattr(psycopg.errors, "UndefinedColumn", None),
                getattr(psycopg.errors, "InvalidAuthorizationSpecification", None),
            )
            if t is not None
        )
        if perm_types and isinstance(exc, perm_types):
            return True
    return False


class MaintenanceRunner:
    """
    Isolated maintenance daemon for reclaiming abandoned RESERVED session ownership leases.
    Never uses application (nexus_app) or migration (nexus_admin) credentials.
    """

    def __init__(
        self,
        config: MaintenanceRunnerConfig,
        *,
        maintenance_db_url: Optional[str] = None,
        sweep_executor: Optional[Callable[[MaintenanceRunnerConfig], Dict[str, Any]]] = None,
        cleanup_reconciler: Optional[Callable[[MaintenanceRunnerConfig], Dict[str, Any]]] = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        if not config.maintenance_mode_enabled:
            raise MaintenanceRunnerModeError(
                "MaintenanceRunner refused to start: maintenance_mode_enabled=True "
                "(or NEXUS_MAINTENANCE_RUNNER=true) is required."
            )
        self.config = config
        self._maintenance_db_url = maintenance_db_url
        self._sweep_executor = sweep_executor
        self._cleanup_reconciler = cleanup_reconciler
        self._clock = clock
        self._wall_clock = wall_clock
        self.metrics = MaintenanceMetrics()
        self._sweep_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        self._fatal_error: Optional[Exception] = None
        self._process_state: str = "stopped"
        self._last_cycle_outcome: str = "none"
        self._last_failure_category: Optional[str] = None
        self._db_connected: Optional[bool] = None

    def _resolve_db_url(self) -> str:
        if self._maintenance_db_url:
            return self._maintenance_db_url
        url = get_maintenance_db_url(required=False)
        if url:
            return url
        alias = os.environ.get("NEXUS_MAINTENANCE_DATABASE_URL")
        if alias and alias.strip():
            from src.core.db_config import _validate_conninfo
            return _validate_conninfo(
                alias,
                env_var="NEXUS_MAINTENANCE_DATABASE_URL",
                error_cls=MaintenanceAuthorizationError,
            )
        raise MaintenanceAuthorizationError(
            "Maintenance database URL is not configured (NEXUS_DB_MAINTENANCE_URL or NEXUS_MAINTENANCE_DATABASE_URL)."
        )

    def validate_startup(self) -> None:
        """Validates configuration and maintenance DB URL before entering the scheduling loop."""
        if self._sweep_executor is None:
            self._resolve_db_url()

    def run_preflight(self) -> Dict[str, Any]:
        """
        Read-only environment, DB identity, and privilege preflight.
        Never falls back to app credentials, never modifies grants, and never prints secrets.
        """
        if psycopg is None:
            raise ImportError("psycopg is required for MaintenanceRunner preflight.")
        maint_uri = self._resolve_db_url()
        try:
            conn = psycopg.connect(
                maint_uri,
                connect_timeout=self.config.connect_timeout_sec,
                autocommit=True,
            )
        except Exception as exc:
            raise MaintenanceAuthorizationError(
                f"Maintenance preflight connection failed: {redact_exception_message(exc)}"
            ) from exc

        required_privs = (
            ("agent_session_ownership", "SELECT"),
            ("agent_session_ownership", "UPDATE"),
            ("runtime_workers", "SELECT"),
            ("runtime_workers", "UPDATE"),
            ("runtime_worker_audit_events", "SELECT"),
            ("runtime_worker_audit_events", "INSERT"),
            ("model_tool_executions", "SELECT"),
            ("model_tool_executions", "UPDATE"),
            ("nexus_maintenance_audit_log", "SELECT"),
            ("nexus_maintenance_audit_log", "INSERT"),
        )
        try:
            verify_maintenance_identity(conn)
            with conn.cursor() as cur:
                cur.execute("SELECT current_user, session_user;")
                r_row = cur.fetchone()
                c_user = r_row[0] if not isinstance(r_row, dict) else r_row["current_user"]
                s_user = r_row[1] if not isinstance(r_row, dict) else r_row["session_user"]
                if c_user != "nexus_maintenance" or s_user != "nexus_maintenance":
                    raise MaintenanceAuthorizationError(
                        f"Preflight failed: expected 'nexus_maintenance' role, got '{c_user}'."
                    )
                missing: list[str] = []
                for tbl, priv in required_privs:
                    cur.execute("SELECT has_table_privilege(current_user, %s, %s);", (tbl, priv))
                    p_row = cur.fetchone()
                    has_p = bool(p_row[0] if not isinstance(p_row, dict) else next(iter(p_row.values())))
                    if not has_p:
                        missing.append(f"{priv} ON {tbl}")
                if missing:
                    raise MaintenanceAuthorizationError(
                        f"Preflight failed: missing required maintenance privileges: {', '.join(missing)}."
                    )
        finally:
            conn.close()

        return {
            "status": "ok",
            "db_role": "nexus_maintenance",
            "privileges_verified": True,
            "kek_required": False,
            "reconcile_workers_enabled": self.config.reconcile_workers_enabled,
            "recover_executions_enabled": self.config.recover_executions_enabled,
        }

    def _default_sweep_executor(self, cfg: MaintenanceRunnerConfig) -> Dict[str, Any]:
        if psycopg is None:
            raise ImportError("psycopg is required for MaintenanceRunner.")
        maint_uri = self._resolve_db_url()
        try:
            conn = psycopg.connect(
                maint_uri,
                connect_timeout=cfg.connect_timeout_sec,
                autocommit=False,
            )
        except Exception as exc:
            raise MaintenanceAuthorizationError(
                f"Maintenance connection failed: {redact_exception_message(exc)}"
            ) if "password authentication failed" in str(exc).lower() else exc

        try:
            verify_maintenance_identity(conn)
            with conn.cursor() as role_cur:
                role_cur.execute("SELECT current_user, session_user;")
                r_row = role_cur.fetchone()
                c_user = r_row[0] if not isinstance(r_row, dict) else r_row["current_user"]
                s_user = r_row[1] if not isinstance(r_row, dict) else r_row["session_user"]
                if c_user != "nexus_maintenance" or s_user != "nexus_maintenance":
                    raise MaintenanceAuthorizationError(
                        f"Dedicated MaintenanceRunner requires 'nexus_maintenance' role, got '{c_user}'."
                    )
                role_cur.execute("SELECT pg_try_advisory_lock(hashtext('nexus:maintenance_runner:global')::bigint);")
                lock_row = role_cur.fetchone()
                got_lock = bool(lock_row[0] if not isinstance(lock_row, dict) else next(iter(lock_row.values())))
                if not got_lock:
                    conn.commit()
                    return {
                        "status": "skipped_contended",
                        "examined_count": 0,
                        "reclaimed_count": 0,
                        "skipped_count": 0,
                        "reconciled_workers_count": 0,
                        "recovered_sessions_count": 0,
                        "recovered_executions_count": 0,
                    }

            with conn.transaction():
                with conn.cursor() as cur:
                    res = _execute_reclaim_abandoned_reservations(
                        cur,
                        tenant_id=None,
                        grace_period_sec=cfg.grace_period_sec,
                        batch_size=cfg.batch_size,
                        statement_timeout_ms=cfg.statement_timeout_ms,
                        maintenance_actor=cfg.actor_name,
                    )
            conn.commit()

            # Invoke existing worker/session reconciliation & stale-execution recovery using nexus_maintenance only
            if cfg.reconcile_workers_enabled or cfg.recover_executions_enabled:
                maint_repo = PostgresModelRepository.for_maintenance_only(maint_uri)
                if cfg.reconcile_workers_enabled:
                    wk_res = maint_repo.reconcile_stale_workers_and_sessions(
                        worker_grace_sec=cfg.worker_grace_sec,
                        maintenance_actor=cfg.actor_name,
                    )
                    res["reconciled_workers"] = wk_res.get("reconciled_workers", [])
                    res["recovered_sessions"] = wk_res.get("reconciled_sessions", [])
                    res["reconciled_workers_count"] = len(res["reconciled_workers"])
                    res["recovered_sessions_count"] = len(res["recovered_sessions"])
                if cfg.recover_executions_enabled:
                    exec_res = maint_repo.recover_stale_executions(
                        stale_timeout_sec=cfg.stale_execution_timeout_sec,
                    )
                    res["recovered_executions"] = exec_res
                    res["recovered_executions_count"] = len(exec_res)
            return res
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(hashtext('nexus:maintenance_runner:global')::bigint);")
                    cur.execute("RESET ALL;")
                    conn.commit()
            except Exception:
                pass
            conn.close()

    def health_snapshot(self) -> Dict[str, Any]:
        """Reports maintenance-runner health distinctly from control-plane health."""
        if self._fatal_error is not None:
            status = "unhealthy"
            proc_state = "failed"
        else:
            proc_state = (
                "stopped"
                if self._process_state == "stopped"
                else ("shutting_down" if self._stop_event.is_set() else self._process_state)
            )
            if self.metrics.consecutive_failed_sweeps > 0:
                status = "degraded"
            elif self.metrics.last_successful_sweep_at is None:
                status = "starting"
            else:
                status = "healthy"
        return {
            "status": status,
            "disabled": not self.config.maintenance_mode_enabled,
            "process_state": proc_state,
            "current_cycle_state": "running" if self._sweep_lock.locked() else "idle",
            "last_cycle_outcome": self._last_cycle_outcome,
            "last_successful_cycle_at": self.metrics.last_successful_sweep_at,
            "last_successful_sweep_at": self.metrics.last_successful_sweep_at,
            "consecutive_failure_count": self.metrics.consecutive_failed_sweeps,
            "consecutive_failed_sweeps": self.metrics.consecutive_failed_sweeps,
            "last_failure_category": self._last_failure_category,
            "db_connected": self._db_connected,
            "metrics": self.metrics.snapshot(),
        }

    async def run_once(self) -> Dict[str, Any]:
        """Executes a single non-overlapping sweep with bounded retries on transient DB errors."""
        if self._fatal_error is not None:
            raise self._fatal_error
        if self._sweep_lock.locked():
            self.metrics.sweeps_skipped_overlap += 1
            GLOBAL_METRICS.maintenance_cycles_total.inc(outcome="skipped_overlap")
            logger.warning("Skipping overlapping maintenance sweep.")
            return {"status": "skipped_overlap"}

        async with self._sweep_lock:
            self.metrics.sweeps_started += 1
            start_t = self._clock()
            logger.info(
                "Maintenance sweep started (actor=%s grace_sec=%.2f batch_size=%d)",
                self.config.actor_name,
                self.config.grace_period_sec,
                self.config.batch_size,
            )
            executor = self._sweep_executor or self._default_sweep_executor
            last_exc: Optional[Exception] = None

            for attempt in range(self.config.max_retries + 1):
                try:
                    res = await asyncio.wait_for(
                        asyncio.to_thread(executor, self.config),
                        timeout=self.config.operation_timeout_sec,
                    )
                    duration_sec = max(0.0, self._clock() - start_t)
                    duration_ms = duration_sec * 1000.0
                    if res.get("status") == "skipped_contended":
                        self.metrics.sweeps_skipped_contended += 1
                        self.metrics.last_sweep_duration_ms = round(duration_ms, 2)
                        self._last_cycle_outcome = "skipped_contended"
                        self._db_connected = True
                        GLOBAL_METRICS.maintenance_cycles_total.inc(outcome="skipped_contended")
                        GLOBAL_METRICS.maintenance_cycle_duration_seconds.observe(duration_sec)
                        logger.info("Maintenance sweep skipped: another runner holds the global advisory lock.")
                        return res

                    examined = int(res.get("examined_count", 0))
                    reclaimed_count = int(res.get("reclaimed_count", len(res.get("reclaimed", []))))
                    skipped = int(res.get("skipped_count", 0))
                    rec_workers = int(res.get("reconciled_workers_count", len(res.get("reconciled_workers", []))))
                    rec_sessions = int(res.get("recovered_sessions_count", len(res.get("recovered_sessions", []))))
                    rec_execs = int(res.get("recovered_executions_count", len(res.get("recovered_executions", []))))

                    self.metrics.sweeps_completed += 1
                    self.metrics.reservations_examined += examined
                    self.metrics.reservations_reclaimed += reclaimed_count
                    self.metrics.reservations_skipped += skipped
                    self.metrics.reconciled_workers += rec_workers
                    self.metrics.recovered_sessions += rec_sessions
                    self.metrics.recovered_tool_executions += rec_execs
                    self.metrics.last_sweep_duration_ms = round(duration_ms, 2)
                    self.metrics.consecutive_failed_sweeps = 0
                    self.metrics.last_successful_sweep_at = self._wall_clock()
                    self._last_cycle_outcome = "completed"
                    self._last_failure_category = None
                    self._db_connected = True

                    GLOBAL_METRICS.maintenance_cycles_total.inc(outcome="completed")
                    GLOBAL_METRICS.maintenance_cycle_duration_seconds.observe(duration_sec)
                    if rec_workers:
                        GLOBAL_METRICS.maintenance_reconciled_workers_total.inc(rec_workers)
                    if rec_sessions:
                        GLOBAL_METRICS.maintenance_recovered_sessions_total.inc(rec_sessions)
                    if rec_execs:
                        GLOBAL_METRICS.maintenance_recovered_executions_total.inc(rec_execs)

                    logger.info(
                        "Maintenance sweep completed (examined=%d reclaimed=%d workers=%d sessions=%d executions=%d duration_ms=%.2f)",
                        examined,
                        reclaimed_count,
                        rec_workers,
                        rec_sessions,
                        rec_execs,
                        duration_ms,
                    )
                    if self._cleanup_reconciler is not None:
                        try:
                            cleanup_res = await asyncio.to_thread(self._cleanup_reconciler, self.config)
                            res["cleanup_recovery"] = cleanup_res
                        except Exception as cleanup_exc:
                            logger.warning(
                                "LiveKit cleanup reconciliation step failed (%s): %s",
                                type(cleanup_exc).__name__,
                                redact_exception_message(cleanup_exc),
                            )
                            res["cleanup_recovery"] = {"error": type(cleanup_exc).__name__}
                    return res
                except Exception as exc:
                    last_exc = exc
                    self._last_failure_category = type(exc).__name__
                    self._db_connected = False
                    if _is_permanent_auth_or_schema_error(exc):
                        self.metrics.auth_failures += 1
                        self.metrics.sweeps_failed += 1
                        self.metrics.consecutive_failed_sweeps += 1
                        self.metrics.last_sweep_duration_ms = round((self._clock() - start_t) * 1000.0, 2)
                        self._last_cycle_outcome = "failed"
                        GLOBAL_METRICS.maintenance_cycles_total.inc(outcome="failed")
                        self._fatal_error = exc
                        self._stop_event.set()
                        logger.error(
                            "Permanent maintenance authorization/schema failure; failing closed: %s",
                            redact_exception_message(exc),
                        )
                        raise

                    self.metrics.db_failures += 1
                    if attempt < self.config.max_retries and not self._stop_event.is_set():
                        delay = self.config.retry_base_delay_sec * (2 ** attempt)
                        logger.warning(
                            "Transient DB failure on sweep attempt %d/%d (%s); retrying in %.2fs",
                            attempt + 1,
                            self.config.max_retries + 1,
                            type(exc).__name__,
                            delay,
                        )
                        try:
                            await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                        except asyncio.TimeoutError:
                            pass
                        continue
                    break

            assert last_exc is not None
            self.metrics.sweeps_failed += 1
            self.metrics.consecutive_failed_sweeps += 1
            self.metrics.last_sweep_duration_ms = round((self._clock() - start_t) * 1000.0, 2)
            self._last_cycle_outcome = "failed"
            GLOBAL_METRICS.maintenance_cycles_total.inc(outcome="failed")
            logger.error(
                "Maintenance sweep failed after %d attempts (consecutive_failures=%d): %s",
                self.config.max_retries + 1,
                self.metrics.consecutive_failed_sweeps,
                redact_exception_message(last_exc),
            )
            raise last_exc

    def request_shutdown(self) -> None:
        self._stop_event.set()

    async def run_forever(self) -> None:
        """Runs periodic sweeps until SIGTERM/SIGINT or fatal authorization failure."""
        self.validate_startup()
        self._process_state = "running"
        loop = asyncio.get_running_loop()
        installed_signals = []
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, self.request_shutdown)
                installed_signals.append(sig)
            except (NotImplementedError, RuntimeError):
                pass

        try:
            while not self._stop_event.is_set():
                try:
                    await self.run_once()
                except Exception as exc:
                    if _is_permanent_auth_or_schema_error(exc):
                        raise
                if self._stop_event.is_set():
                    break
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self.config.interval_sec)
                except asyncio.TimeoutError:
                    continue
        finally:
            if self._fatal_error is None:
                self._process_state = "stopped"
            for sig in installed_signals:
                try:
                    loop.remove_signal_handler(sig)
                except Exception:
                    pass


def main(argv: Optional[list[str]] = None) -> int:
    """
    Process supervisor entry point for MaintenanceRunner.

    Supports `--preflight` for read-only configuration/role/privilege validation.
    Exit codes:
      0: Clean / graceful shutdown (or preflight passed).
      2: Disabled or invalid startup configuration (do not tight-loop restart).
      3: Fatal authorization, database identity, privilege, or schema failure.
    """
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    preflight_only = "--preflight" in args

    logging.basicConfig(
        level=os.getenv("NEXUS_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        cfg = MaintenanceRunnerConfig.from_env()
        runner = MaintenanceRunner(cfg)
        runner.validate_startup()
        if preflight_only:
            diag = runner.run_preflight()
            logger.info("Maintenance runner preflight passed (role=%s).", diag["db_role"])
            return 0
    except (MaintenanceRunnerModeError, ValueError, RuntimeDatabaseIdentityError) as exc:
        logger.error("Maintenance runner startup configuration error: %s", redact_exception_message(exc))
        return 2
    except MaintenanceAuthorizationError as exc:
        logger.error("Maintenance runner authorization configuration error: %s", redact_exception_message(exc))
        return 3

    try:
        asyncio.run(runner.run_forever())
        return 0
    except KeyboardInterrupt:
        return 0
    except (MaintenanceAuthorizationError, RuntimeDatabaseIdentityError) as exc:
        logger.error("Maintenance runner exited with fatal authorization error: %s", redact_exception_message(exc))
        return 3
    except Exception as exc:
        if _is_permanent_auth_or_schema_error(exc):
            logger.error("Maintenance runner exited with fatal permanent error: %s", redact_exception_message(exc))
            return 3
        logger.error("Maintenance runner exited unexpectedly (%s): %s", type(exc).__name__, redact_exception_message(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

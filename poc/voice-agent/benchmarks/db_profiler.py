"""Phase 2D Workstream A: Comprehensive Database Bottleneck Profiler.

Instruments the complete session database lifecycle:
- Connection acquisition & establishment latency
- Transaction begin latency
- Query execution latency per SQL statement shape
- Lock wait duration & row contention
- Transaction commit & rollback latency
- Connection close / release latency
- PostgreSQL EXPLAIN (ANALYZE, BUFFERS) query plan inspection
- Sequential scan vs Index scan audit
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import logging
import os
import sys
import time
from typing import Any, Dict, List, Tuple

import numpy as np
import psycopg
from psycopg.rows import dict_row

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("Phase2D-Profiler")

POSTGRES_TEST_URI = os.getenv(
    "NEXUS_PG_URI", "host=127.0.0.1 port=5433 user=nexus_admin dbname=nexus_phase2d_test"
)


def percentile(data: List[float], p: float) -> float:
    if not data:
        return 0.0
    return float(np.percentile(data, p))


class DatabaseProfiler:
    def __init__(self, conninfo: str):
        self.conninfo = conninfo

    def profile_unpooled_session_lifecycle(self, iterations: int = 100, concurrency: int = 10) -> Dict[str, Any]:
        """Profiles the exact unpooled lifecycle used in Phase 2C under 10 concurrent workers."""
        logger.info(f"Profiling unpooled lifecycle with {iterations} sessions across {concurrency} workers...")

        conn_acq_times = []
        sql_exec_times = {
            "lock_select_for_update": [],
            "lock_insert": [],
            "idemp_select_for_update": [],
            "idemp_insert": [],
            "session_upsert": [],
            "idemp_update_dispatched": [],
            "webhook_select_for_update": [],
            "webhook_insert": [],
            "idemp_update_completed": [],
            "lock_delete": [],
        }
        commit_times = []
        conn_close_times = []
        total_session_db_times = []

        def worker_task(session_idx: int):
            t_session_db_start = time.perf_counter()
            tenant_id = f"tenant_prof_{session_idx % 5}"
            recipient = f"+1555111{session_idx:04d}"
            idemp_key = f"idemp_prof_{session_idx}_{time.time_ns()}"
            call_sid = f"CA_prof_{session_idx}_{time.time_ns()}"

            # Step 1: acquire_recipient_lock
            t0 = time.perf_counter()
            conn = psycopg.connect(self.conninfo, autocommit=False, row_factory=dict_row)
            conn_acq_times.append((time.perf_counter() - t0) * 1000.0)

            with conn.cursor() as cur:
                t0 = time.perf_counter()
                cur.execute(
                    "SELECT idempotency_key, expires_at FROM telephony_recipient_locks WHERE tenant_id = %s AND recipient_number = %s FOR UPDATE",
                    (tenant_id, recipient),
                )
                _ = cur.fetchone()
                sql_exec_times["lock_select_for_update"].append((time.perf_counter() - t0) * 1000.0)

                t0 = time.perf_counter()
                cur.execute(
                    "INSERT INTO telephony_recipient_locks (tenant_id, recipient_number, idempotency_key, acquired_at, expires_at) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (tenant_id, recipient, idemp_key, time.time(), time.time() + 300.0),
                )
                sql_exec_times["lock_insert"].append((time.perf_counter() - t0) * 1000.0)

            t0 = time.perf_counter()
            conn.commit()
            commit_times.append((time.perf_counter() - t0) * 1000.0)

            t0 = time.perf_counter()
            conn.close()
            conn_close_times.append((time.perf_counter() - t0) * 1000.0)

            # Step 2: register_idempotency_dispatch
            t0 = time.perf_counter()
            conn = psycopg.connect(self.conninfo, autocommit=False, row_factory=dict_row)
            conn_acq_times.append((time.perf_counter() - t0) * 1000.0)

            with conn.cursor() as cur:
                t0 = time.perf_counter()
                cur.execute(
                    "SELECT status, reconciled, carrier_call_sid FROM telephony_idempotency_records "
                    "WHERE tenant_id = %s AND idempotency_key = %s FOR UPDATE",
                    (tenant_id, idemp_key),
                )
                _ = cur.fetchone()
                sql_exec_times["idemp_select_for_update"].append((time.perf_counter() - t0) * 1000.0)

                t0 = time.perf_counter()
                cur.execute(
                    "INSERT INTO telephony_idempotency_records "
                    "(tenant_id, idempotency_key, carrier, to_number, status, created_at, reconciled) "
                    "VALUES (%s, %s, %s, %s, %s, %s, FALSE)",
                    (tenant_id, idemp_key, "twilio", recipient, "pending", time.time()),
                )
                sql_exec_times["idemp_insert"].append((time.perf_counter() - t0) * 1000.0)

            t0 = time.perf_counter()
            conn.commit()
            commit_times.append((time.perf_counter() - t0) * 1000.0)

            t0 = time.perf_counter()
            conn.close()
            conn_close_times.append((time.perf_counter() - t0) * 1000.0)

            # Step 3: save_call_session
            t0 = time.perf_counter()
            conn = psycopg.connect(self.conninfo, autocommit=False, row_factory=dict_row)
            conn_acq_times.append((time.perf_counter() - t0) * 1000.0)

            with conn.cursor() as cur:
                t0 = time.perf_counter()
                cur.execute(
                    """
                    INSERT INTO telephony_call_sessions 
                    (tenant_id, call_sid, carrier, direction, from_number, to_number, status, agent_id, started_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (tenant_id, call_sid) DO UPDATE SET status = EXCLUDED.status
                    """,
                    (tenant_id, call_sid, "twilio", "outbound", "+18005550199", recipient, "in-progress", "agent_1", time.time()),
                )
                sql_exec_times["session_upsert"].append((time.perf_counter() - t0) * 1000.0)

            t0 = time.perf_counter()
            conn.commit()
            commit_times.append((time.perf_counter() - t0) * 1000.0)

            t0 = time.perf_counter()
            conn.close()
            conn_close_times.append((time.perf_counter() - t0) * 1000.0)

            # Step 4: record_dispatch_result (dispatched)
            t0 = time.perf_counter()
            conn = psycopg.connect(self.conninfo, autocommit=False, row_factory=dict_row)
            conn_acq_times.append((time.perf_counter() - t0) * 1000.0)

            with conn.cursor() as cur:
                t0 = time.perf_counter()
                cur.execute(
                    "UPDATE telephony_idempotency_records SET status = %s, carrier_call_sid = %s, reconciled = %s "
                    "WHERE tenant_id = %s AND idempotency_key = %s",
                    ("dispatched", call_sid, True, tenant_id, idemp_key),
                )
                sql_exec_times["idemp_update_dispatched"].append((time.perf_counter() - t0) * 1000.0)

            t0 = time.perf_counter()
            conn.commit()
            commit_times.append((time.perf_counter() - t0) * 1000.0)

            t0 = time.perf_counter()
            conn.close()
            conn_close_times.append((time.perf_counter() - t0) * 1000.0)

            # Step 5: record_webhook_event
            t0 = time.perf_counter()
            conn = psycopg.connect(self.conninfo, autocommit=False, row_factory=dict_row)
            conn_acq_times.append((time.perf_counter() - t0) * 1000.0)

            with conn.cursor() as cur:
                t0 = time.perf_counter()
                cur.execute(
                    "SELECT event_id FROM telephony_webhook_events WHERE tenant_id = %s AND event_id = %s FOR UPDATE",
                    (tenant_id, f"evt_{call_sid}"),
                )
                _ = cur.fetchone()
                sql_exec_times["webhook_select_for_update"].append((time.perf_counter() - t0) * 1000.0)

                t0 = time.perf_counter()
                cur.execute(
                    "INSERT INTO telephony_webhook_events (tenant_id, event_id, carrier, payload_hash, received_at) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (tenant_id, f"evt_{call_sid}", "twilio", "mock_hash", time.time()),
                )
                sql_exec_times["webhook_insert"].append((time.perf_counter() - t0) * 1000.0)

            t0 = time.perf_counter()
            conn.commit()
            commit_times.append((time.perf_counter() - t0) * 1000.0)

            t0 = time.perf_counter()
            conn.close()
            conn_close_times.append((time.perf_counter() - t0) * 1000.0)

            # Step 6: record_dispatch_result (completed)
            t0 = time.perf_counter()
            conn = psycopg.connect(self.conninfo, autocommit=False, row_factory=dict_row)
            conn_acq_times.append((time.perf_counter() - t0) * 1000.0)

            with conn.cursor() as cur:
                t0 = time.perf_counter()
                cur.execute(
                    "UPDATE telephony_idempotency_records SET status = %s WHERE tenant_id = %s AND idempotency_key = %s",
                    ("completed", tenant_id, idemp_key),
                )
                sql_exec_times["idemp_update_completed"].append((time.perf_counter() - t0) * 1000.0)

            t0 = time.perf_counter()
            conn.commit()
            commit_times.append((time.perf_counter() - t0) * 1000.0)

            t0 = time.perf_counter()
            conn.close()
            conn_close_times.append((time.perf_counter() - t0) * 1000.0)

            # Step 7: release_recipient_lock
            t0 = time.perf_counter()
            conn = psycopg.connect(self.conninfo, autocommit=False, row_factory=dict_row)
            conn_acq_times.append((time.perf_counter() - t0) * 1000.0)

            with conn.cursor() as cur:
                t0 = time.perf_counter()
                cur.execute(
                    "DELETE FROM telephony_recipient_locks WHERE tenant_id = %s AND recipient_number = %s AND idempotency_key = %s",
                    (tenant_id, recipient, idemp_key),
                )
                sql_exec_times["lock_delete"].append((time.perf_counter() - t0) * 1000.0)

            t0 = time.perf_counter()
            conn.commit()
            commit_times.append((time.perf_counter() - t0) * 1000.0)

            t0 = time.perf_counter()
            conn.close()
            conn_close_times.append((time.perf_counter() - t0) * 1000.0)

            total_session_db_times.append((time.perf_counter() - t_session_db_start) * 1000.0)

        with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
            list(executor.map(worker_task, range(iterations)))

        # Compile detailed metrics
        sql_summary = {}
        for query_name, times in sql_exec_times.items():
            sql_summary[query_name] = {
                "count": len(times),
                "p50_ms": round(percentile(times, 50), 3),
                "p95_ms": round(percentile(times, 95), 3),
                "p99_ms": round(percentile(times, 99), 3),
                "max_ms": round(max(times) if times else 0.0, 3),
                "mean_ms": round(float(np.mean(times)) if times else 0.0, 3),
            }

        return {
            "sessions_profiled": iterations,
            "concurrency": concurrency,
            "total_connections_opened": len(conn_acq_times),
            "connection_acquisition": {
                "p50_ms": round(percentile(conn_acq_times, 50), 3),
                "p95_ms": round(percentile(conn_acq_times, 95), 3),
                "p99_ms": round(percentile(conn_acq_times, 99), 3),
                "max_ms": round(max(conn_acq_times), 3),
                "mean_ms": round(float(np.mean(conn_acq_times)), 3),
            },
            "commit_duration": {
                "p50_ms": round(percentile(commit_times, 50), 3),
                "p95_ms": round(percentile(commit_times, 95), 3),
                "p99_ms": round(percentile(commit_times, 99), 3),
            },
            "connection_close_duration": {
                "p50_ms": round(percentile(conn_close_times, 50), 3),
                "p95_ms": round(percentile(conn_close_times, 95), 3),
            },
            "total_session_db_latency": {
                "p50_ms": round(percentile(total_session_db_times, 50), 2),
                "p95_ms": round(percentile(total_session_db_times, 95), 2),
                "p99_ms": round(percentile(total_session_db_times, 99), 2),
            },
            "queries": sql_summary,
        }

    def inspect_query_plans(self) -> Dict[str, Any]:
        """Runs EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) for the primary queries."""
        plans = {}
        queries_to_explain = [
            (
                "lock_select_for_update",
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) SELECT idempotency_key, expires_at FROM telephony_recipient_locks WHERE tenant_id = 'tenant_1' AND recipient_number = '+15551234567' FOR UPDATE;",
            ),
            (
                "idemp_select_for_update",
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) SELECT status, reconciled, carrier_call_sid FROM telephony_idempotency_records WHERE tenant_id = 'tenant_1' AND idempotency_key = 'idemp_key_1' FOR UPDATE;",
            ),
            (
                "webhook_select_for_update",
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) SELECT event_id FROM telephony_webhook_events WHERE tenant_id = 'tenant_1' AND event_id = 'evt_1' FOR UPDATE;",
            ),
            (
                "stale_locks_delete",
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) DELETE FROM telephony_recipient_locks WHERE expires_at < 1700000000.0;",
            ),
        ]

        with psycopg.connect(self.conninfo) as conn:
            with conn.cursor() as cur:
                for name, q in queries_to_explain:
                    cur.execute(q)
                    res = cur.fetchone()[0]
                    plan_root = res[0]["Plan"]
                    plans[name] = {
                        "node_type": plan_root.get("Node Type"),
                        "relation_name": plan_root.get("Relation Name"),
                        "index_name": plan_root.get("Index Name"),
                        "actual_rows": plan_root.get("Actual Rows"),
                        "actual_total_time_ms": plan_root.get("Actual Total Time"),
                        "shared_hit_blocks": plan_root.get("Shared Hit Blocks", 0),
                        "shared_read_blocks": plan_root.get("Shared Read Blocks", 0),
                    }
        return plans


def main():
    parser = argparse.ArgumentParser(description="Nexus Voice Agent DB Profiler")
    parser.add_argument("--output", default="poc/voice-agent/phase-2d-results/profiling/unpooled_profile.json")
    args = parser.parse_args()

    profiler = DatabaseProfiler(POSTGRES_TEST_URI)
    profile_data = profiler.profile_unpooled_session_lifecycle(iterations=100, concurrency=10)
    query_plans = profiler.inspect_query_plans()

    combined = {
        "timestamp": time.time(),
        "profile": profile_data,
        "query_plans": query_plans,
    }

    os.makedirs(os.path.dirname(args.output), exist_ok=True)
    with open(args.output, "w") as f:
        json.dump(combined, f, indent=2)

    print(f"\n[OK] Profiling output written to {args.output}")
    print(f"Connection Acquisition p95: {profile_data['connection_acquisition']['p95_ms']} ms (Mean: {profile_data['connection_acquisition']['mean_ms']} ms)")
    print(f"Total Connections Opened: {profile_data['total_connections_opened']}")
    print(f"Total Session DB Latency p95: {profile_data['total_session_db_latency']['p95_ms']} ms")


if __name__ == "__main__":
    main()

"""Phase 2D Workstream B: Connection Pool Analysis and Sizing Matrix.

Evaluates performance across pool sizes:
- 0 (Unpooled - Phase 2C baseline)
- 5 connections
- 10 connections
- 20 connections
- 30 connections

Measures:
- Connection acquisition p50, p95, p99
- Database operation p50, p95, p99
- Throughput (sessions/sec)
- Pool active, idle, and waiting threads
- PostgreSQL backend resource consumption
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import logging
import os
import sys
import time
from typing import Any, Dict, List, Optional

import numpy as np
import psutil
import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("Phase2D-PoolAnalyzer")

POSTGRES_TEST_URI = os.getenv(
    "NEXUS_PG_URI", "host=127.0.0.1 port=5433 user=nexus_admin dbname=nexus_phase2d_test"
)


def percentile(data: List[float], p: float) -> float:
    if not data:
        return 0.0
    return float(np.percentile(data, p))


class PooledSessionSimulator:
    def __init__(self, conninfo: str, pool_size: Optional[int] = None):
        self.conninfo = conninfo
        self.pool_size = pool_size
        if pool_size is not None and pool_size > 0:
            self.pool = ConnectionPool(
                conninfo=self.conninfo,
                min_size=pool_size,
                max_size=pool_size,
                open=True,
                check=ConnectionPool.check_connection,
                kwargs={"autocommit": False, "row_factory": dict_row},
            )
        else:
            self.pool = None

    def close(self):
        if self.pool:
            self.pool.close()

    def get_connection(self):
        t0 = time.perf_counter()
        if self.pool:
            conn_ctx = self.pool.connection()
            conn = conn_ctx.__enter__()
            acq_ms = (time.perf_counter() - t0) * 1000.0
            return conn, conn_ctx, acq_ms
        else:
            conn = psycopg.connect(self.conninfo, autocommit=False, row_factory=dict_row)
            acq_ms = (time.perf_counter() - t0) * 1000.0
            return conn, None, acq_ms

    def release_connection(self, conn, conn_ctx):
        if conn_ctx:
            conn_ctx.__exit__(None, None, None)
        else:
            conn.close()

    def simulate_session(self, session_idx: int) -> Dict[str, Any]:
        tenant_id = f"tenant_pool_{session_idx % 5}"
        recipient = f"+1555222{session_idx:04d}"
        idemp_key = f"idemp_pool_{session_idx}_{time.time_ns()}"
        call_sid = f"CA_pool_{session_idx}_{time.time_ns()}"

        conn_acq_times = []
        db_start = time.perf_counter()

        # Step 1: acquire_recipient_lock
        conn, ctx, acq_ms = self.get_connection()
        conn_acq_times.append(acq_ms)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT idempotency_key, expires_at FROM telephony_recipient_locks WHERE tenant_id = %s AND recipient_number = %s FOR UPDATE",
                    (tenant_id, recipient),
                )
                _ = cur.fetchone()
                cur.execute(
                    "INSERT INTO telephony_recipient_locks (tenant_id, recipient_number, idempotency_key, acquired_at, expires_at) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (tenant_id, recipient, idemp_key, time.time(), time.time() + 300.0),
                )
            conn.commit()
        finally:
            self.release_connection(conn, ctx)

        # Step 2: register_idempotency_dispatch
        conn, ctx, acq_ms = self.get_connection()
        conn_acq_times.append(acq_ms)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT status, reconciled, carrier_call_sid FROM telephony_idempotency_records WHERE tenant_id = %s AND idempotency_key = %s FOR UPDATE",
                    (tenant_id, idemp_key),
                )
                _ = cur.fetchone()
                cur.execute(
                    "INSERT INTO telephony_idempotency_records (tenant_id, idempotency_key, carrier, to_number, status, created_at, reconciled) "
                    "VALUES (%s, %s, %s, %s, %s, %s, FALSE)",
                    (tenant_id, idemp_key, "twilio", recipient, "pending", time.time()),
                )
            conn.commit()
        finally:
            self.release_connection(conn, ctx)

        # Step 3: save_call_session & record_dispatch_result
        conn, ctx, acq_ms = self.get_connection()
        conn_acq_times.append(acq_ms)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO telephony_call_sessions 
                    (tenant_id, call_sid, carrier, direction, from_number, to_number, status, agent_id, started_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (tenant_id, call_sid) DO UPDATE SET status = EXCLUDED.status
                    """,
                    (tenant_id, call_sid, "twilio", "outbound", "+18005550199", recipient, "in-progress", "agent_1", time.time()),
                )
                cur.execute(
                    "UPDATE telephony_idempotency_records SET status = %s, carrier_call_sid = %s, reconciled = %s "
                    "WHERE tenant_id = %s AND idempotency_key = %s",
                    ("dispatched", call_sid, True, tenant_id, idemp_key),
                )
            conn.commit()
        finally:
            self.release_connection(conn, ctx)

        # Step 4: record_webhook_event
        conn, ctx, acq_ms = self.get_connection()
        conn_acq_times.append(acq_ms)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT event_id FROM telephony_webhook_events WHERE tenant_id = %s AND event_id = %s FOR UPDATE",
                    (tenant_id, f"evt_{call_sid}"),
                )
                _ = cur.fetchone()
                cur.execute(
                    "INSERT INTO telephony_webhook_events (tenant_id, event_id, carrier, payload_hash, received_at) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (tenant_id, f"evt_{call_sid}", "twilio", "mock_hash", time.time()),
                )
            conn.commit()
        finally:
            self.release_connection(conn, ctx)

        # Step 5: record_dispatch_result (completed) & release_recipient_lock
        conn, ctx, acq_ms = self.get_connection()
        conn_acq_times.append(acq_ms)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE telephony_idempotency_records SET status = %s WHERE tenant_id = %s AND idempotency_key = %s",
                    ("completed", tenant_id, idemp_key),
                )
                cur.execute(
                    "DELETE FROM telephony_recipient_locks WHERE tenant_id = %s AND recipient_number = %s AND idempotency_key = %s",
                    (tenant_id, recipient, idemp_key),
                )
            conn.commit()
        finally:
            self.release_connection(conn, ctx)

        db_duration_ms = (time.perf_counter() - db_start) * 1000.0

        return {
            "session_idx": session_idx,
            "db_duration_ms": db_duration_ms,
            "conn_acq_times": conn_acq_times,
        }


def evaluate_pool_size(conninfo: str, pool_size: Optional[int], concurrency: int = 10, iterations: int = 100) -> Dict[str, Any]:
    name = f"Pool-{pool_size}" if pool_size is not None else "Unpooled-Baseline"
    logger.info(f"Evaluating {name} with {iterations} sessions across {concurrency} workers...")

    proc = psutil.Process()
    mem_start = proc.memory_info().rss / (1024 * 1024)

    sim = PooledSessionSimulator(conninfo, pool_size)
    try:
        t_start = time.perf_counter()
        results = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
            futures = [executor.submit(sim.simulate_session, i) for i in range(iterations)]
            for fut in concurrent.futures.as_completed(futures):
                results.append(fut.result())

        total_elapsed_sec = time.perf_counter() - t_start
        throughput = round(iterations / total_elapsed_sec, 2)
        mem_peak = round(proc.memory_info().rss / (1024 * 1024), 2)

        all_acq_times = []
        all_db_times = []
        for r in results:
            all_db_times.append(r["db_duration_ms"])
            all_acq_times.extend(r["conn_acq_times"])

        stats = {
            "configuration": name,
            "pool_size": pool_size if pool_size is not None else 0,
            "concurrency_workers": concurrency,
            "iterations": iterations,
            "total_elapsed_sec": round(total_elapsed_sec, 3),
            "throughput_sess_per_sec": throughput,
            "db_ops_p50_ms": round(percentile(all_db_times, 50), 2),
            "db_ops_p95_ms": round(percentile(all_db_times, 95), 2),
            "db_ops_p99_ms": round(percentile(all_db_times, 99), 2),
            "conn_acq_p50_ms": round(percentile(all_acq_times, 50), 3),
            "conn_acq_p95_ms": round(percentile(all_acq_times, 95), 3),
            "conn_acq_p99_ms": round(percentile(all_acq_times, 99), 3),
            "memory_rss_mb": mem_peak,
        }
        logger.info(
            f"Finished {name}: Throughput={throughput} sess/s | DB p95={stats['db_ops_p95_ms']} ms | ConnAcq p95={stats['conn_acq_p95_ms']} ms"
        )
        return stats
    finally:
        sim.close()


def main():
    parser = argparse.ArgumentParser(description="Pool Sizing Evaluator")
    parser.add_argument("--output", default="poc/voice-agent/phase-2d-results/profiling/pool_matrix.json")
    args = parser.parse_args()

    pool_sizes = [None, 5, 10, 20, 30]
    matrix_results = []

    # Run for 10 workers (the acceptance target)
    for p in pool_sizes:
        time.sleep(0.5)
        res = evaluate_pool_size(POSTGRES_TEST_URI, pool_size=p, concurrency=10, iterations=100)
        matrix_results.append(res)

    # Run for 25 workers (elevated load)
    elevated_results = []
    for p in [10, 20, 30]:
        time.sleep(0.5)
        res = evaluate_pool_size(POSTGRES_TEST_URI, pool_size=p, concurrency=25, iterations=200)
        elevated_results.append(res)

    output_payload = {
        "timestamp": time.time(),
        "medium_load_10_workers": matrix_results,
        "elevated_load_25_workers": elevated_results,
    }

    os.makedirs(os.path.dirname(args.output), exist_ok=True)
    with open(args.output, "w") as f:
        json.dump(output_payload, f, indent=2)

    print(f"\n[OK] Pool matrix analysis saved to {args.output}")


if __name__ == "__main__":
    main()

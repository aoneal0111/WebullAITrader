"""Hard-capped real Warrior sidecar startup/STOP in a SYNTHETIC temporary DB.

Runs the existing real sidecar.start('PAPER') / sidecar.stop() benchmark,
NOT the Atlas GUI, Webull account, operational SQLite, or broker. The worker
creates its own temporary database; the parent watches memory and elapsed
time and kills the worker if either configured ceiling is breached.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time

from tools.atlas_pr161_windows_worker_tree import WorkerProcessTree


WORKER_MODULE = "tools.atlas_pr161_synthetic_startup_benchmark"
REQUIRED_MARKERS = (
    "STARTUP_SECONDS=", "STOP_SECONDS=", "RESTORED_BARS=120",
    "BENCH_CLEANUP=PASS", "BENCH_STATUS=PASS",
)


def worker_command(diagnostics: int, mixed_records: int) -> list[str]:
    return [
        sys.executable, "-m", WORKER_MODULE,
        "--diagnostics", str(diagnostics),
        "--mixed-records", str(mixed_records),
        "--payload-bytes", "512",
    ]


def validate_limits(
    diagnostics: int, mixed_records: int, rss_limit_mib: int,
    watchdog_seconds: int,
) -> None:
    if not 1 <= diagnostics <= 250000:
        raise ValueError("INVALID_DIAGNOSTIC_COUNT")
    if not 0 <= mixed_records <= 200000:
        raise ValueError("INVALID_MIXED_COUNT")
    if not 256 <= rss_limit_mib <= 2048:
        raise ValueError("INVALID_RSS_LIMIT")
    if not 10 <= watchdog_seconds <= 300:
        raise ValueError("INVALID_WATCHDOG")


def run(
    *, diagnostics: int = 120000, mixed_records: int = 80000,
    rss_limit_mib: int = 768, watchdog_seconds: int = 180,
) -> dict:
    validate_limits(
        diagnostics, mixed_records, rss_limit_mib, watchdog_seconds,
    )
    child = subprocess.Popen(
        worker_command(diagnostics, mixed_records),
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True,
    )
    started = time.monotonic()
    monitor = WorkerProcessTree(child.pid)
    peak = 0
    observed = False
    reason = None
    try:
        while child.poll() is None:
            if time.monotonic() - started > watchdog_seconds:
                reason = "WATCHDOG_LIMIT"
                monitor.terminate(child)
                break
            try:
                rss, _ = monitor.snapshot()
            except (RuntimeError, OSError):
                # The process may have exited between poll and snapshot;
                # otherwise fail closed rather than trusting partial RSS.
                if child.poll() is None:
                    reason = "RSS_UNAVAILABLE"
                    monitor.terminate(child)
                break
            observed = True
            peak = max(peak, rss)
            if rss > rss_limit_mib * 1048576:
                reason = "RSS_LIMIT"
                monitor.terminate(child)
                break
            time.sleep(0.05)
        stdout, stderr = child.communicate(timeout=5)
    except BaseException:
        monitor.terminate(child)
        raise

    metrics = {}
    for line in stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep and key in {
            "STARTUP_SECONDS", "STOP_SECONDS", "BENCH_DB_BYTES",
            "RECOVERY_RECORDS_MATERIALIZED", "RSS_PEAK_DELTA_BYTES",
            "RESTORED_BARS", "BENCH_CLEANUP", "BENCH_STATUS",
        }:
            metrics[key] = value

    worker_peak_delta = None
    try:
        worker_peak_delta = int(metrics["RSS_PEAK_DELTA_BYTES"])
    except (KeyError, ValueError):
        pass
    # The worker measures its own Python process. On Windows, the venv
    # executable can be a redirecting launcher, so the parent may sample a
    # tiny launcher while missing the real worker. Never call such a run a
    # successful memory-bound test.
    memory_consistent = (
        worker_peak_delta is not None
        and worker_peak_delta >= 0
        and peak >= worker_peak_delta
    )

    valid = (
        memory_consistent and
        child.returncode == 0 and observed and reason is None
        and all(marker in stdout.splitlines()
                if marker.endswith("PASS") or marker.endswith("120")
                else any(line.startswith(marker) for line in stdout.splitlines())
                for marker in REQUIRED_MARKERS)
    )
    return {
        "status": "PASS" if valid else "BLOCKED",
        "block_reason": reason or (
            "RSS_MONITOR_MISMATCH" if not memory_consistent
            else "WORKER_FAILED_OR_INCOMPLETE" if not valid else None
        ),
        "worker_exit": child.returncode,
        "worker_error_present": bool(stderr),
        "diagnostics": diagnostics,
        "mixed_records": mixed_records,
        "elapsed_seconds": round(time.monotonic() - started, 2),
        "observed_peak_rss_mib": round(peak / 1048576, 2),
        "peak_process_count": monitor.peak_process_count,
        "tracked_process_count": len(monitor.seen),
        "worker_reported_peak_delta_mib": (
            round(worker_peak_delta / 1048576, 2)
            if worker_peak_delta is not None else None
        ),
        "parent_monitor_covers_worker": memory_consistent,
        "metrics": metrics,
        "real_warrior_sidecar_start_stop": True,
        "full_atlas_gui_startup": False,
        "operational_database_opened": False,
        "broker_connected": False,
        "trading_entries_authorized": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--diagnostics", type=int, default=120000)
    parser.add_argument("--mixed-records", type=int, default=80000)
    parser.add_argument("--rss-limit-mib", type=int, default=768)
    parser.add_argument("--watchdog-seconds", type=int, default=180)
    args = parser.parse_args()
    report = run(
        diagnostics=args.diagnostics, mixed_records=args.mixed_records,
        rss_limit_mib=args.rss_limit_mib,
        watchdog_seconds=args.watchdog_seconds,
    )
    print(json.dumps(report, indent=2, sort_keys=True), flush=True)
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())

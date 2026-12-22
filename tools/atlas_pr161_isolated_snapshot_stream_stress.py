"""PR161: isolated bounded SQLite streaming load trial on OFFLINE snapshot only.

This is not a full Atlas startup or broker reconciliation. The child reads
production-shaped recovery SQL, including payload JSON bytes but does not
construct the Atlas runtime. The parent kills it on time or memory pressure.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from tools.atlas_pr161_snapshot_bounded_performance import (
    _QUERIES, validated_snapshot_path,
)

CHILD_MODULE = "tools.atlas_pr161_isolated_snapshot_stream_stress"


def child_command(database: Path, *, seconds: float, max_rows: int) -> list[str]:
    """Use the importable module name, never the runtime __main__ name."""
    return [
        sys.executable, "-m", CHILD_MODULE, "--child",
        "--database", str(database), "--seconds", str(seconds),
        "--max-rows", str(max_rows),
    ]


def process_rss_bytes(pid: int) -> int | None:
    """Return child process RSS on Windows without requiring psutil."""
    if os.name == "nt":
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
        kernel.CloseHandle.restype = wintypes.BOOL
        psapi.GetProcessMemoryInfo.argtypes = (
            ctypes.c_void_p, ctypes.POINTER(Counters), wintypes.DWORD,
        )
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x0400 | 0x0010, False, pid)
        if not handle:
            return None
        try:
            record = Counters()
            record.cb = ctypes.sizeof(record)
            if not psapi.GetProcessMemoryInfo(
                handle, ctypes.byref(record), record.cb,
            ):
                return None
            return int(record.WorkingSetSize)
        finally:
            kernel.CloseHandle(handle)
    try:
        import psutil
        return int(psutil.Process(pid).memory_info().rss)
    except (ImportError, OSError, Exception):
        return None


def stream_one(
    connection: sqlite3.Connection, kind: str, *,
    seconds: float, max_rows: int,
) -> dict:
    start = time.perf_counter()
    deadline = start + seconds
    count = 0
    byte_total = 0
    reason = "ROW_LIMIT"
    connection.set_progress_handler(
        lambda: int(time.perf_counter() >= deadline), 1000,
    )
    try:
        try:
            cursor = connection.execute(_QUERIES[kind])
            while count < max_rows:
                if time.perf_counter() >= deadline:
                    reason = "TIME_LIMIT"
                    break
                row = cursor.fetchone()
                if row is None:
                    reason = "END_OF_MATCHING_STREAM"
                    break
                count += 1
                byte_total += len(row[4].encode("utf-8"))
        except sqlite3.OperationalError:
            if time.perf_counter() >= deadline:
                reason = "TIME_LIMIT"
            else:
                raise RuntimeError("SNAPSHOT_QUERY_FAILED") from None
        finally:
            if "cursor" in locals():
                cursor.close()
    finally:
        connection.set_progress_handler(None, 0)
    return {
        "stream": kind, "rows": count, "payload_bytes": byte_total,
        "seconds": round(time.perf_counter() - start, 4),
        "end_reason": reason, "full_stream_completed": reason == "END_OF_MATCHING_STREAM",
    }


def run_child(database: Path, *, seconds: float, max_rows: int) -> int:
    connection = sqlite3.connect(
        database.as_uri() + "?mode=ro", uri=True, timeout=2,
    )
    try:
        connection.execute("PRAGMA query_only=ON")
        for kind in ("bar", "runtime", "shadow"):
            outcome = stream_one(
                connection, kind, seconds=seconds, max_rows=max_rows,
            )
            print(json.dumps(outcome, sort_keys=True), flush=True)
    finally:
        connection.close()
    print("CHILD_READ_ONLY_STREAM_COMPLETE", flush=True)
    return 0


def run_parent(
    database: Path, *, seconds: float = 15, max_rows: int = 250000,
    rss_limit_mib: int = 512, watchdog_seconds: float = 60,
) -> dict:
    if not 1 <= seconds <= 30:
        raise ValueError("INVALID_STREAM_DEADLINE")
    if not 1 <= max_rows <= 2000000:
        raise ValueError("INVALID_STREAM_ROW_LIMIT")
    if not 128 <= rss_limit_mib <= 2048:
        raise ValueError("INVALID_RSS_LIMIT")
    if not 5 <= watchdog_seconds <= 120:
        raise ValueError("INVALID_WATCHDOG_DEADLINE")
    cmd = child_command(database, seconds=seconds, max_rows=max_rows)
    # Child handles ONLY read-only offline snapshot queries.
    child = subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    started = time.monotonic()
    highest = 0
    stopped_for = None
    memory_observed = False
    try:
        while child.poll() is None:
            if time.monotonic() - started >= watchdog_seconds:
                stopped_for = "WATCHDOG_DEADLINE"
                child.kill()
                break
            rss = process_rss_bytes(child.pid)
            if rss is None:
                stopped_for = "RSS_MONITOR_UNAVAILABLE"
                child.kill()
                break
            if rss is not None:
                memory_observed = True
                highest = max(highest, rss)
                if rss > rss_limit_mib * 1024 * 1024:
                    stopped_for = "RSS_LIMIT"
                    child.kill()
                    break
            time.sleep(0.05)
        stdout, stderr = child.communicate(timeout=5)
    except BaseException:
        if child.poll() is None:
            child.kill()
        child.communicate()
        raise
    # No SQL values, payloads or paths are emitted by the child.
    result = {
        "status": (
            "PASS" if child.returncode == 0 and stopped_for is None
            else "BLOCKED"
        ),
        "child_exit": child.returncode,
        "stop_reason": stopped_for,
        "memory_observed": memory_observed,
        "peak_observed_rss_mib": round(highest / 1048576, 2),
        "elapsed_seconds": round(time.monotonic() - started, 2),
        "streams": [parsed for line in stdout.splitlines()
                    if line.startswith("{")
                    for parsed in (json.loads(line),)
                    if isinstance(parsed, dict) and "stream" in parsed],
        "child_completed": "CHILD_READ_ONLY_STREAM_COMPLETE" in stdout,
        "child_error_class": "ChildProcessFailed" if child.returncode else None,
        "full_atlas_startup_verified": False,
        "broker_contacted": False,
    }
    if not memory_observed:
        result["status"] = "BLOCKED"
        result["stop_reason"] = "RSS_MONITOR_UNAVAILABLE"
    if stderr:
        result["child_stderr_present"] = True
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--seconds", type=float, default=15)
    parser.add_argument("--max-rows", type=int, default=250000)
    parser.add_argument("--rss-limit-mib", type=int, default=512)
    parser.add_argument("--watchdog-seconds", type=float, default=60)
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    database = validated_snapshot_path(args.database)
    if args.child:
        return run_child(database, seconds=args.seconds, max_rows=args.max_rows)
    result = run_parent(
        database, seconds=args.seconds, max_rows=args.max_rows,
        rss_limit_mib=args.rss_limit_mib,
        watchdog_seconds=args.watchdog_seconds,
    )
    print(json.dumps(result, sort_keys=True, indent=2), flush=True)
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())

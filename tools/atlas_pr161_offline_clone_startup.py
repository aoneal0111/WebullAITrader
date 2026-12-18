"""Guarded actual Warrior startup on a disposable copy of an OFFLINE snapshot.

This deliberately does NOT start the full Atlas GUI. It calls the real
WarriorDesktopSidecar.start('PAPER') and stop() against an isolated clone.
No broker, order API, market feed, or original operational DB is accessed.

The offline source is never opened via sqlite; copy stable offline DB and WAL
to a new temporary directory. The child is bounded by a Windows process-tree
RSS watchdog and deadline. All output avoids credentials and file paths.
"""
from __future__ import annotations

import argparse
import gc
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

from tools.atlas_pr161_windows_worker_tree import WorkerProcessTree

CLONE_FILE = "forward_capture.sqlite3"
WORKER_MODULE = "tools.atlas_pr161_offline_clone_startup"
MAX_SECONDS = 300
MAX_RSS_MIB = 2048


def validate_paths(snapshot: Path, original: Path) -> tuple[Path, Path]:
    original = original.resolve(strict=True)
    snapshot = snapshot.resolve(strict=True)
    if original == snapshot or original.parent == snapshot.parent:
        raise ValueError("ORIGINAL_AND_SNAPSHOT_MUST_DIFFER")
    if original.name != CLONE_FILE or snapshot.name != CLONE_FILE:
        raise ValueError("EXPECTED_CAPTURE_FILENAME")
    if not snapshot.parent.name.startswith("pr161-offline-snapshot-"):
        raise ValueError("EXPLICIT_PR161_OFFLINE_SNAPSHOT_REQUIRED")
    if not snapshot.is_file() or not original.is_file():
        raise ValueError("CAPTURE_SOURCE_NOT_FOUND")
    if snapshot.is_symlink() or original.is_symlink():
        raise ValueError("SYMLINK_SOURCE_REFUSED")
    return snapshot, original


def copy_snapshot(snapshot: Path, clone: Path) -> None:
    if clone.exists():
        raise RuntimeError("CLONE_ALREADY_EXISTS")
    before = {}
    for suffix in ("", "-wal"):
        src = Path(str(snapshot) + suffix)
        before[suffix] = (src.stat().st_size, src.stat().st_mtime_ns) if src.is_file() else None
    clone.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(snapshot, clone)
    if before["-wal"] is not None:
        shutil.copy2(Path(str(snapshot) + "-wal"), Path(str(clone) + "-wal"))
    after = {}
    for suffix in ("", "-wal"):
        src = Path(str(snapshot) + suffix)
        after[suffix] = (src.stat().st_size, src.stat().st_mtime_ns) if src.is_file() else None
    if before != after or clone.stat().st_size != before[""][0]:
        raise RuntimeError("SOURCE_CHANGED_DURING_COPY")


def run_worker(clone: Path) -> int:
    from app.strategies.warrior_momentum.desktop_sidecar import WarriorDesktopSidecar
    if (not clone.is_file() or clone.name != CLONE_FILE
            or not clone.parent.name.startswith("atlas-pr161-offline-clone-")
            or clone.is_symlink()):
        raise RuntimeError("DISPOSABLE_CLONE_PATH_REQUIRED")
    sidecar = WarriorDesktopSidecar(
        enabled=True,
        storage_path=clone,
        environment="PAPER",
        paper_entry_submitter=None,
        paper_exit_submitter=None,
        paper_entry_canceller=None,
        paper_entry_replacer=None,
        paper_entry_rearmer=None,
        order_flow_client=None,
    )
    start_ok = False
    stop_ok = False
    began = time.monotonic()
    try:
        try:
            sidecar.start("PAPER")
            start_ok = True
            print("REAL_SNAPSHOT_STARTUP_SECONDS=" + str(round(time.monotonic()-began, 3)), flush=True)
            print("REAL_SNAPSHOT_START_STATUS=PASS", flush=True)
        except Exception as error:
            print("REAL_SNAPSHOT_START_STATUS=FAILED", flush=True)
            print("REAL_SNAPSHOT_START_ERROR_CLASS=" + type(error).__name__, flush=True)
        finally:
            stop_began = time.monotonic()
            try:
                sidecar.stop()
                stop_ok = True
                print("REAL_SNAPSHOT_STOP_STATUS=PASS", flush=True)
            except Exception as error:
                print("REAL_SNAPSHOT_STOP_STATUS=FAILED", flush=True)
                print("REAL_SNAPSHOT_STOP_ERROR_CLASS=" + type(error).__name__, flush=True)
                # A failed STOP leaves authoritative report ownership in place.
                # A repeated STOP can drain that SAME worker; request_refresh()
                # refuses new generations after close() has set _stopping.
                # This is diagnostic only: a recovered retry is NOT a clean
                # first-attempt STOP and must remain a blocked release gate.
                if type(error).__name__ == "ReportWorkerShutdownPending":
                    retry_started = time.monotonic()
                    try:
                        sidecar.stop()
                    except Exception as retry_error:
                        print("REAL_SNAPSHOT_STOP_RETRY_STATUS=FAILED", flush=True)
                        print("REAL_SNAPSHOT_STOP_RETRY_ERROR_CLASS="
                              + type(retry_error).__name__, flush=True)
                    else:
                        print("REAL_SNAPSHOT_STOP_RETRY_STATUS=PASS", flush=True)
                    finally:
                        print("REAL_SNAPSHOT_STOP_RETRY_SECONDS="
                              + str(round(time.monotonic()-retry_started, 3)),
                              flush=True)
                report_worker = getattr(sidecar, "_report_worker", None)
                if report_worker is not None:
                    try:
                        report_metrics = report_worker.metrics()
                        # Fixed field names and primitive metrics only; never
                        # account data, SQLite payloads or error messages.
                        for key in (
                            "busy", "pending", "stopped", "requests",
                            "completed", "failures", "latest_generation",
                            "completed_generation", "build_count",
                            "last_build_duration_milliseconds",
                            "last_records_materialized",
                        ):
                            value = getattr(report_metrics, key)
                            if isinstance(value, (bool, int)):
                                print("REAL_SNAPSHOT_REPORT_" + key.upper()
                                      + "=" + str(value), flush=True)
                    except Exception:
                        print("REAL_SNAPSHOT_REPORT_METRICS=UNAVAILABLE", flush=True)
                # A stable enum from the sidecar, never exception text or SQLite.
                health = getattr(sidecar, "_health", None)
                value = getattr(health, "value", None)
                if isinstance(value, str) and value in (
                    "DISABLED", "STOPPED", "RUNNING", "STARTING", "DEGRADED",
                ):
                    print("REAL_SNAPSHOT_STOP_HEALTH=" + value, flush=True)
            finally:
                print("REAL_SNAPSHOT_STOP_SECONDS=" + str(round(time.monotonic()-stop_began, 3)), flush=True)
    finally:
        del sidecar
        gc.collect()
    return 0 if start_ok and stop_ok else 1


def run_parent(snapshot: Path, original: Path, rss_limit_mib: int,
               watchdog_seconds: int) -> dict:
    if not 256 <= rss_limit_mib <= MAX_RSS_MIB:
        raise ValueError("INVALID_RSS_LIMIT")
    if not 15 <= watchdog_seconds <= MAX_SECONDS:
        raise ValueError("INVALID_WATCHDOG")
    snapshot, original = validate_paths(snapshot, original)
    source_size_before = original.stat().st_size
    started = time.monotonic()
    outcome = {
        "status": "BLOCKED",
        "original_db_opened": False,
        "original_db_modified_by_test": False,
        "broker_connected": False,
        "full_gui_started": False,
        "trading_entries_authorized": False,
        "clone_deleted": False,
        "rss_limit_mib": rss_limit_mib,
        "watchdog_seconds": watchdog_seconds,
    }
    # Native TemporaryDirectory owns all copied data, including child WAL.
    with tempfile.TemporaryDirectory(prefix="atlas-pr161-offline-clone-") as folder:
        clone = Path(folder) / CLONE_FILE
        copy_snapshot(snapshot, clone)
        outcome["clone_bytes"] = clone.stat().st_size
        # Strip inherited connector credentials from isolated worker.
        env = {
            key: value for key, value in os.environ.items()
            if not (key.startswith("WEBULL_") or "API_KEY" in key
                    or "SECRET" in key or "TOKEN" in key)
        }
        env.update({
            "WEBULL_TRADING_ENVIRONMENT": "PAPER",
            "TRADING_ENVIRONMENT": "PAPER",
            "LIVE_TRADING_ENABLED": "false",
            "GROK_MODE": "OFF",
            "ATLAS_GROK_PAPER_ENTRIES_ENABLED": "false",
        })
        worker = subprocess.Popen(
            [sys.executable, "-m", WORKER_MODULE, "--child-clone", str(clone)],
            env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        )
        watcher = WorkerProcessTree(worker.pid)
        worker_started = time.monotonic()
        stopped_for = None
        observed = False
        peak = 0
        try:
            while worker.poll() is None:
                if time.monotonic() - worker_started >= watchdog_seconds:
                    stopped_for = "WATCHDOG_EXPIRED"
                    watcher.terminate(worker)
                    break
                try:
                    rss, _ = watcher.snapshot()
                except (RuntimeError, OSError):
                    if worker.poll() is None:
                        stopped_for = "RSS_UNAVAILABLE"
                        watcher.terminate(worker)
                    break
                observed = True
                peak = max(peak, rss)
                if rss > rss_limit_mib * 1048576:
                    stopped_for = "RSS_LIMIT"
                    watcher.terminate(worker)
                    break
                time.sleep(0.05)
            stdout, stderr = worker.communicate(timeout=5)
        except BaseException:
            watcher.terminate(worker)
            raise
        lines = stdout.splitlines()
        outcome.update({
            "worker_exit": worker.returncode,
            "worker_stderr_present": bool(stderr),
            "peak_rss_mib": round(peak / 1048576, 2),
            "tracked_process_count": len(watcher.seen),
            "memory_observed": observed,
            "failure_reason": stopped_for,
            "startup_status": "PASS" if "REAL_SNAPSHOT_START_STATUS=PASS" in lines else "NOT_VERIFIED",
            "stop_status": "PASS" if "REAL_SNAPSHOT_STOP_STATUS=PASS" in lines else "NOT_VERIFIED",
        })
        for name in ("REAL_SNAPSHOT_STARTUP_SECONDS", "REAL_SNAPSHOT_STOP_SECONDS",
                     "REAL_SNAPSHOT_START_ERROR_CLASS", "REAL_SNAPSHOT_STOP_ERROR_CLASS",
                     "REAL_SNAPSHOT_STOP_HEALTH",
                     "REAL_SNAPSHOT_STOP_RETRY_STATUS",
                     "REAL_SNAPSHOT_STOP_RETRY_ERROR_CLASS",
                     "REAL_SNAPSHOT_STOP_RETRY_SECONDS"):
            for line in lines:
                if line.startswith(name + "="):
                    outcome[name.lower()] = line.partition("=")[2]
        for line in lines:
            if not line.startswith("REAL_SNAPSHOT_REPORT_"):
                continue
            key, sep, value = line.partition("=")
            if not sep:
                continue
            name = key.removeprefix("REAL_SNAPSHOT_REPORT_")
            if name in (
                "BUSY", "PENDING", "STOPPED", "REQUESTS", "COMPLETED",
                "FAILURES", "LATEST_GENERATION", "COMPLETED_GENERATION",
                "BUILD_COUNT", "LAST_BUILD_DURATION_MILLISECONDS",
                "LAST_RECORDS_MATERIALIZED", "METRICS",
            ):
                if value in ("True", "False"):
                    outcome["report_" + name.lower()] = value == "True"
                elif value.isdecimal():
                    outcome["report_" + name.lower()] = int(value)
                elif name == "METRICS" and value == "UNAVAILABLE":
                    outcome["report_metrics"] = "UNAVAILABLE"
        outcome["status"] = (
            "PASS" if observed and stopped_for is None
            and worker.returncode == 0 and not stderr
            and outcome["startup_status"] == "PASS"
            and outcome["stop_status"] == "PASS"
            else "BLOCKED"
        )
    outcome["clone_deleted"] = True
    outcome["original_db_size_unchanged"] = original.stat().st_size == source_size_before
    outcome["elapsed_seconds"] = round(time.monotonic() - started, 2)
    if not outcome["original_db_size_unchanged"]:
        outcome["status"] = "BLOCKED"
    return outcome


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline-snapshot", type=Path)
    parser.add_argument("--original", type=Path)
    parser.add_argument("--rss-limit-mib", type=int, default=1024)
    parser.add_argument("--watchdog-seconds", type=int, default=240)
    parser.add_argument("--child-clone", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child_clone is not None:
        if args.original or args.offline_snapshot:
            raise SystemExit(2)
        return run_worker(args.child_clone)
    if args.offline_snapshot is None or args.original is None:
        parser.error("EXPLICIT_OFFLINE_SNAPSHOT_AND_ORIGINAL_REQUIRED")
    try:
        result = run_parent(
            args.offline_snapshot, args.original,
            args.rss_limit_mib, args.watchdog_seconds,
        )
    except Exception as error:
        # Fixed categories only. Do not expose OS exception text or paths.
        allowed = {
            "ORIGINAL_AND_SNAPSHOT_MUST_DIFFER",
            "EXPECTED_CAPTURE_FILENAME",
            "EXPLICIT_PR161_OFFLINE_SNAPSHOT_REQUIRED",
            "CAPTURE_SOURCE_NOT_FOUND", "SYMLINK_SOURCE_REFUSED",
            "CLONE_ALREADY_EXISTS", "SOURCE_CHANGED_DURING_COPY",
            "INVALID_RSS_LIMIT", "INVALID_WATCHDOG",
            "DISPOSABLE_CLONE_PATH_REQUIRED",
        }
        category = str(error) if isinstance(error, (ValueError, RuntimeError)) and str(error) in allowed else "ISOLATED_CLONE_FAILURE"
        result = {"status": "BLOCKED", "reason": category}
    print(json.dumps(result, sort_keys=True, indent=2), flush=True)
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())

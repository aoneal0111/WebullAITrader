"""Read-only PR161 preflight for planning a safe operational-db startup test.

Stat-only: no SQLite connections, no opening database files, no network,
no GUI, no broker and no trading. Never prints file contents or credentials.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil


def _stat_summary(path: Path) -> dict:
    try:
        info = path.stat()
    except FileNotFoundError:
        return {"exists": False, "bytes": None}
    return {"exists": path.is_file(), "bytes": info.st_size}


def inspect(original: Path, snapshot: Path) -> dict:
    original = original.resolve(strict=False)
    snapshot = snapshot.resolve(strict=False)
    if original == snapshot:
        raise ValueError("ORIGINAL_AND_SNAPSHOT_MUST_DIFFER")
    if original.name != "forward_capture.sqlite3":
        raise ValueError("UNEXPECTED_ORIGINAL_DATABASE_NAME")
    if snapshot.name != "forward_capture.sqlite3":
        raise ValueError("UNEXPECTED_SNAPSHOT_DATABASE_NAME")
    if not original.is_file():
        raise ValueError("ORIGINAL_DATABASE_NOT_FOUND")
    if not snapshot.is_file():
        raise ValueError("OFFLINE_SNAPSHOT_NOT_FOUND")
    original_state = _stat_summary(original)
    snapshot_state = _stat_summary(snapshot)
    source_wal = _stat_summary(Path(str(original) + "-wal"))
    source_shm = _stat_summary(Path(str(original) + "-shm"))
    snap_wal = _stat_summary(Path(str(snapshot) + "-wal"))
    snap_shm = _stat_summary(Path(str(snapshot) + "-shm"))
    usage = shutil.disk_usage(snapshot.parent)
    # The snapshot already exists. Conservative planning estimate for an
    # independent writable clone including current WAL bytes and headroom.
    estimated_clone_bytes = (
        snapshot_state["bytes"] + (snap_wal["bytes"] or 0)
    )
    free_space_sufficient = usage.free >= estimated_clone_bytes * 2
    return {
        "mode": "STAT_ONLY_READ_ONLY_PREFLIGHT",
        "original_database": original_state,
        "original_wal": source_wal,
        "original_shm": source_shm,
        "offline_snapshot": snapshot_state,
        "snapshot_wal": snap_wal,
        "snapshot_shm": snap_shm,
        "snapshot_volume_free_bytes": usage.free,
        "conservative_clone_bytes": estimated_clone_bytes,
        "clone_space_sufficient_with_headroom": free_space_sufficient,
        "original_database_opened": False,
        "offline_snapshot_opened": False,
        "database_modified": False,
        "atlas_started": False,
        "broker_connected": False,
        "orders_mutated": False,
        "safe_to_start_full_atlas": False,
        "next_gate": (
            "DESIGN_ISOLATED_WRITABLE_RUNTIME_AND_WATCHDOG"
            if free_space_sufficient
            else "INSUFFICIENT_CLONE_DISK_HEADROOM"
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--original", type=Path, required=True)
    parser.add_argument("--offline-snapshot", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = inspect(args.original, args.offline_snapshot)
    except (ValueError, OSError) as error:
        # Fixed validation categories only. No paths, exception messages or secrets.
        allowed = {
            "ORIGINAL_AND_SNAPSHOT_MUST_DIFFER",
            "UNEXPECTED_ORIGINAL_DATABASE_NAME",
            "UNEXPECTED_SNAPSHOT_DATABASE_NAME",
            "ORIGINAL_DATABASE_NOT_FOUND",
            "OFFLINE_SNAPSHOT_NOT_FOUND",
        }
        category = str(error) if isinstance(error, ValueError) and str(error) in allowed else "FILESYSTEM_CHECK_FAILED"
        print(json.dumps({"status": "BLOCKED", "category": category,
                          "atlas_started": False}), flush=True)
        return 1
    print(json.dumps(result, sort_keys=True, indent=2), flush=True)
    return 0 if result["clone_space_sufficient_with_headroom"] else 2


if __name__ == "__main__":
    raise SystemExit(main())

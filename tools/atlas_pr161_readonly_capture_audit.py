"""Non-mutating SQLite metadata and startup query-plan audit for Atlas PR #161.

Never starts Atlas, creates a ForwardCaptureStore, or reads capture payloads.
Checks a stopped database via SQLite immutable read-only mode. If a nonempty
WAL file exists, fail closed: immutable connections might ignore WAL data.
This is a metadata/query-plan audit, NOT a full-history I/O benchmark.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3


def inspect_capture_database(path: Path) -> dict[str, object]:
    path = Path(path).resolve(strict=True)
    if not path.is_file() or path.suffix.lower() not in {".db", ".sqlite", ".sqlite3"}:
        raise ValueError("expected an existing SQLite database file")
    wal = Path(str(path) + "-wal")
    shm = Path(str(path) + "-shm")
    wal_size = wal.stat().st_size if wal.exists() else 0
    if wal_size:
        raise RuntimeError("NONEMPTY_WAL_PRESENT: stop writers and preserve the WAL; audit refused")

    # immutable=1 is used only after the WAL guard. It never creates or
    # changes main DB, journal, WAL, or shared-memory files.
    uri = path.as_uri() + "?mode=ro&immutable=1"
    connection = sqlite3.connect(uri, uri=True, timeout=2)
    try:
        connection.execute("PRAGMA query_only=ON")
        required = {"capture_records", "capture_metadata"}
        table_names = {
            str(row[0]) for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if not required.issubset(table_names):
            raise ValueError("capture schema not present")
        fields = {
            str(row[1]) for row in connection.execute(
                "PRAGMA table_info(capture_records)"
            )
        }
        if not {
            "sequence", "record_id", "schema_version", "record_type",
            "symbol", "timestamp", "payload_json",
        }.issubset(fields):
            raise ValueError("capture record columns do not match expected schema")

        # Only EXPLAIN QUERY PLAN, never SELECT the capture history.
        templates = {
            "bar": (
                "SELECT schema_version,record_id,record_type,symbol,timestamp,payload_json "
                "FROM capture_records NOT INDEXED "
                "WHERE record_type IN (?,?) ORDER BY sequence",
                ("MINUTE_BAR", "OBSERVATION_SESSION"),
            ),
            "runtime": (
                "SELECT schema_version,record_id,record_type,symbol,timestamp,payload_json "
                "FROM capture_records NOT INDEXED "
                "WHERE record_type IN (?,?,?,?,?,?) "
                "OR instr(payload_json, '\"lifecycle_id\"') > 0 "
                "OR instr(payload_json, '\"generation_id\"') > 0 "
                "OR instr(payload_json, '\"entry_trigger\"') > 0 "
                "ORDER BY sequence",
                ("OBSERVATION_SESSION", "PAPER_FILL", "MANAGEMENT_CONTEXT",
                 "STATE_TRANSITION", "COUNTERFACTUAL", "MINUTE_BAR"),
            ),
            "shadow": (
                "SELECT schema_version,record_id,record_type,symbol,timestamp,payload_json "
                "FROM capture_records NOT INDEXED "
                "WHERE record_type IN (?,?,?) ORDER BY sequence",
                ("OBSERVATION_SESSION", "SHADOW_EVALUATION", "SHADOW_OUTCOME"),
            ),
        }
        plans = {}
        for name, (query, parameters) in templates.items():
            plan = connection.execute(
                "EXPLAIN QUERY PLAN " + query, parameters
            ).fetchall()
            descriptions = [str(row[3]) for row in plan]
            if any("USE TEMP B-TREE" in detail.upper() for detail in descriptions):
                raise RuntimeError("TEMP_SORT_IN_STARTUP_PLAN: " + name)
            plans[name] = descriptions

        # Metadata pragmas are bounded; no table COUNT(*) or payload reads.
        page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
        page_count = int(connection.execute("PRAGMA page_count").fetchone()[0])
        return {
            "audit": "ATLAS_PR161_READ_ONLY_METADATA_ONLY",
            "database_bytes": path.stat().st_size,
            "wal_bytes": wal_size,
            "shm_present": shm.exists(),
            "sqlite_page_size": page_size,
            "sqlite_page_count": page_count,
            "query_plans": plans,
            "payload_rows_read": 0,
            "full_history_timing_measured": False,
            "audit_status": "PASS",
        }
    finally:
        connection.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = inspect_capture_database(args.database)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        # Do not print path, SQL values, or arbitrary SQLite messages.
        print("AUDIT_STATUS=BLOCKED")
        print("AUDIT_ERROR_CLASS=" + type(exc).__name__)
        if isinstance(exc, RuntimeError) and str(exc).startswith(
            ("NONEMPTY_WAL_PRESENT", "TEMP_SORT_IN_STARTUP_PLAN")
        ):
            print("AUDIT_REASON=" + str(exc).split(":")[0])
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

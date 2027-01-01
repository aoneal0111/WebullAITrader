"""Read-only indexed recovery feasibility probe for a *verified offline copy*.

Does not load capture payload_json, reconstruct broker positions, or alter
production recovery. This is an index experiment, NOT a safety authorization.
Never point at the operational capture database.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sqlite3
from time import perf_counter

RECOVERY_TYPES = (
    "PAPER_FILL", "MANAGEMENT_CONTEXT", "OBSERVATION_SESSION",
    "STATE_TRANSITION", "MINUTE_BAR", "COUNTERFACTUAL",
    "SHADOW_EVALUATION", "SHADOW_OUTCOME",
)


def probe_indexed_history(connection: sqlite3.Connection, *, limit: int = 100) -> tuple[dict[str, object], ...]:
    """Bounded index-only queries at both ends of each recovery type."""
    if not 1 <= limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    results = []
    for kind in RECOVERY_TYPES:
        for direction in ("ASC", "DESC"):
            # direction comes from a fixed internal literal list, never input.
            query = (
                "SELECT sequence, timestamp FROM capture_records "
                "WHERE record_type=? "
                f"ORDER BY timestamp {direction}, sequence {direction} LIMIT ?"
            )
            params = (kind, limit)
            plan = connection.execute("EXPLAIN QUERY PLAN " + query, params).fetchall()
            descriptions = tuple(str(row[3]) for row in plan)
            plan_text = " | ".join(descriptions).upper()
            if "SEARCH CAPTURE_RECORDS USING COVERING INDEX CAPTURE_TYPE_TIME" not in plan_text:
                raise RuntimeError("COVERING_INDEX_NOT_USED")
            if "TEMP B-TREE" in plan_text:
                raise RuntimeError("UNEXPECTED_TEMP_SORT")
            deadline = perf_counter() + 5
            connection.set_progress_handler(
                lambda: int(perf_counter() > deadline), 1000,
            )
            started = perf_counter()
            try:
                rows = connection.execute(query, params).fetchall()
            except sqlite3.OperationalError as exc:
                raise RuntimeError("INDEXED_PROBE_FAILED_OR_TIMED_OUT") from exc
            finally:
                connection.set_progress_handler(None, 0)
            results.append({
                "record_type": kind, "direction": direction,
                "rows": len(rows),
                "elapsed_ms": round((perf_counter() - started) * 1000, 3),
                "covering_index": True,
                "payloads_decoded": 0,
                "first_timestamp": rows[0][1] if rows else None,
            })
    return tuple(results)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args()
    path = args.database.resolve(strict=True)
    # Explicitly reject the real operational database by requiring a named
    # forensic snapshot directory. No fuzzy path matching.
    if (
        path.name != "forward_capture.sqlite3"
        or not path.parent.name.startswith("pr161-offline-snapshot-")
        or path.parent.parent.name != "AtlasForensics"
    ):
        raise SystemExit("SNAPSHOT_PATH_NOT_APPROVED")
    if not Path(str(path) + "-wal").is_file():
        raise SystemExit("SNAPSHOT_WAL_NOT_PRESENT")
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
    try:
        connection.execute("PRAGMA query_only=ON")
        results = probe_indexed_history(connection, limit=args.limit)
    finally:
        connection.close()
    print("ATLAS_PR161_INDEX_RESEARCH=READ_ONLY_OFFLINE_SNAPSHOT")
    for item in results:
        print(
            f"TYPE={item['record_type']} DIRECTION={item['direction']} "
            f"ROWS={item['rows']} TIME_MS={item['elapsed_ms']} "
            f"INDEX_USED=YES PAYLOADS_DECODED=0"
        )
    print("TOTAL_QUERIES=" + str(len(results)))
    print("PROTECTION_EQUIVALENCE_VERIFIED=NO")
    print("INDEX_RESEARCH_STATUS=PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

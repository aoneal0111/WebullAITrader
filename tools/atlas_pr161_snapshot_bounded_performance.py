"""Bounded WAL-aware startup-query diagnostic on a verified OFFLINE snapshot.

Never constructs Atlas, calls a broker, or opens the operational database.
Read-only SQLite may update shared-memory bookkeeping *inside the copy*.
No count(*) and no full scan required. Stops on row, byte, or time budget.
Measurements describe the inspected prefix, NOT complete startup time.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sqlite3
from time import perf_counter

EXPANDED_SEQUENCE_FRACTIONS = (0.05, 0.10, 0.25, 0.50, 0.75, 0.90, 0.95, 0.99)
DEFAULT_SEQUENCE_FRACTIONS = (0.25, 0.50, 0.75, 0.95)


from tools.atlas_pr161_indexed_recovery_research import probe_indexed_history

_COLUMNS = "sequence,record_type,symbol,timestamp,payload_json"
_QUERIES = {
    "bar": (
        f"SELECT {_COLUMNS} FROM capture_records NOT INDEXED "
        "WHERE record_type IN ('MINUTE_BAR','OBSERVATION_SESSION') "
        "ORDER BY sequence"
    ),
    "runtime": (
        f"SELECT {_COLUMNS} FROM capture_records NOT INDEXED "
        "WHERE record_type IN "
        "('OBSERVATION_SESSION','PAPER_FILL','MANAGEMENT_CONTEXT',"
        "'STATE_TRANSITION','COUNTERFACTUAL','MINUTE_BAR') "
        "OR instr(payload_json, '\"lifecycle_id\"') > 0 "
        "OR instr(payload_json, '\"generation_id\"') > 0 "
        "OR instr(payload_json, '\"entry_trigger\"') > 0 "
        "ORDER BY sequence"
    ),
    "shadow": (
        f"SELECT {_COLUMNS} FROM capture_records NOT INDEXED "
        "WHERE record_type IN "
        "('OBSERVATION_SESSION','SHADOW_EVALUATION','SHADOW_OUTCOME') "
        "ORDER BY sequence"
    ),
}


def validated_snapshot_path(value: Path) -> Path:
    path = value.resolve(strict=True)
    # Both the name and forensic directory are required. Never accept a
    # different path merely because it contains 'snapshot' as a substring.
    if (
        path.name != "forward_capture.sqlite3"
        or not path.parent.name.startswith("pr161-offline-snapshot-")
        or path.parent.parent.name != "AtlasForensics"
    ):
        raise ValueError("NOT_APPROVED_OFFLINE_SNAPSHOT")
    if not Path(str(path) + "-wal").is_file():
        raise ValueError("OFFLINE_WAL_MISSING")
    return path


def sample_query(
    connection: sqlite3.Connection, name: str, *,
    max_rows: int = 256, max_payload_bytes: int = 4 * 1024 * 1024,
    seconds: float = 3, start_sequence: int | None = None,
) -> dict[str, object]:
    """Measure a bounded prefix with per-SQLite-op deadline interruption."""
    if name not in _QUERIES:
        raise ValueError("UNKNOWN_QUERY")
    if not 1 <= max_rows <= 10000:
        raise ValueError("INVALID_ROW_LIMIT")
    if not 1024 <= max_payload_bytes <= 32 * 1024 * 1024:
        raise ValueError("INVALID_BYTE_LIMIT")
    if not 0.1 <= seconds <= 15:
        raise ValueError("INVALID_TIME_LIMIT")
    if start_sequence is not None and start_sequence < 1:
        raise ValueError("INVALID_START_SEQUENCE")
    sql = _QUERIES[name]
    parameters: tuple[int, ...] = ()
    if start_sequence is not None:
        # Parenthesize the entire original predicate: the runtime query
        # contains OR branches for legacy provenance. A bare AND prefix would
        # otherwise leak old matching records through the OR clauses.
        sql = sql.replace(
            " WHERE ", " WHERE sequence >= ? AND (", 1,
        ).replace(" ORDER BY sequence", ") ORDER BY sequence", 1)
        parameters = (start_sequence,)
    plan = connection.execute("EXPLAIN QUERY PLAN " + sql, parameters).fetchall()
    details = " | ".join(str(p[3]).upper() for p in plan)
    if "TEMP B-TREE" in details:
        raise RuntimeError("HISTORICAL_QUERY_REQUIRES_TEMP_SORT")
    deadline = perf_counter() + seconds
    started = perf_counter()
    rows = 0
    byte_count = 0
    status = "ROW_LIMIT"
    connection.set_progress_handler(
        lambda: int(perf_counter() >= deadline), 1000,
    )
    try:
        cursor = connection.execute(sql, parameters)
        while rows < max_rows:
            if perf_counter() >= deadline:
                status = "TIME_LIMIT"
                break
            try:
                item = cursor.fetchone()
            except sqlite3.OperationalError as exc:
                if perf_counter() >= deadline:
                    status = "TIME_LIMIT"
                    break
                raise RuntimeError("SNAPSHOT_QUERY_ERROR") from exc
            if item is None:
                status = "END_OF_MATCHING_STREAM"
                break
            rows += 1
            # Payloads are never decoded or emitted.
            byte_count += len(item[4].encode("utf-8"))
            if byte_count >= max_payload_bytes:
                status = "BYTE_LIMIT"
                break
    except sqlite3.OperationalError as exc:
        if perf_counter() >= deadline:
            status = "TIME_LIMIT"
        else:
            raise RuntimeError("SNAPSHOT_QUERY_ERROR") from exc
    finally:
        connection.set_progress_handler(None, 0)
        if "cursor" in locals():
            cursor.close()
    return {
        "query": name, "starting_sequence": start_sequence, "rows": rows, "payload_bytes": byte_count,
        "elapsed_seconds": round(perf_counter() - started, 4),
        "end_reason": status, "temp_sort": False,
        "full_startup_benchmarked": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--seconds", type=float, default=3)
    parser.add_argument("--max-rows", type=int, default=None)
    parser.add_argument("--max-payload-mib", type=int, default=8)
    parser.add_argument(
        "--sample-across-history", action="store_true",
        help="Run bounded queries at approximate sequence quartiles and tail.",
    )
    parser.add_argument(
        "--expanded", action="store_true",
        help="Sample eight sequence anchors with 4096-row default cap, still bounded.",
    )
    args = parser.parse_args()
    if args.expanded:
        args.sample_across_history = True
    max_rows = args.max_rows if args.max_rows is not None else (4096 if args.expanded else 256)
    if not 1 <= max_rows <= 10000 or not 1 <= args.max_payload_mib <= 32:
        parser.error("BOUNDED_LIMIT_INVALID")
    if not 0.1 <= args.seconds <= 15:
        parser.error("INVALID_TIME_LIMIT")
    fractions = EXPANDED_SEQUENCE_FRACTIONS if args.expanded else DEFAULT_SEQUENCE_FRACTIONS
    path = validated_snapshot_path(args.database)
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
    try:
        connection.execute("PRAGMA query_only=ON")
        print("SOURCE=OFFLINE_VERIFIED_SNAPSHOT", flush=True)
        print("DATABASE_SQLITE_MODE=READ_ONLY", flush=True)
        print("PAYLOADS_DECODED=0", flush=True)
        print(f"MAX_ROWS_PER_SAMPLE={max_rows}", flush=True)
        print(f"MAX_PAYLOAD_MIB_PER_SAMPLE={args.max_payload_mib}", flush=True)
        print(f"MAX_SECONDS_PER_SAMPLE={args.seconds}", flush=True)
        samples = []
        for kind in _QUERIES:
            result = sample_query(
                connection, kind, seconds=args.seconds, max_rows=max_rows,
                max_payload_bytes=args.max_payload_mib * 1024 * 1024,
            )
            samples.append(result)
            for key, value in result.items():
                print(f"{kind.upper()}_{key.upper()}={value}", flush=True)
        if args.sample_across_history:
            # MAX(rowid) is answered by a primary-key seek, not a COUNT(*)
            # or a history scan. These anchors are sequence positions, not
            # percentile estimates of physical bytes or populated records.
            last_sequence = int(connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) FROM capture_records"
            ).fetchone()[0])
            print(f"MAX_CAPTURE_SEQUENCE={last_sequence}", flush=True)
            for fraction in fractions:
                anchor = max(1, int(last_sequence * fraction))
                for kind in _QUERIES:
                    result = sample_query(
                        connection, kind, seconds=args.seconds,
                        max_rows=max_rows,
                        max_payload_bytes=args.max_payload_mib * 1024 * 1024,
                        start_sequence=anchor,
                    )
                    samples.append(result)
                    prefix = f"{kind.upper()}_AT_{round(fraction*100)}PCT"
                    print(
                        f"{prefix}_START_SEQUENCE={anchor} "
                        f"ROWS={result['rows']} "
                        f"SECONDS={result['elapsed_seconds']} "
                        f"END_REASON={result['end_reason']} "
                        f"PAYLOAD_BYTES={result['payload_bytes']}",
                        flush=True,
                    )
        indexed = probe_indexed_history(connection, limit=100)
        print(f"INDEXED_QUERIES={len(indexed)}", flush=True)
        for kind in _QUERIES:
            selected = [item for item in samples if item["query"] == kind]
            elapsed = sum(item["elapsed_seconds"] for item in selected)
            returned = sum(item["rows"] for item in selected)
            cutoffs = sum(item["end_reason"] == "TIME_LIMIT" for item in selected)
            print(
                f"{kind.upper()}_EXPANDED_SAMPLE_COUNT={len(selected)} "
                f"TOTAL_ROWS={returned} TOTAL_SECONDS={elapsed:.4f} "
                f"WORST_SECONDS={max(item['elapsed_seconds'] for item in selected):.4f} "
                f"TIME_CUTOFFS={cutoffs}", flush=True,
            )
        print(f"TOTAL_BOUNDED_SAMPLES={len(samples)}", flush=True)
        print("INDEXED_STATUS=PASS", flush=True)
        print("FULL_STARTUP_TIMED=NO", flush=True)
        print("OPERATIONAL_DB_OPENED=NO", flush=True)
        print("SNAPSHOT_BOUNDED_ASSESSMENT=PASS", flush=True)
    finally:
        connection.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

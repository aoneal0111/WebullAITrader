"""Bounded, query-only PR163 durable execution journal inspection.

Reads only an explicitly supplied existing SQLite execution journal. Never
creates databases, runs migrations, writes WAL, recovers mutations, consults
a broker, dispatches orders, or grants startup/trading authority. Returns
categorical counts only; no file paths, IDs, symbols, prices, or requests.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

STATES = ("PREPARED", "AUTHORIZED", "DISPATCHING", "ACKNOWLEDGED", "UNRESOLVED")
OPERATIONS = ("SUBMIT", "CANCEL", "REPLACE")
EXPECTED_COLUMNS = {
    "mutation_id", "operation", "client_order_id", "authorization_id",
    "request_json", "state", "created_at", "updated_at", "broker_order_id",
    "schema_version",
}


def _blocked(issue: str, *, counts: dict | None = None) -> dict[str, object]:
    return {
        "mode": "PR163_EXECUTION_JOURNAL_QUERY_ONLY",
        "issues": (issue,),
        "mutation_counts": counts if counts is not None else {},
        "pending_mutation_count": None,
        "journal_reconciled": False,
        "broker_inventory_authoritative": False,
        "stop_coverage_verified": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "order_mutations_authorized": False,
    }


def inspect_execution_journal_readonly(
    *, database_path: str | Path, maximum_rows: int = 100000,
) -> dict[str, object]:
    """Query a known journal, reject unknown schemas and incomplete evidence."""
    if (type(maximum_rows) is not int or not 1 <= maximum_rows <= 1000000
        or not isinstance(database_path, (str, Path))):
        return _blocked("JOURNAL_INSPECTION_SCOPE_INVALID")
    path = Path(database_path)
    if not path.is_file() or path.suffix.lower() not in (".sqlite3", ".sqlite", ".db"):
        return _blocked("JOURNAL_FILE_MISSING_OR_UNSUPPORTED")
    try:
        # SQLite URI mode=ro allows WAL-aware reads on supported filesystems,
        # unlike immutable=1, which can silently skip committed WAL contents.
        # The query_only safeguard also prevents writes through this handle.
        from urllib.parse import quote
        uri = "file:" + quote(str(path.resolve()), safe="/:") + "?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=2) as connection:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("PRAGMA busy_timeout=2000")
            schema = connection.execute("PRAGMA table_info(mutations)").fetchall()
            if {row[1] for row in schema} != EXPECTED_COLUMNS:
                return _blocked("JOURNAL_MUTATIONS_SCHEMA_UNVERIFIED")
            metadata = connection.execute(
                "SELECT value FROM execution_metadata WHERE key='schema_version'"
            ).fetchall()
            if len(metadata) != 1 or metadata[0][0] != "1":
                return _blocked("JOURNAL_SCHEMA_VERSION_UNVERIFIED")
            rows = connection.execute(
                "SELECT operation, state, COUNT(*) FROM mutations "
                "GROUP BY operation, state"
            ).fetchall()
            counts = {op: {state: 0 for state in STATES} for op in OPERATIONS}
            total = 0
            for op, state, count in rows:
                if (op not in OPERATIONS or state not in STATES
                    or type(count) is not int or count < 0):
                    return _blocked("JOURNAL_MUTATION_CATEGORY_INVALID")
                counts[op][state] = count
                total += count
                if total > maximum_rows:
                    return _blocked("JOURNAL_MUTATION_ROW_BOUND_EXCEEDED")
            pending = total - sum(counts[op]["ACKNOWLEDGED"] for op in OPERATIONS)
            return {
                **_blocked(
                    "UNRESOLVED_JOURNAL_MUTATIONS_REQUIRE_BROKER_RECONCILIATION"
                    if pending else "JOURNAL_COUNTS_OBSERVED_NOT_BROKER_ATTESTATION",
                    counts=counts,
                ),
                "mutation_count": total,
                "pending_mutation_count": pending,
            }
    except (OSError, sqlite3.Error, ValueError):
        return _blocked("JOURNAL_QUERY_FAILED")

"""Research-only exact evidence comparison for indexed PAPER lifecycle recovery.

Uses two independent selectors against a temporary SQLite fixture:
(1) capture sequence scan, and (2) type-index lookups, without any recency
cutoff. This does NOT reconstruct open positions or authorize trading.
For safety, it refuses databases larger than the explicit synthetic row cap.
Do not run it on the operational database or its forensic snapshot.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256
import sqlite3

# Include immutable session boundaries for old records that inherit fingerprint
# identity. Any future implementation must also handle legacy provenance
# outside the typed records. No claim of complete production equivalence.
LIFECYCLE_TYPES = (
    "OBSERVATION_SESSION",
    "PAPER_FILL",
    "MANAGEMENT_CONTEXT",
)


@dataclass(frozen=True)
class Comparison:
    source_rows: int
    indexed_rows: int
    matching: bool
    types: tuple[tuple[str, int], ...]


def _fingerprints(rows: Iterable[tuple]) -> Counter[str]:
    fingerprints: Counter[str] = Counter()
    for row in rows:
        digest = sha256(repr(row).encode("utf-8")).hexdigest()
        fingerprints[digest] += 1
    return fingerprints


def compare_synthetic_lifecycle_rows(
    connection: sqlite3.Connection, *, max_rows: int = 10000,
) -> Comparison:
    """Exact multiset comparison including original sequence and payload.

    A bounded research fixture only: never apply a LIMIT to lifecycle evidence
    and mistake the resulting partial data for authoritative state.
    """
    if not 1 <= max_rows <= 100000:
        raise ValueError("max_rows must be 1..100000")
    # Purely synthetic fixtures only: require a small total table before any
    # full-history reads are performed. COUNT is acceptable on this temp DB.
    total = connection.execute("SELECT COUNT(*) FROM capture_records").fetchone()[0]
    if total > max_rows:
        raise RuntimeError("SYNTHETIC_COMPARISON_ROW_LIMIT_EXCEEDED")

    columns = "sequence,record_id,record_type,symbol,timestamp,payload_json"
    baseline = [
        row for row in connection.execute(
            f"SELECT {columns} FROM capture_records NOT INDEXED ORDER BY sequence"
        ) if row[2] in LIFECYCLE_TYPES
    ]
    indexed = []
    for kind in LIFECYCLE_TYPES:
        query = (
            f"SELECT {columns} FROM capture_records "
            "WHERE record_type=? ORDER BY timestamp,sequence"
        )
        plan = connection.execute("EXPLAIN QUERY PLAN " + query, (kind,)).fetchall()
        details = " ".join(str(x[3]).upper() for x in plan)
        if "SEARCH CAPTURE_RECORDS USING INDEX CAPTURE_TYPE_TIME" not in details:
            raise RuntimeError("TYPE_INDEX_NOT_USED")
        indexed.extend(connection.execute(query, (kind,)))
    # Compare exact records INCLUDING their sequence ID, not just aggregate
    # counts or last timestamps. This catches omitted old generations.
    indexed.sort(key=lambda row: row[0])
    matching = baseline == indexed
    counts = Counter(row[2] for row in indexed)
    return Comparison(
        source_rows=len(baseline),
        indexed_rows=len(indexed),
        matching=matching,
        types=tuple(sorted(counts.items())),
    )

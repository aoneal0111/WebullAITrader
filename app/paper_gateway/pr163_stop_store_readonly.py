"""PR163 query-only inventory of durable Warrior/PAPER STOP claims.

No gateway construction, campaign creation, journal initialization, or
mutation methods. Counts reflect local persistence only, not broker STOP
acceptance, position coverage, or a trading authorization lease.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from urllib.parse import quote


def _report(issue: str, **values) -> dict[str, object]:
    return {
        "mode": "PR163_WARRIOR_PAPER_STORE_QUERY_ONLY",
        "issues": (issue,),
        "active_campaign_present": False,
        "active_stop_claim_count": None,
        "all_campaign_stop_claim_count": None,
        "active_order_row_count": None,
        "all_order_row_count": None,
        "store_identity_verified": False,
        "claims_reconciled_to_broker": False,
        "stop_coverage_verified": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "order_mutations_authorized": False,
        **values,
    }


def inspect_warrior_paper_store_readonly(
    *, database_path: str | Path, expected_account_id: str | None = None,
    maximum_records: int = 1000000,
) -> dict[str, object]:
    """Read counts only; no payload decoding, order identifiers, or writes."""
    if (not isinstance(database_path, (str, Path))
        or type(maximum_records) is not int
        or not 1 <= maximum_records <= 1000000
        or (expected_account_id is not None
            and (type(expected_account_id) is not str
                 or not expected_account_id.strip()))):
        return _report("PAPER_STORE_INSPECTION_SCOPE_INVALID")
    path = Path(database_path)
    if not path.is_file() or path.suffix.lower() not in (".sqlite3", ".sqlite", ".db"):
        return _report("PAPER_STORE_FILE_MISSING")
    try:
        uri = "file:" + quote(str(path.resolve()), safe="/:") + "?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=2) as connection:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("PRAGMA busy_timeout=2000")
            required = {
                "metadata": {"key", "value"},
                "orders": {"order_id", "payload"},
                "protective_stop_intents": {
                    "campaign_id", "lifecycle_id", "symbol", "role", "claimed_at",
                },
                "paper_campaigns": {
                    "campaign_id", "status", "started_at", "ended_at", "reason",
                },
            }
            for table, cols in required.items():
                actual = {
                    row[1] for row in connection.execute(
                        f"PRAGMA table_info({table})"
                    )
                }
                if not cols <= actual:
                    return _report("PAPER_STORE_SCHEMA_UNVERIFIED")

            metadata = dict(connection.execute(
                "SELECT key,value FROM metadata WHERE key IN "
                "('schema_version','environment','account_id','active_campaign_id')"
            ).fetchall())
            if metadata.get("schema_version") != "1" or metadata.get("environment") != "PAPER":
                return _report("PAPER_STORE_METADATA_UNVERIFIED")
            if not metadata.get("account_id"):
                return _report("PAPER_STORE_ACCOUNT_IDENTITY_MISSING")
            if (expected_account_id is not None
                and metadata["account_id"] != expected_account_id):
                return _report("PAPER_STORE_ACCOUNT_BINDING_MISMATCH")

            active = metadata.get("active_campaign_id")
            if active:
                exists = connection.execute(
                    "SELECT COUNT(*) FROM paper_campaigns WHERE campaign_id=?",
                    (active,),
                ).fetchone()[0]
                if exists != 1:
                    return _report("PAPER_STORE_ACTIVE_CAMPAIGN_UNVERIFIED")
            total_claims = connection.execute(
                "SELECT COUNT(*) FROM protective_stop_intents"
            ).fetchone()[0]
            total_orders = connection.execute(
                "SELECT COUNT(*) FROM orders"
            ).fetchone()[0]
            if total_claims > maximum_records or total_orders > maximum_records:
                return _report("PAPER_STORE_RECORD_BOUND_EXCEEDED")
            unknown_roles = connection.execute(
                "SELECT COUNT(*) FROM protective_stop_intents WHERE role != 'STOP'"
            ).fetchone()[0]
            if unknown_roles:
                return _report("PAPER_STORE_STOP_CLAIM_ROLE_INVALID")
            active_claims = (
                connection.execute(
                    "SELECT COUNT(*) FROM protective_stop_intents WHERE campaign_id=?",
                    (active,),
                ).fetchone()[0]
                if active else 0
            )
            # Order payloads contain sensitive identity and geometry. Counting
            # their campaign ownership would require parsing that contract;
            # report all durable rows, never infer active ownership.
            return _report(
                "PAPER_STOP_CLAIMS_REQUIRE_BROKER_RECONCILIATION"
                if total_claims else "PAPER_STOP_CLAIMS_ABSENT_NOT_BROKER_ATTESTATION",
                active_campaign_present=bool(active),
                active_stop_claim_count=active_claims,
                all_campaign_stop_claim_count=total_claims,
                all_order_row_count=total_orders,
                store_identity_verified=expected_account_id is not None,
            )
    except (sqlite3.Error, OSError, ValueError):
        return _report("PAPER_STORE_READ_ONLY_QUERY_FAILED")

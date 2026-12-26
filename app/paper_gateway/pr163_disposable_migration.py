"""PR163 disposable-only PAPER schema and active-campaign restore verification.

Only the temporary SQLite backup may be initialized with DurablePaperExecutionStore.
The original is opened read-only. No missing historical STOP claims are inferred
from a newly created protective_stop_intents table.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

from .durable_store import DurablePaperExecutionStore
from .pr163_historical_ledger_readonly import inspect_historical_paper_ledger_readonly


def _result(issue: str, **extra: object) -> dict[str, object]:
    return {
        "mode": "PR163_DISPOSABLE_SIMULATOR_MIGRATION_ONLY",
        "issues": (issue,),
        "source_read_only": True,
        "original_store_modified": False,
        "temporary_copy_initialized": False,
        "source_evidence_preserved": False,
        "active_campaign_recovery_isolated": False,
        "historical_stop_protection_verified": False,
        "missing_claim_history_reconstructed": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "order_mutations_authorized": False,
        "merge_authorized": False,
        **extra,
    }


def _evidence_fingerprint(conn: sqlite3.Connection) -> str:
    """Digest all persisted history rows without returning private payloads."""
    digest = hashlib.sha256()
    for table, columns, ordering in (
        ("orders", "order_id,payload", "order_id"),
        ("events", "sequence,event_type,payload", "sequence"),
        ("paper_campaigns", "campaign_id,status,started_at,ended_at,reason", "campaign_id"),
    ):
        digest.update(table.encode())
        for row in conn.execute(f"SELECT {columns} FROM {table} ORDER BY {ordering}"):
            digest.update(json.dumps(row, separators=(",", ":"),
                                     ensure_ascii=True).encode())
    return digest.hexdigest()


def inspect_disposable_simulator_migration(
    *, database_path: str | Path,
) -> dict[str, object]:
    path = Path(database_path)
    if not path.is_file() or path.suffix.lower() not in (".sqlite3", ".sqlite", ".db"):
        return _result("SOURCE_FILE_MISSING")
    evidence = inspect_historical_paper_ledger_readonly(database_path=path)
    if (evidence.get("invalid_order_count") != 0
        or type(evidence.get("active_order_count")) is not int
        or type(evidence.get("active_nonterminal_count")) is not int
        or type(evidence.get("active_positive_balance_count")) is not int
        or type(evidence.get("active_negative_balance_count")) is not int):
        return _result("SOURCE_LEDGER_NOT_VERIFIED")
    try:
        uri = "file:" + quote(str(path.resolve()), safe="/:") + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as source:
            source.execute("PRAGMA query_only=ON")
            account = source.execute(
                "SELECT value FROM metadata WHERE key='account_id'"
            ).fetchone()
            if account is None or account[0] != "paper-account":
                return _result("SIMULATOR_ACCOUNT_UNVERIFIED")
            prior = _evidence_fingerprint(source)
            original_claim_table = bool(source.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='protective_stop_intents'"
            ).fetchone())
            with tempfile.TemporaryDirectory(prefix="atlas-pr163-disposable-") as folder:
                copy = Path(folder) / "paper.sqlite3"
                with closing(sqlite3.connect(str(copy))) as destination:
                    source.backup(destination)
                store = DurablePaperExecutionStore(copy, account_id="paper-account")
                try:
                    restored = store.orders()
                    actual_count = len(restored)
                    active_id = store.active_campaign_id
                finally:
                    store.close()
                with closing(sqlite3.connect(str(copy))) as check:
                    after = _evidence_fingerprint(check)
                    claim_table = bool(check.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='protective_stop_intents'"
                    ).fetchone())
                # Check source again while its read-only snapshot is open.
                source_after = _evidence_fingerprint(source)
                preserved = prior == after == source_after
                isolated = (
                    active_id is not None
                    and actual_count == evidence["active_order_count"]
                    and evidence["active_nonterminal_count"] == 0
                    and evidence["active_positive_balance_count"] == 0
                    and evidence["active_negative_balance_count"] == 0
                )
                if not preserved:
                    return _result("EVIDENCE_CHANGED_OR_MIGRATION_REWROTE_HISTORY",
                                   temporary_copy_initialized=True)
                if not claim_table:
                    return _result("DISPOSABLE_STOP_SCHEMA_MISSING",
                                   temporary_copy_initialized=True,
                                   source_evidence_preserved=True)
                if not isolated:
                    return _result("ACTIVE_RESTORE_NOT_ISOLATED",
                                   temporary_copy_initialized=True,
                                   source_evidence_preserved=True)
                return _result(
                    "DISPOSABLE_MIGRATION_PASSED_HISTORICAL_CLAIMS_UNATTESTED",
                    temporary_copy_initialized=True,
                    source_evidence_preserved=True,
                    active_campaign_recovery_isolated=True,
                    source_stop_claim_schema_present=original_claim_table,
                    disposable_stop_claim_schema_present=True,
                    active_order_count=actual_count,
                )
    except (sqlite3.Error, OSError, ValueError, KeyError, RuntimeError, TypeError):
        return _result("DISPOSABLE_RESTORE_OR_SOURCE_READ_FAILED")


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="PR163 disposable-only recovery verification")
    parser.add_argument("--paper-db", required=True)
    args = parser.parse_args(argv)
    result = inspect_disposable_simulator_migration(database_path=args.paper_db)
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0 if result["active_campaign_recovery_isolated"] else 2


if __name__ == "__main__":
    raise SystemExit(main())

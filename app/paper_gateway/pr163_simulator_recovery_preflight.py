"""PR163 internal PAPER simulator historical quarantine preflight.

This module is query-only: it does not normalize, expire, settle, replay,
migrate or delete legacy orders, fills, STOP claims, or campaigns. Any ambiguous
historical exposure remains quarantined from release authorization.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from urllib.parse import quote

from .pr163_evidence_domains import inspect_paper_evidence_domain_readonly
from .pr163_historical_ledger_readonly import inspect_historical_paper_ledger_readonly
from .pr163_stop_store_readonly import inspect_warrior_paper_store_readonly


def inspect_simulator_recovery_preflight(
    *, database_path: str | Path,
) -> dict[str, object]:
    """Return sanitized release blockers; no data mutation or trading leases."""
    domain = inspect_paper_evidence_domain_readonly(database_path=database_path)
    ledger = inspect_historical_paper_ledger_readonly(database_path=database_path)
    stop = inspect_warrior_paper_store_readonly(
        database_path=database_path, expected_account_id="paper-account",
    )
    blockers: list[str] = []
    if domain.get("internal_simulator_account_verified") is not True:
        blockers.append("SIMULATOR_IDENTITY_UNVERIFIED")
    if ledger.get("invalid_order_count") != 0 or ledger.get("active_order_count") is None:
        blockers.append("SIMULATOR_LEDGER_INVALID_OR_INCOMPLETE")
    else:
        active_fields = ("active_nonterminal_count", "active_positive_balance_count",
                         "active_negative_balance_count")
        if any(type(ledger.get(k)) is not int or ledger[k] != 0 for k in active_fields):
            blockers.append("ACTIVE_SIMULATOR_RECOVERY_EXPOSURE")
        historical_fields = (
            "historical_nonterminal_count", "historical_positive_balance_count",
            "historical_negative_balance_count",
        )
        if any(type(ledger.get(k)) is not int or ledger[k] != 0 for k in historical_fields):
            blockers.append("HISTORICAL_SIMULATOR_RECORDS_QUARANTINED")
        if type(ledger.get("legacy_campaign_fallback_count")) is not int:
            blockers.append("LEGACY_CAMPAIGN_OWNERSHIP_UNVERIFIED")
        elif ledger["legacy_campaign_fallback_count"]:
            blockers.append("LEGACY_CAMPAIGN_FALLBACK_QUARANTINED")
    stop_schema_missing = stop.get("issues") == ("PAPER_STORE_SCHEMA_UNVERIFIED",)
    if stop_schema_missing:
        blockers.append("STOP_CLAIM_SCHEMA_MISSING_HISTORICAL_CLAIMS_UNKNOWN")
    elif stop.get("store_identity_verified") is not True:
        blockers.append("SIMULATOR_STOP_STORE_IDENTITY_UNVERIFIED")
    # Existing STOP claim records, including zero records in a new table,
    # cannot attest historical protection. Never promote absence to safety.
    blockers.append("HISTORICAL_STOP_DISPATCH_PROVENANCE_UNATTESTED")
    blockers.append("OPERATIONAL_PAPER_RECOVERY_NOT_AUTHORIZED")
    return {
        "mode": "PR163_INTERNAL_SIMULATOR_RECOVERY_PREFLIGHT",
        "issues": tuple(dict.fromkeys(blockers)),
        "evidence_domain": domain.get("classification"),
        "active_orders": ledger.get("active_order_count"),
        "active_nonterminal_orders": ledger.get("active_nonterminal_count"),
        "historical_nonterminal_orders": ledger.get("historical_nonterminal_count"),
        "historical_positive_balances": ledger.get("historical_positive_balance_count"),
        "legacy_campaign_fallback_orders": ledger.get("legacy_campaign_fallback_count"),
        "stop_claim_schema_missing": stop_schema_missing,
        "historical_records_quarantined_from_recovery": True,
        "historical_order_statuses_unchanged": True,
        "missing_claim_history_backfilled": False,
        "disposable_migration_required_for_validation": stop_schema_missing,
        "broker_order_lookup_required_for_simulator": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "order_mutations_authorized": False,
        "merge_authorized": False,
    }


def main(argv=None) -> int:
    import argparse
    import json
    parser = argparse.ArgumentParser(description="PR163 internal simulator recovery preflight")
    parser.add_argument("--paper-db", required=True)
    args = parser.parse_args(argv)
    report = inspect_simulator_recovery_preflight(database_path=args.paper_db)
    print(json.dumps(report, sort_keys=True, indent=2))
    # 0 means diagnostic completed; never indicates authorization.
    return 0 if report["active_orders"] is not None else 2


if __name__ == "__main__":
    raise SystemExit(main())

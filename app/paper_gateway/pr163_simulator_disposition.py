"""PR163 simulator recovery disposition: advisory only, never a startup lease.

Combines independently collected internal PAPER ledger and disposable migration
evidence. Historical unresolved orders remain immutable and excluded from active
recovery; a fresh STOP-claim table never restores missing protection history.
"""
from __future__ import annotations

from collections.abc import Mapping


def assess_simulator_disposition(
    *, domain: Mapping[str, object], ledger: Mapping[str, object],
    preflight: Mapping[str, object], migration: Mapping[str, object],
) -> dict[str, object]:
    blockers: list[str] = []
    internal = (domain.get("mode") == "PR163_PAPER_EVIDENCE_DOMAIN_QUERY_ONLY"
                and domain.get("internal_simulator_account_verified") is True
                and domain.get("classification") == "ATLAS_INTERNAL_PAPER_SIMULATOR")
    if not internal:
        blockers.append("SIMULATOR_ACCOUNT_ORIGIN_UNVERIFIED")

    counts = ("active_order_count", "active_nonterminal_count",
              "active_positive_balance_count", "active_negative_balance_count",
              "historical_nonterminal_count", "historical_positive_balance_count",
              "historical_negative_balance_count", "legacy_campaign_fallback_count")
    valid_ledger = (
        ledger.get("mode") == "PR163_HISTORICAL_PAPER_LEDGER_QUERY_ONLY"
        and type(ledger.get("invalid_order_count")) is int
        and ledger["invalid_order_count"] == 0
        and all(type(ledger.get(name)) is int and ledger[name] >= 0
                for name in counts)
    )
    if not valid_ledger:
        blockers.append("SIMULATOR_ACCOUNTING_INTEGRITY_UNVERIFIED")
    active_flat = (
        valid_ledger and all(ledger[name] == 0 for name in (
            "active_nonterminal_count", "active_positive_balance_count",
            "active_negative_balance_count",
        ))
    )
    if not active_flat:
        blockers.append("ACTIVE_SIMULATOR_CAMPAIGN_NOT_FLAT")
    historical_unresolved = (
        valid_ledger and any(ledger[name] != 0 for name in (
            "historical_nonterminal_count", "historical_positive_balance_count",
            "historical_negative_balance_count", "legacy_campaign_fallback_count",
        ))
    )
    if historical_unresolved:
        blockers.append("HISTORICAL_SIMULATOR_RECORDS_REQUIRE_ISOLATION")
    elif not valid_ledger:
        blockers.append("HISTORICAL_EXPOSURE_UNVERIFIED")

    copy_verified = (
        migration.get("mode") == "PR163_DISPOSABLE_SIMULATOR_MIGRATION_ONLY"
        and migration.get("source_read_only") is True
        and migration.get("original_store_modified") is False
        and migration.get("source_evidence_preserved") is True
        and migration.get("active_campaign_recovery_isolated") is True
        and migration.get("temporary_copy_initialized") is True
        and migration.get("historical_stop_protection_verified") is False
        and migration.get("missing_claim_history_reconstructed") is False
        and type(migration.get("active_order_count")) is int
        and valid_ledger
        and migration["active_order_count"] == ledger["active_order_count"]
    )
    if not copy_verified:
        blockers.append("DISPOSABLE_COPY_EVIDENCE_OR_ISOLATION_UNVERIFIED")
    preflight_verified = (
        preflight.get("mode") == "PR163_INTERNAL_SIMULATOR_RECOVERY_PREFLIGHT"
        and preflight.get("evidence_domain") == "ATLAS_INTERNAL_PAPER_SIMULATOR"
        and preflight.get("historical_records_require_quarantine") is True
        and preflight.get("missing_claim_history_backfilled") is False
        and preflight.get("operational_start_authorized") is False
    )
    if not preflight_verified:
        blockers.append("READ_ONLY_RECOVERY_PREFLIGHT_UNVERIFIED")

    blockers.append("HISTORICAL_STOP_DISPATCH_PROVENANCE_UNATTESTED")
    blockers.append("APPROVED_SIMULATOR_RECOVERY_DISPOSITION_NOT_ESTABLISHED")
    return {
        "mode": "PR163_SIMULATOR_DISPOSITION_REVIEW_ONLY",
        "issues": tuple(dict.fromkeys(blockers)),
        "evidence_domain": "ATLAS_INTERNAL_PAPER_SIMULATOR" if internal else "UNVERIFIED",
        "active_campaign_verified_flat": bool(internal and active_flat),
        "disposable_copy_isolated": bool(internal and copy_verified),
        "historical_simulator_records_need_disposition": (
            historical_unresolved if valid_ledger else None
        ),
        "proposed_historical_handling": "PRESERVE_AND_EXCLUDE_FROM_ACTIVE_RECOVERY",
        "historical_orders_marked_terminal": False,
        "historical_stop_claims_reconstructed": False,
        "broker_order_lookup_applicable": False,
        "review_only": True,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "order_mutations_authorized": False,
        "merge_authorized": False,
    }


def main(argv=None) -> int:
    import argparse
    import json
    from .pr163_evidence_domains import inspect_paper_evidence_domain_readonly
    from .pr163_historical_ledger_readonly import inspect_historical_paper_ledger_readonly
    from .pr163_simulator_recovery_preflight import inspect_simulator_recovery_preflight
    from .pr163_disposable_migration import inspect_disposable_simulator_migration
    parser = argparse.ArgumentParser(description="PR163 nonauthorizing simulator disposition packet")
    parser.add_argument("--paper-db", required=True)
    args = parser.parse_args(argv)
    report = assess_simulator_disposition(
        domain=inspect_paper_evidence_domain_readonly(database_path=args.paper_db),
        ledger=inspect_historical_paper_ledger_readonly(database_path=args.paper_db),
        preflight=inspect_simulator_recovery_preflight(database_path=args.paper_db),
        migration=inspect_disposable_simulator_migration(database_path=args.paper_db),
    )
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0 if report["disposable_copy_isolated"] else 2


if __name__ == "__main__":
    raise SystemExit(main())

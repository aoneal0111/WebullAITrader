"""PR163 consolidated offline release evidence gate. Never authorizes startup.

A passing evidence inspection means the local diagnostic completed, not that
unresolved historical simulator STOP protection can safely be traded.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .pr163_one_batch import collect_pr163_batch
from .pr163_disposable_migration import inspect_disposable_simulator_migration
from .pr163_simulator_disposition import assess_simulator_disposition
from .pr163_recovery_protocol import evaluate_recovery_protocol
from .pr163_integrated_recovery_gate import assess_integrated_recovery_safety


def assess_pr163_release_evidence(
    *, batch: dict[str, object], migration: dict[str, object],
) -> dict[str, object]:
    """Aggregate sanitized findings, never interpret prior test passes as a lease."""
    if batch.get("mode") != "PR163_ONE_BATCH_NONAUTHORIZING_REPORT":
        return _blocked("BATCH_EVIDENCE_UNVERIFIED")
    required = ("evidence_domain", "local_ledger",
                "simulator_recovery_preflight", "readiness", "journal")
    if any(not isinstance(batch.get(k), dict) for k in required):
        return _blocked("BATCH_COMPONENTS_INCOMPLETE")
    if not isinstance(migration, dict):
        return _blocked("MIGRATION_EVIDENCE_UNVERIFIED")
    disposition = assess_simulator_disposition(
        domain=batch["evidence_domain"],
        ledger=batch["local_ledger"],
        preflight=batch["simulator_recovery_preflight"],
        migration=migration,
    )
    findings: list[str] = []
    if disposition.get("active_campaign_verified_flat") is not True:
        findings.append("ACTIVE_PAPER_STATE_UNVERIFIED")
    if disposition.get("disposable_copy_isolated") is not True:
        findings.append("DISPOSABLE_MIGRATION_OR_ISOLATION_UNVERIFIED")
    if disposition.get("historical_simulator_records_need_disposition") is not False:
        findings.append("HISTORICAL_SIMULATOR_DISPOSITION_UNRESOLVED")
    if batch["readiness"].get("operational_start_authorized") is not False:
        findings.append("READINESS_AUTHORIZATION_CONTRACT_VIOLATION")
    if batch["journal"].get("pending_mutation_count") != 0:
        findings.append("EXECUTION_JOURNAL_STATE_NOT_FLAT")
    if batch.get("live_trading_enabled") is not False:
        findings.append("LIVE_TRADING_FLAG_UNVERIFIED")
    # Historical STOP claims cannot be manufactured by a schema migration.
    findings.append("HISTORICAL_STOP_PROVENANCE_UNATTESTED")
    findings.append("OPERATIONAL_STARTUP_PROTOCOL_NOT_APPROVED")
    return {
        **_blocked(*findings),
        "active_campaign_verified_flat": disposition["active_campaign_verified_flat"],
        "disposable_copy_isolated": disposition["disposable_copy_isolated"],
        "historical_simulator_records_need_disposition": disposition[
            "historical_simulator_records_need_disposition"],
        "proposed_historical_handling": disposition["proposed_historical_handling"],
        "historical_orders_marked_terminal": False,
        "stop_claims_reconstructed": False,
        "read_only_diagnostic_completed": True,
        "review_only": True,
    }


def _blocked(*issues: str) -> dict[str, object]:
    return {
        "mode": "PR163_FINAL_OFFLINE_RELEASE_GATE",
        "issues": tuple(dict.fromkeys(issues)),
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "order_mutations_authorized": False,
        "live_trading_enabled": False,
        "merge_authorized": False,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Non-authorizing PR163 offline release gate")
    parser.add_argument("--paper-db", required=True)
    parser.add_argument("--journal-db", required=True)
    args = parser.parse_args(argv)
    batch = collect_pr163_batch(
        paper_db=Path(args.paper_db),
        journal_db=Path(args.journal_db),
        connect_readonly=False,
    )
    migration = inspect_disposable_simulator_migration(
        database_path=Path(args.paper_db),
    )
    result = assess_pr163_release_evidence(batch=batch, migration=migration)
    result["recovery_protocol"] = evaluate_recovery_protocol(
        release=result, journal=batch.get("journal", {}),
    )
    result["integrated_recovery"] = assess_integrated_recovery_safety(
        release=result,
        protocol=result["recovery_protocol"],
        journal=batch.get("journal", {}),
        broker=batch.get("broker", {}),
        intent=None,  # No independently attested mutation intent exists.
    )
    print(json.dumps(result, sort_keys=True, indent=2))
    # 0 only means evidence inspection completed with verified active isolation.
    # It is never startup, PAPER entry, merge, or mutation authorization.
    return 0 if (result.get("active_campaign_verified_flat") is True
                 and result.get("disposable_copy_isolated") is True
                 and batch["journal"].get("pending_mutation_count") == 0) else 2


if __name__ == "__main__":
    raise SystemExit(main())

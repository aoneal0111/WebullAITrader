"""PR163 conservative release-gate summary over sanitized, read-only evidence.

This is an advisory diagnostic and never grants operational permissions. It
cannot turn a local ledger or a cursor-complete GET into broker attestation.
The only valid outcome is blocked, with precise outstanding evidence classes.
"""
from __future__ import annotations
from collections.abc import Mapping


def assess_pr163_recovery_readiness(
    *, ledger: Mapping[str, object], broker: Mapping[str, object],
    stop_store: Mapping[str, object], journal: Mapping[str, object],
    evidence_domain: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Compute fail-closed, identity-free requirements with no I/O."""
    blockers: list[str] = []
    simulator = (evidence_domain is not None
                 and evidence_domain.get("mode") == "PR163_PAPER_EVIDENCE_DOMAIN_QUERY_ONLY"
                 and evidence_domain.get("internal_simulator_account_verified") is True)
    if evidence_domain is not None and not simulator:
        blockers.append("PAPER_EVIDENCE_DOMAIN_UNVERIFIED")

    def exact_int(value: object) -> bool:
        return type(value) is int and value >= 0

    if ledger.get("mode") != "PR163_HISTORICAL_PAPER_LEDGER_QUERY_ONLY":
        blockers.append("LEDGER_EVIDENCE_MISSING")
    elif (not exact_int(ledger.get("invalid_order_count"))
          or ledger["invalid_order_count"] != 0
          or not exact_int(ledger.get("active_order_count"))
          or not exact_int(ledger.get("active_nonterminal_count"))
          or not exact_int(ledger.get("active_positive_balance_count"))
          or not exact_int(ledger.get("active_negative_balance_count"))
          or not exact_int(ledger.get("historical_nonterminal_count"))
          or not exact_int(ledger.get("historical_positive_balance_count"))
          or not exact_int(ledger.get("historical_negative_balance_count"))):
        blockers.append("LEDGER_INTEGRITY_OR_COUNTS_UNVERIFIED")
    else:
        if (ledger["active_nonterminal_count"]
            or ledger["active_positive_balance_count"]
            or ledger["active_negative_balance_count"]):
            blockers.append("ACTIVE_PAPER_EXPOSURE_UNRESOLVED")
        if (ledger["historical_nonterminal_count"]
            or ledger["historical_positive_balance_count"]
            or ledger["historical_negative_balance_count"]):
            blockers.append("INTERNAL_SIMULATOR_HISTORICAL_ACCOUNTING_UNRESOLVED"
                            if simulator else "HISTORICAL_PAPER_OBLIGATIONS_UNRESOLVED")
        if ledger.get("legacy_campaign_fallback_count"):
            blockers.append("LEGACY_CAMPAIGN_PROVENANCE_REQUIRES_REVIEW")

    if broker.get("mode") != "PR163_CROSS_SOURCE_READ_ONLY_COMPARISON":
        blockers.append("BROKER_OBSERVATION_MISSING")
    else:
        if broker.get("account_inventory_authoritative") is not True:
            blockers.append("BROKER_INVENTORY_NOT_AUTHORITATIVE")
        if broker.get("order_status_freshness_verified") is not True:
            blockers.append("BROKER_ORDER_STATUS_FRESHNESS_UNVERIFIED")
        if broker.get("stop_coverage_verified") is not True:
            blockers.append("BROKER_STOP_COVERAGE_UNVERIFIED")
        if broker.get("issues"):
            blockers.append("BROKER_CROSS_SOURCE_ISSUES_UNRESOLVED")

    if stop_store.get("mode") != "PR163_WARRIOR_PAPER_STORE_QUERY_ONLY":
        blockers.append("STOP_CLAIM_STORE_EVIDENCE_MISSING")
    else:
        if stop_store.get("store_identity_verified") is not True:
            blockers.append("STOP_CLAIM_STORE_IDENTITY_UNVERIFIED")
        if stop_store.get("claims_reconciled_to_broker") is not True:
            blockers.append("INTERNAL_SIMULATOR_STOP_CLAIM_EVIDENCE_UNRESOLVED"
                            if simulator else "STOP_CLAIMS_NOT_RECONCILED_TO_BROKER")
        if stop_store.get("stop_coverage_verified") is not True:
            blockers.append("STOP_PROTECTION_UNVERIFIED")

    if journal.get("mode") != "PR163_EXECUTION_JOURNAL_QUERY_ONLY":
        blockers.append("EXECUTION_JOURNAL_EVIDENCE_MISSING")
    else:
        # Even a fully empty journal alone cannot prove broker safety.
        if (not exact_int(journal.get("mutation_count"))
            or not exact_int(journal.get("pending_mutation_count"))):
            blockers.append("EXECUTION_JOURNAL_COUNTS_UNVERIFIED")
        elif journal["pending_mutation_count"]:
            blockers.append("EXECUTION_MUTATIONS_UNRESOLVED")
        # Query-only observation never certifies the journal's account binding.
        blockers.append("EXECUTION_JOURNAL_BROKER_BINDING_UNVERIFIED")

    # No future component should interpret zero blockers here as permission.
    # A separate broker-time-attested, operator-approved recovery protocol is
    # required and does not exist in this module.
    blockers.append("OPERATOR_APPROVED_RECOVERY_PROTOCOL_NOT_ESTABLISHED")
    return {
        "mode": "PR163_FAIL_CLOSED_RECOVERY_READINESS",
        "issues": tuple(dict.fromkeys(blockers)),
        "evidence_domain": ("ATLAS_INTERNAL_PAPER_SIMULATOR" if simulator
                            else "UNVERIFIED_OR_OTHER"),
        "broker_inventory_authoritative": False,
        "historical_obligations_reconciled": False,
        "stop_coverage_verified": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "live_trading_enabled": False,
        "merge_authorized": False,
        "order_mutations_authorized": False,
    }

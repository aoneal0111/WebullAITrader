"""PR163 proposed internal simulator recovery protocol (non-executable).

This finite-state checklist is a *review artifact*, never a trading lease.
Historical simulator STOP intents have unknown provenance. A human approval
alone, a passing test, or this report cannot authorize broker/PAPER mutation.
"""
from __future__ import annotations

from collections.abc import Mapping

POLICY = "PRESERVE_AND_EXCLUDE_FROM_ACTIVE_RECOVERY"
PHASES = (
    "VERIFY_SOURCE_IDENTITY",
    "VERIFY_ACTIVE_CAMPAIGN_FLATNESS",
    "VERIFY_DISPOSABLE_HISTORY_ISOLATION",
    "RETAIN_UNRESOLVED_HISTORICAL_EVIDENCE",
    "REVIEW_STOP_CLAIM_UNCERTAINTY",
    "DEFINE_INDEPENDENT_MUTATION_LEASE",
    "VERIFY_PRE_MUTATION_STARTUP_SEQUENCE",
)


def evaluate_recovery_protocol(
    *, release: Mapping[str, object],
    journal: Mapping[str, object],
) -> dict[str, object]:
    """Classify completed offline prerequisites without changing runtime state."""
    verified = (
        release.get("mode") == "PR163_FINAL_OFFLINE_RELEASE_GATE"
        and release.get("active_campaign_verified_flat") is True
        and release.get("disposable_copy_isolated") is True
        and release.get("historical_orders_marked_terminal") is False
        and release.get("stop_claims_reconstructed") is False
        and release.get("proposed_historical_handling") == POLICY
        and release.get("read_only_diagnostic_completed") is True
        and release.get("operational_start_authorized") is False
        and release.get("paper_entries_authorized") is False
        and release.get("order_mutations_authorized") is False
        and release.get("merge_authorized") is False
        and journal.get("mode") == "PR163_EXECUTION_JOURNAL_QUERY_ONLY"
        and type(journal.get("pending_mutation_count")) is int
        and journal["pending_mutation_count"] == 0
    )
    completed = PHASES[:3] if verified else ()
    blockers = []
    if not verified:
        blockers.append("OFFLINE_IDENTITY_OR_ISOLATION_EVIDENCE_UNVERIFIED")
    if release.get("historical_simulator_records_need_disposition") is not False:
        blockers.append("HISTORICAL_RECORDS_RETAINED_PENDING_APPROVED_DISPOSITION")
    blockers.extend((
        "HISTORICAL_STOP_PROVENANCE_UNATTESTED",
        "INDEPENDENT_MUTATION_LEASE_NOT_IMPLEMENTED",
        "OPERATIONAL_STARTUP_SEQUENCE_NOT_VALIDATED",
        "OPERATOR_APPROVED_PROTOCOL_NOT_ESTABLISHED",
    ))
    return {
        "mode": "PR163_SIMULATOR_PROTOCOL_DRAFT_ONLY",
        "proposed_policy": POLICY,
        "phases": PHASES,
        "offline_prerequisites_verified": verified,
        "completed_phases": completed,
        "next_phase": PHASES[len(completed)],
        "issues": tuple(dict.fromkeys(blockers)),
        "historical_orders_status_unchanged": True,
        "historical_stop_claims_attested": False,
        "protocol_approved": False,
        "mutation_lease_issued": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "order_mutations_authorized": False,
        "merge_authorized": False,
    }

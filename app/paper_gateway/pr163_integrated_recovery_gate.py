"""PR163 integrated PAPER recovery decision, explicitly non-authorizing.

Join independent *read-only* evidence domains without conflating Atlas's local
PAPER simulator with Webull's sandbox. Existing broker category/count reports
are insufficient to attest individual order acknowledgements or STOP history.
No input can unlock an order path; unknown evidence always blocks.
"""
from __future__ import annotations

from collections.abc import Mapping

SIMULATOR = "ATLAS_INTERNAL_PAPER_SIMULATOR"
HISTORICAL_POLICY = "PRESERVE_AND_EXCLUDE_FROM_ACTIVE_RECOVERY"


def assess_integrated_recovery_safety(
    *, release: Mapping[str, object],
    protocol: Mapping[str, object],
    journal: Mapping[str, object],
    broker: Mapping[str, object],
    intent: Mapping[str, object] | None = None,
) -> dict[str, object]:
    issues: list[str] = []
    if (release.get("mode") != "PR163_FINAL_OFFLINE_RELEASE_GATE"
        or release.get("active_campaign_verified_flat") is not True
        or release.get("disposable_copy_isolated") is not True
        or release.get("read_only_diagnostic_completed") is not True
        or release.get("proposed_historical_handling") != HISTORICAL_POLICY
        or release.get("historical_orders_marked_terminal") is not False
        or release.get("stop_claims_reconstructed") is not False):
        issues.append("ACTIVE_SIMULATOR_ISOLATION_UNVERIFIED")

    if (protocol.get("mode") != "PR163_SIMULATOR_PROTOCOL_DRAFT_ONLY"
        or protocol.get("offline_prerequisites_verified") is not True
        or protocol.get("proposed_policy") != HISTORICAL_POLICY):
        issues.append("RECOVERY_PROTOCOL_OFFLINE_EVIDENCE_UNVERIFIED")

    if (journal.get("mode") != "PR163_EXECUTION_JOURNAL_QUERY_ONLY"
        or type(journal.get("pending_mutation_count")) is not int
        or journal["pending_mutation_count"] != 0):
        issues.append("PENDING_OR_UNKNOWN_EXECUTION_MUTATIONS")

    if (release.get("historical_simulator_records_need_disposition") is not False
        or protocol.get("historical_stop_claims_attested") is not True):
        issues.append("HISTORICAL_STOP_AND_ORDER_QUARANTINE_UNRESOLVED")

    # The optional Webull GET report is an entirely different evidence
    # domain from the internal simulator. Its counts are never order-level
    # proof, and absence must never be treated as an empty order book.
    if (broker.get("mode") != "PR163_CROSS_SOURCE_READ_ONLY_COMPARISON"
        or broker.get("account_inventory_authoritative") is not True
        or broker.get("order_status_freshness_verified") is not True
        or broker.get("stop_coverage_verified") is not True):
        issues.append("AUTHENTICATED_FRESH_BROKER_ORDER_EVIDENCE_UNAVAILABLE")

    if (not isinstance(intent, Mapping)
        or intent.get("state") not in ("ACKNOWLEDGED", "VERIFIED_REJECTED")
        or intent.get("automatic_retry_authorized") is not False
        or intent.get("broker_dispatch_performed") is not False):
        issues.append("UNCERTAIN_OR_UNVERIFIED_MUTATION_INTENT")

    # Explicitly require currently unimplemented independent components,
    # not merely a caller assertion that the test simulations passed.
    issues.extend((
        "INDEPENDENT_ACKNOWLEDGEMENT_ADAPTER_NOT_IMPLEMENTED",
        "PRODUCTION_MUTATION_LEASE_NOT_IMPLEMENTED",
        "BROKER_DISPATCH_REVOCATION_BARRIER_NOT_VALIDATED",
        "OPERATIONAL_STARTUP_REMAINS_HARD_BLOCKED",
    ))
    for evidence in (release, protocol, broker):
        if (evidence.get("operational_start_authorized") is not False
            or evidence.get("order_mutations_authorized") is not False):
            issues.append("UPSTREAM_AUTHORIZATION_CLAIM_REJECTED")
            break

    return {
        "mode": "PR163_INTEGRATED_RECOVERY_READINESS_NONAUTHORIZING",
        "issues": tuple(dict.fromkeys(issues)),
        "simulator_history_policy": HISTORICAL_POLICY,
        "offline_simulator_isolation_verified": (
            "ACTIVE_SIMULATOR_ISOLATION_UNVERIFIED" not in issues
        ),
        "independent_broker_ack_attested": False,
        "historical_stop_dispatch_attested": False,
        "mutation_lease_issued": False,
        "order_mutations_authorized": False,
        "paper_entries_authorized": False,
        "operational_start_authorized": False,
        "live_trading_enabled": False,
        "merge_authorized": False,
    }

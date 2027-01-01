"""PR163 consolidated recovery gate is fail closed in every evidence domain."""
from copy import deepcopy

import pytest

from app.paper_gateway.pr163_integrated_recovery_gate import (
    assess_integrated_recovery_safety as assess,
)


def evidence():
    release = {
        "mode": "PR163_FINAL_OFFLINE_RELEASE_GATE",
        "active_campaign_verified_flat": True,
        "disposable_copy_isolated": True,
        "read_only_diagnostic_completed": True,
        "proposed_historical_handling": "PRESERVE_AND_EXCLUDE_FROM_ACTIVE_RECOVERY",
        "historical_orders_marked_terminal": False,
        "stop_claims_reconstructed": False,
        "historical_simulator_records_need_disposition": False,
        "operational_start_authorized": False,
        "order_mutations_authorized": False,
    }
    protocol = {
        "mode": "PR163_SIMULATOR_PROTOCOL_DRAFT_ONLY",
        "offline_prerequisites_verified": True,
        "proposed_policy": "PRESERVE_AND_EXCLUDE_FROM_ACTIVE_RECOVERY",
        "historical_stop_claims_attested": True,
        "operational_start_authorized": False,
        "order_mutations_authorized": False,
    }
    journal = {
        "mode": "PR163_EXECUTION_JOURNAL_QUERY_ONLY",
        "pending_mutation_count": 0,
    }
    broker = {
        "mode": "PR163_CROSS_SOURCE_READ_ONLY_COMPARISON",
        "account_inventory_authoritative": True,
        "order_status_freshness_verified": True,
        "stop_coverage_verified": True,
        "operational_start_authorized": False,
        "order_mutations_authorized": False,
    }
    intent = {
        "state": "ACKNOWLEDGED",
        "automatic_retry_authorized": False,
        "broker_dispatch_performed": False,
    }
    return dict(release=release, protocol=protocol, journal=journal,
                broker=broker, intent=intent)


def denied(report):
    for flag in (
        "independent_broker_ack_attested", "historical_stop_dispatch_attested",
        "mutation_lease_issued", "order_mutations_authorized",
        "operational_start_authorized", "paper_entries_authorized",
        "live_trading_enabled", "merge_authorized",
    ):
        assert report[flag] is False


def test_even_fully_claimed_simulated_evidence_never_grants_authority():
    report = assess(**evidence())
    denied(report)
    assert "INDEPENDENT_ACKNOWLEDGEMENT_ADAPTER_NOT_IMPLEMENTED" in report["issues"]
    assert "PRODUCTION_MUTATION_LEASE_NOT_IMPLEMENTED" in report["issues"]
    assert "BROKER_DISPATCH_REVOCATION_BARRIER_NOT_VALIDATED" in report["issues"]


@pytest.mark.parametrize("field,value", [
    ("active_campaign_verified_flat", False),
    ("disposable_copy_isolated", None),
    ("read_only_diagnostic_completed", False),
    ("stop_claims_reconstructed", True),
    ("historical_orders_marked_terminal", True),
    ("proposed_historical_handling", "MARK_TERMINAL"),
])
def test_simulator_evidence_and_historical_fabrication_rejected(field, value):
    packet = evidence()
    packet["release"][field] = value
    report = assess(**packet)
    denied(report)
    assert "ACTIVE_SIMULATOR_ISOLATION_UNVERIFIED" in report["issues"]


@pytest.mark.parametrize("value", [True, None, "false"])
def test_historical_stop_claims_unattested_remain_blocked(value):
    packet = evidence()
    packet["protocol"]["historical_stop_claims_attested"] = value
    # True alone cannot supply independent evidence.
    report = assess(**packet)
    denied(report)
    if value is not True:
        assert "HISTORICAL_STOP_AND_ORDER_QUARANTINE_UNRESOLVED" in report["issues"]


@pytest.mark.parametrize("pending", [1, -1, None, "0", True])
def test_unknown_pending_mutations_block_integrated_recovery(pending):
    packet = evidence()
    packet["journal"]["pending_mutation_count"] = pending
    report = assess(**packet)
    denied(report)
    assert "PENDING_OR_UNKNOWN_EXECUTION_MUTATIONS" in report["issues"]


@pytest.mark.parametrize("field", [
    "account_inventory_authoritative", "order_status_freshness_verified",
    "stop_coverage_verified",
])
def test_broker_counts_cannot_replace_fresh_authenticated_order_evidence(field):
    packet = evidence()
    packet["broker"][field] = False
    report = assess(**packet)
    denied(report)
    assert "AUTHENTICATED_FRESH_BROKER_ORDER_EVIDENCE_UNAVAILABLE" in report["issues"]


@pytest.mark.parametrize("state", ["PREPARED", "UNCERTAIN", None])
def test_unresolved_intent_remains_blocked(state):
    packet = evidence()
    packet["intent"]["state"] = state
    report = assess(**packet)
    denied(report)
    assert "UNCERTAIN_OR_UNVERIFIED_MUTATION_INTENT" in report["issues"]


def test_original_unverified_evidence_fails_closed():
    report = assess(release={}, protocol={}, journal={}, broker={}, intent=None)
    denied(report)
    assert report["offline_simulator_isolation_verified"] is False


def test_forged_authority_claim_is_rejected():
    packet = evidence()
    packet["broker"]["operational_start_authorized"] = True
    packet["release"]["order_mutations_authorized"] = True
    report = assess(**packet)
    denied(report)
    assert "UPSTREAM_AUTHORIZATION_CLAIM_REJECTED" in report["issues"]


def test_real_review_protocol_with_unattested_stop_stays_blocked():
    from app.paper_gateway.pr163_recovery_protocol import evaluate_recovery_protocol
    packet = evidence()
    # Actual protocol implementation never declares unknown STOP protection
    # attested, regardless of what a synthetic comparison might report.
    packet["protocol"] = evaluate_recovery_protocol(
        release=packet["release"], journal=packet["journal"],
    )
    report = assess(**packet)
    denied(report)
    assert "HISTORICAL_STOP_AND_ORDER_QUARANTINE_UNRESOLVED" in report["issues"]

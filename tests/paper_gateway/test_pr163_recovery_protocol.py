"""The protocol checklist is an offline proposal, not a startup authority."""
from app.paper_gateway.pr163_recovery_protocol import (
    PHASES, POLICY, evaluate_recovery_protocol,
)


def evidence():
    return ({
        "mode": "PR163_FINAL_OFFLINE_RELEASE_GATE",
        "active_campaign_verified_flat": True,
        "disposable_copy_isolated": True,
        "historical_orders_marked_terminal": False,
        "stop_claims_reconstructed": False,
        "proposed_historical_handling": POLICY,
        "read_only_diagnostic_completed": True,
        "historical_simulator_records_need_disposition": True,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "order_mutations_authorized": False,
        "merge_authorized": False,
    }, {
        "mode": "PR163_EXECUTION_JOURNAL_QUERY_ONLY",
        "pending_mutation_count": 0,
    })


def safe(report):
    for field in ("protocol_approved", "mutation_lease_issued",
                  "operational_start_authorized", "paper_entries_authorized",
                  "order_mutations_authorized", "merge_authorized",
                  "historical_stop_claims_attested"):
        assert report[field] is False
    return report


def test_verified_offline_evidence_advances_only_to_history_review():
    release, journal = evidence()
    r = safe(evaluate_recovery_protocol(release=release, journal=journal))
    assert r["offline_prerequisites_verified"] is True
    assert r["completed_phases"] == PHASES[:3]
    assert r["next_phase"] == "RETAIN_UNRESOLVED_HISTORICAL_EVIDENCE"
    assert "HISTORICAL_STOP_PROVENANCE_UNATTESTED" in r["issues"]


def test_missing_source_integrity_cannot_advance():
    release, journal = evidence()
    release["disposable_copy_isolated"] = False
    r = safe(evaluate_recovery_protocol(release=release, journal=journal))
    assert r["completed_phases"] == ()
    assert r["next_phase"] == PHASES[0]


def test_pending_journal_work_blocks_protocol():
    release, journal = evidence()
    journal["pending_mutation_count"] = 1
    r = safe(evaluate_recovery_protocol(release=release, journal=journal))
    assert r["offline_prerequisites_verified"] is False


def test_unauthorized_approval_claim_does_not_unlock():
    release, journal = evidence()
    release["operational_start_authorized"] = True
    r = safe(evaluate_recovery_protocol(release=release, journal=journal))
    assert r["offline_prerequisites_verified"] is False


def test_missing_claims_cannot_be_pretended_restored():
    release, journal = evidence()
    release["stop_claims_reconstructed"] = True
    r = safe(evaluate_recovery_protocol(release=release, journal=journal))
    assert r["offline_prerequisites_verified"] is False


def test_no_trading_or_filesystem_calls():
    from pathlib import Path
    code = Path("app/paper_gateway/pr163_recovery_protocol.py").read_text()
    for token in ("DurablePaperExecutionStore(", "place_order(", "cancel_order(",
                  "connect(", "INSERT INTO", "UPDATE orders", ".post("):
        assert token not in code

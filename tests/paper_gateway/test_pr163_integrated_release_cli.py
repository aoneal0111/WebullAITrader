"""The offline PR163 CLI exposes integrated blockers without authorizing startup."""
import json

from app.paper_gateway import pr163_release_gate as release


def test_cli_includes_unresolved_integrated_blockers(monkeypatch, capsys):
    batch = {
        "mode": "PR163_ONE_BATCH_NONAUTHORIZING_REPORT",
        "evidence_domain": {},
        "local_ledger": {},
        "simulator_recovery_preflight": {},
        "readiness": {"operational_start_authorized": False},
        "journal": {
            "mode": "PR163_EXECUTION_JOURNAL_QUERY_ONLY",
            "pending_mutation_count": 0,
        },
        "broker": {"mode": "BROKER_NOT_REQUESTED"},
        "live_trading_enabled": False,
    }
    assessed = {
        "mode": "PR163_FINAL_OFFLINE_RELEASE_GATE",
        "active_campaign_verified_flat": True,
        "disposable_copy_isolated": True,
        "read_only_diagnostic_completed": True,
        "historical_simulator_records_need_disposition": True,
        "historical_orders_marked_terminal": False,
        "stop_claims_reconstructed": False,
        "proposed_historical_handling": "PRESERVE_AND_EXCLUDE_FROM_ACTIVE_RECOVERY",
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "order_mutations_authorized": False,
        "merge_authorized": False,
    }
    monkeypatch.setattr(release, "collect_pr163_batch", lambda **_: batch)
    monkeypatch.setattr(release, "inspect_disposable_simulator_migration", lambda **_: {})
    monkeypatch.setattr(release, "assess_pr163_release_evidence",
                        lambda **_: dict(assessed))
    exit_code = release.main([
        "--paper-db", "not-opened.sqlite3",
        "--journal-db", "not-opened-journal.sqlite3",
    ])
    assert exit_code == 0  # Evidence completed, NOT trading authorization.
    report = json.loads(capsys.readouterr().out)
    integrated = report["integrated_recovery"]
    assert report["recovery_protocol"]["mutation_lease_issued"] is False
    assert "HISTORICAL_STOP_AND_ORDER_QUARANTINE_UNRESOLVED" in integrated["issues"]
    assert "AUTHENTICATED_FRESH_BROKER_ORDER_EVIDENCE_UNAVAILABLE" in integrated["issues"]
    assert "INDEPENDENT_ACKNOWLEDGEMENT_ADAPTER_NOT_IMPLEMENTED" in integrated["issues"]
    assert integrated["operational_start_authorized"] is False
    assert integrated["order_mutations_authorized"] is False
    assert integrated["merge_authorized"] is False


def test_incomplete_cli_evidence_cannot_report_authorized(monkeypatch, capsys):
    monkeypatch.setattr(
        release, "collect_pr163_batch", lambda **_: {
            "mode": "PR163_ONE_BATCH_NONAUTHORIZING_REPORT",
            "local_ledger": {"active_order_count": None},
            "journal": {"pending_mutation_count": None},
        },
    )
    monkeypatch.setattr(release, "inspect_disposable_simulator_migration", lambda **_: {})
    exit_code = release.main([
        "--paper-db", "not-opened.sqlite3",
        "--journal-db", "not-opened-journal.sqlite3",
    ])
    assert exit_code == 2
    integrated = json.loads(capsys.readouterr().out)["integrated_recovery"]
    assert integrated["offline_simulator_isolation_verified"] is False
    assert integrated["operational_start_authorized"] is False
    assert integrated["order_mutations_authorized"] is False

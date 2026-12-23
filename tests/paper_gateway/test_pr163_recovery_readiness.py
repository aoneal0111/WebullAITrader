"""PR163 combined release diagnostic may never grant a recovery lease."""
from app.paper_gateway.pr163_recovery_readiness import assess_pr163_recovery_readiness as assess


def reports():
    ledger = {
        "mode": "PR163_HISTORICAL_PAPER_LEDGER_QUERY_ONLY",
        "invalid_order_count": 0, "active_order_count": 1605,
        "active_nonterminal_count": 0,
        "active_positive_balance_count": 0, "active_negative_balance_count": 0,
        "historical_nonterminal_count": 2,
        "historical_positive_balance_count": 4,
        "historical_negative_balance_count": 0,
        "legacy_campaign_fallback_count": 50,
    }
    broker = {
        "mode": "PR163_CROSS_SOURCE_READ_ONLY_COMPARISON",
        "issues": ("V3_EMPTY_TERMINAL_CANDIDATE_NOT_AUTHORITATIVE",),
        "account_inventory_authoritative": False,
        "stop_coverage_verified": False,
        "order_status_freshness_verified": False,
    }
    stop = {
        "mode": "PR163_WARRIOR_PAPER_STORE_QUERY_ONLY",
        "issues": ("PAPER_STORE_SCHEMA_UNVERIFIED",),
        "store_identity_verified": False, "claims_reconciled_to_broker": False,
        "stop_coverage_verified": False,
    }
    journal = {"mode": "PR163_EXECUTION_JOURNAL_QUERY_ONLY",
               "mutation_count": 0, "pending_mutation_count": 0}
    return ledger, broker, stop, journal


def run(ledger=None, broker=None, stop=None, journal=None):
    defaults = reports()
    report = assess(
        ledger=defaults[0] if ledger is None else ledger,
        broker=defaults[1] if broker is None else broker,
        stop_store=defaults[2] if stop is None else stop,
        journal=defaults[3] if journal is None else journal,
    )
    for k in ("operational_start_authorized", "paper_entries_authorized",
              "live_trading_enabled", "merge_authorized",
              "order_mutations_authorized", "stop_coverage_verified",
              "broker_inventory_authoritative", "historical_obligations_reconciled"):
        assert report[k] is False
    return report


def test_actual_pr163_evidence_categories_fail_closed():
    r = run()
    for issue in ("HISTORICAL_PAPER_OBLIGATIONS_UNRESOLVED",
                  "LEGACY_CAMPAIGN_PROVENANCE_REQUIRES_REVIEW",
                  "BROKER_INVENTORY_NOT_AUTHORITATIVE",
                  "BROKER_ORDER_STATUS_FRESHNESS_UNVERIFIED",
                  "STOP_CLAIM_STORE_IDENTITY_UNVERIFIED",
                  "OPERATOR_APPROVED_RECOVERY_PROTOCOL_NOT_ESTABLISHED"):
        assert issue in r["issues"]


def test_all_empty_and_all_true_still_no_authorization():
    ledger, broker, stop, journal = reports()
    ledger.update(historical_nonterminal_count=0,
                  historical_positive_balance_count=0,
                  legacy_campaign_fallback_count=0)
    broker.update(issues=(), account_inventory_authoritative=True,
                  stop_coverage_verified=True, order_status_freshness_verified=True)
    stop.update(store_identity_verified=True, claims_reconciled_to_broker=True,
                stop_coverage_verified=True)
    r = run(ledger, broker, stop, journal)
    assert r["issues"] == (
        "EXECUTION_JOURNAL_BROKER_BINDING_UNVERIFIED",
        "OPERATOR_APPROVED_RECOVERY_PROTOCOL_NOT_ESTABLISHED",
    )


def test_invalid_or_unknown_counts_never_clear_ledger_blocker():
    ledger, broker, stop, journal = reports()
    for invalid in (-1, True, None, "0"):
        changed = {**ledger, "active_nonterminal_count": invalid}
        r = run(changed, broker, stop, journal)
        assert "LEDGER_INTEGRITY_OR_COUNTS_UNVERIFIED" in r["issues"]


def test_missing_sources_fail_closed():
    r = run({}, {}, {}, {})
    assert "LEDGER_EVIDENCE_MISSING" in r["issues"]
    assert "BROKER_OBSERVATION_MISSING" in r["issues"]
    assert "STOP_CLAIM_STORE_EVIDENCE_MISSING" in r["issues"]
    assert "EXECUTION_JOURNAL_EVIDENCE_MISSING" in r["issues"]


def test_mutated_active_exposure_keeps_blocker():
    ledger, broker, stop, journal = reports()
    ledger["active_positive_balance_count"] = 1
    assert "ACTIVE_PAPER_EXPOSURE_UNRESOLVED" in run(ledger, broker, stop, journal)["issues"]


def test_no_network_sqlite_or_operational_imports():
    from pathlib import Path
    src = Path("app/paper_gateway/pr163_recovery_readiness.py").read_text()
    for forbidden in ("import sqlite3", "import requests", "DurablePaperExecutionStore",
                      ".post(", "place_order(", "cancel_order(", "open(", "get_response("):
        assert forbidden not in src


def test_pending_journal_mutation_blocks():
    ledger, broker, stop, journal = reports()
    journal["pending_mutation_count"] = 1
    assert "EXECUTION_MUTATIONS_UNRESOLVED" in run(ledger, broker, stop, journal)["issues"]


def test_internal_simulator_history_does_not_become_webull_orders():
    ledger, broker, stop, journal = reports()
    from app.paper_gateway.pr163_recovery_readiness import assess_pr163_recovery_readiness
    domain = {
        "mode": "PR163_PAPER_EVIDENCE_DOMAIN_QUERY_ONLY",
        "internal_simulator_account_verified": True,
    }
    result = assess_pr163_recovery_readiness(
        ledger=ledger, broker=broker, stop_store=stop, journal=journal,
        evidence_domain=domain,
    )
    assert result["evidence_domain"] == "ATLAS_INTERNAL_PAPER_SIMULATOR"
    assert "INTERNAL_SIMULATOR_HISTORICAL_ACCOUNTING_UNRESOLVED" in result["issues"]
    assert "HISTORICAL_PAPER_OBLIGATIONS_UNRESOLVED" not in result["issues"]
    assert "INTERNAL_SIMULATOR_STOP_CLAIM_EVIDENCE_UNRESOLVED" in result["issues"]
    assert "STOP_CLAIMS_NOT_RECONCILED_TO_BROKER" not in result["issues"]
    assert result["operational_start_authorized"] is False
    assert result["merge_authorized"] is False


def test_unverified_domain_fails_closed():
    ledger, broker, stop, journal = reports()
    from app.paper_gateway.pr163_recovery_readiness import assess_pr163_recovery_readiness
    result = assess_pr163_recovery_readiness(
        ledger=ledger, broker=broker, stop_store=stop, journal=journal,
        evidence_domain={"mode": "PR163_PAPER_EVIDENCE_DOMAIN_QUERY_ONLY",
                         "internal_simulator_account_verified": False},
    )
    assert "PAPER_EVIDENCE_DOMAIN_UNVERIFIED" in result["issues"]
    assert result["operational_start_authorized"] is False

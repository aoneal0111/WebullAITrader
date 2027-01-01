"""PR163 simulator disposition can summarize proofs but never authorize trades."""
from app.paper_gateway.pr163_simulator_disposition import (
    assess_simulator_disposition as assess,
)


def evidence():
    domain = {
        "mode": "PR163_PAPER_EVIDENCE_DOMAIN_QUERY_ONLY",
        "classification": "ATLAS_INTERNAL_PAPER_SIMULATOR",
        "internal_simulator_account_verified": True,
    }
    ledger = {
        "mode": "PR163_HISTORICAL_PAPER_LEDGER_QUERY_ONLY",
        "invalid_order_count": 0, "active_order_count": 1605,
        "active_nonterminal_count": 0, "active_positive_balance_count": 0,
        "active_negative_balance_count": 0, "historical_nonterminal_count": 2,
        "historical_positive_balance_count": 4,
        "historical_negative_balance_count": 0, "legacy_campaign_fallback_count": 50,
    }
    preflight = {
        "mode": "PR163_INTERNAL_SIMULATOR_RECOVERY_PREFLIGHT",
        "evidence_domain": "ATLAS_INTERNAL_PAPER_SIMULATOR",
        "historical_records_require_quarantine": True,
        "missing_claim_history_backfilled": False,
        "operational_start_authorized": False,
    }
    migration = {
        "mode": "PR163_DISPOSABLE_SIMULATOR_MIGRATION_ONLY",
        "source_read_only": True, "original_store_modified": False,
        "source_evidence_preserved": True,
        "active_campaign_recovery_isolated": True,
        "temporary_copy_initialized": True,
        "historical_stop_protection_verified": False,
        "missing_claim_history_reconstructed": False,
        "active_order_count": 1605,
    }
    return domain, ledger, preflight, migration


def safe(report):
    for flag in ("operational_start_authorized", "paper_entries_authorized",
                 "order_mutations_authorized", "merge_authorized",
                 "historical_orders_marked_terminal",
                 "historical_stop_claims_reconstructed", "broker_order_lookup_applicable"):
        assert report[flag] is False
    assert report["review_only"] is True
    return report


def test_realistic_ledger_preserves_legacy_history_in_review():
    d, l, p, m = evidence()
    r = safe(assess(domain=d, ledger=l, preflight=p, migration=m))
    assert r["active_campaign_verified_flat"] is True
    assert r["disposable_copy_isolated"] is True
    assert r["historical_simulator_records_need_disposition"] is True
    assert "HISTORICAL_SIMULATOR_RECORDS_REQUIRE_ISOLATION" in r["issues"]
    assert "HISTORICAL_STOP_DISPATCH_PROVENANCE_UNATTESTED" in r["issues"]


def test_broker_account_cannot_masquerade_as_simulator():
    d, l, p, m = evidence()
    d["classification"] = "BROKER_ACCOUNT_ID_MATCH_NOT_ATTESTATION"
    r = safe(assess(domain=d, ledger=l, preflight=p, migration=m))
    assert r["active_campaign_verified_flat"] is False
    assert r["disposable_copy_isolated"] is False
    assert "SIMULATOR_ACCOUNT_ORIGIN_UNVERIFIED" in r["issues"]


def test_unverified_accounting_fails_closed():
    d, l, p, m = evidence()
    l["historical_nonterminal_count"] = None
    r = safe(assess(domain=d, ledger=l, preflight=p, migration=m))
    assert r["disposable_copy_isolated"] is False
    assert r["historical_simulator_records_need_disposition"] is None
    assert "SIMULATOR_ACCOUNTING_INTEGRITY_UNVERIFIED" in r["issues"]


def test_false_migration_proof_does_not_release():
    d, l, p, m = evidence()
    m["source_evidence_preserved"] = False
    r = safe(assess(domain=d, ledger=l, preflight=p, migration=m))
    assert r["disposable_copy_isolated"] is False


def test_bad_active_exposure_blocks_even_with_copy_flag():
    d, l, p, m = evidence()
    l["active_positive_balance_count"] = 1
    r = safe(assess(domain=d, ledger=l, preflight=p, migration=m))
    assert r["active_campaign_verified_flat"] is False
    assert "ACTIVE_SIMULATOR_CAMPAIGN_NOT_FLAT" in r["issues"]


def test_no_operational_trading_imports():
    from pathlib import Path
    src = Path("app/paper_gateway/pr163_simulator_disposition.py").read_text()
    for forbidden in ("place_order(", "cancel_order(", ".post(",
                      "DurablePaperExecutionStore(", "INSERT INTO", "UPDATE orders"):
        assert forbidden not in src

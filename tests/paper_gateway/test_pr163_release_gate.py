"""PR163 offline release gate is permanently fail-closed and input-sensitive."""
from app.paper_gateway.pr163_release_gate import assess_pr163_release_evidence


def fixture():
    return ({
        "mode": "PR163_ONE_BATCH_NONAUTHORIZING_REPORT",
        "evidence_domain": {
            "mode": "PR163_PAPER_EVIDENCE_DOMAIN_QUERY_ONLY",
            "internal_simulator_account_verified": True,
            "classification": "ATLAS_INTERNAL_PAPER_SIMULATOR",
        },
        "local_ledger": {
            "mode": "PR163_HISTORICAL_PAPER_LEDGER_QUERY_ONLY",
            "invalid_order_count": 0, "active_order_count": 1605,
            "active_nonterminal_count": 0, "active_positive_balance_count": 0,
            "active_negative_balance_count": 0, "historical_nonterminal_count": 2,
            "historical_positive_balance_count": 4,
            "historical_negative_balance_count": 0,
            "legacy_campaign_fallback_count": 50,
        },
        "simulator_recovery_preflight": {
            "mode": "PR163_INTERNAL_SIMULATOR_RECOVERY_PREFLIGHT",
            "evidence_domain": "ATLAS_INTERNAL_PAPER_SIMULATOR",
            "historical_records_require_quarantine": True,
            "missing_claim_history_backfilled": False,
            "operational_start_authorized": False,
        },
        "readiness": {"operational_start_authorized": False},
        "journal": {"pending_mutation_count": 0},
        "live_trading_enabled": False,
    }, {
        "mode": "PR163_DISPOSABLE_SIMULATOR_MIGRATION_ONLY",
        "source_read_only": True,
        "original_store_modified": False,
        "source_evidence_preserved": True,
        "active_campaign_recovery_isolated": True,
        "temporary_copy_initialized": True,
        "historical_stop_protection_verified": False,
        "missing_claim_history_reconstructed": False,
        "active_order_count": 1605,
    })


def safe(report):
    assert report["operational_start_authorized"] is False
    assert report["paper_entries_authorized"] is False
    assert report["order_mutations_authorized"] is False
    assert report["merge_authorized"] is False
    assert report["live_trading_enabled"] is False
    return report


def test_known_simulator_remains_blocked_despite_good_isolation():
    batch, migration = fixture()
    report = safe(assess_pr163_release_evidence(batch=batch, migration=migration))
    assert report["active_campaign_verified_flat"] is True
    assert report["disposable_copy_isolated"] is True
    assert report["historical_simulator_records_need_disposition"] is True
    assert "HISTORICAL_STOP_PROVENANCE_UNATTESTED" in report["issues"]
    assert "OPERATIONAL_STARTUP_PROTOCOL_NOT_APPROVED" in report["issues"]


def test_missing_batch_fails_closed():
    report = safe(assess_pr163_release_evidence(batch={}, migration={}))
    assert report["issues"] == ("BATCH_EVIDENCE_UNVERIFIED",)


def test_migration_mismatch_fails_closed():
    batch, migration = fixture()
    migration["active_order_count"] = 1604
    report = safe(assess_pr163_release_evidence(batch=batch, migration=migration))
    assert report["disposable_copy_isolated"] is False


def test_active_exposure_cannot_look_flat():
    batch, migration = fixture()
    batch["local_ledger"]["active_nonterminal_count"] = 1
    report = safe(assess_pr163_release_evidence(batch=batch, migration=migration))
    assert report["active_campaign_verified_flat"] is False


def test_pending_journal_mutation_blocks_even_with_isolation():
    batch, migration = fixture()
    batch["journal"]["pending_mutation_count"] = 1
    report = safe(assess_pr163_release_evidence(batch=batch, migration=migration))
    assert "EXECUTION_JOURNAL_STATE_NOT_FLAT" in report["issues"]


def test_live_flag_not_permitted():
    batch, migration = fixture()
    batch["live_trading_enabled"] = True
    report = safe(assess_pr163_release_evidence(batch=batch, migration=migration))
    assert "LIVE_TRADING_FLAG_UNVERIFIED" in report["issues"]

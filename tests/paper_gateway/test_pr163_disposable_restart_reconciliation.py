"""Offline PR163 restart fencing and uncertain-intent proof, no broker calls."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.paper_gateway.pr163_disposable_restart_reconciliation import (
    DisposableRestartReconciliation,
)


def make(tmp_path):
    lease_dir = tmp_path / "atlas-pr163-lease-integration"
    intent_dir = tmp_path / "atlas-pr163-intent-integration"
    lease_dir.mkdir()
    intent_dir.mkdir()
    coordinator = DisposableRestartReconciliation(
        fence_path=lease_dir / "lease-test.sqlite3",
        intent_path=intent_dir / "intent-test.sqlite3",
    )
    generation = coordinator.fence.invalidate(
        account_id="paper-account",
        campaign_id="campaign-a",
        startup_id="startup-a",
    )
    coordinator.intents.prepare(
        intent_key="stop-1", account_id="paper-account",
        campaign_id="campaign-a", startup_id="startup-a",
    )
    coordinator.intents.mark_dispatch_uncertain(intent_key="stop-1")
    order = {
        "client_order_id": "stop-1", "symbol": "TEST",
        "side": "SELL", "quantity": "10",
    }
    observation = {
        **order, "account_id": "paper-account",
        "campaign_id": "campaign-a", "startup_id": "startup-a",
        "broker_order_id": "synthetic-ack", "status": "ACCEPTED",
    }
    args = dict(
        intent_key="stop-1", expected_generation=generation,
        expected_account_id="paper-account",
        expected_campaign_id="campaign-a",
        expected_startup_id="startup-a",
        expected_order=order, broker_observations=[observation],
    )
    return coordinator, args


def assert_denied(report):
    for key in (
        "independent_broker_ack_attested", "automatic_retry_authorized",
        "mutation_lease_issued", "order_mutations_authorized",
        "operational_start_authorized", "paper_entries_authorized",
        "live_trading_enabled", "merge_authorized",
        "broker_dispatch_performed", "historical_stop_provenance_attested",
    ):
        assert report[key] is False


def test_restarted_matching_disposable_evidence_never_promotes_authority(tmp_path):
    coordinator, args = make(tmp_path)
    restarted = DisposableRestartReconciliation(
        fence_path=coordinator.fence.path,
        intent_path=coordinator.intents.path,
    )
    report = restarted.inspect(**args)
    assert report["synthetic_fields_match"] is True
    assert report["intent_state"] == "UNCERTAIN"
    assert "INDEPENDENT_BROKER_ACK_NOT_ATTESTED" in report["issues"]
    assert_denied(report)
    assert restarted.intents.inspect(intent_key="stop-1")["state"] == "UNCERTAIN"


def test_revoked_generation_invalidates_previous_startup(tmp_path):
    coordinator, args = make(tmp_path)
    coordinator.fence.invalidate(
        account_id="paper-account",
        campaign_id="campaign-b",
        startup_id="startup-b",
    )
    report = coordinator.inspect(**args)
    assert "STALE_STARTUP_GENERATION" in report["issues"]
    assert "FENCE_SCOPE_MISMATCH" in report["issues"]
    assert_denied(report)


@pytest.mark.parametrize("field,value", [
    ("expected_generation", -1),
    ("expected_generation", True),
    ("expected_account_id", "other-account"),
    ("expected_campaign_id", "other-campaign"),
    ("expected_startup_id", "stale-startup"),
    ("intent_key", "not-found"),
    ("broker_observations", []),
])
def test_missing_invalid_or_stale_proofs_are_non_authorizing(tmp_path, field, value):
    coordinator, args = make(tmp_path)
    args[field] = value
    report = coordinator.inspect(**args)
    assert_denied(report)
    assert report["issues"]


def test_concurrent_restart_inspection_never_acknowledges_or_retries(tmp_path):
    coordinator, args = make(tmp_path)
    with ThreadPoolExecutor(max_workers=6) as pool:
        reports = list(pool.map(lambda _: coordinator.inspect(**args), range(12)))
    assert all(report["intent_state"] == "UNCERTAIN" for report in reports)
    assert all(not report["automatic_retry_authorized"] for report in reports)
    assert coordinator.intents.inspect(intent_key="stop-1")["state"] == "UNCERTAIN"


def test_actual_paper_database_is_not_accepted_as_disposable_store(tmp_path):
    with pytest.raises(ValueError, match="DISPOSABLE_LEASE_FENCE_PATH_REQUIRED"):
        DisposableRestartReconciliation(
            fence_path=tmp_path / "paper-execution.sqlite3",
            intent_path=tmp_path / "unrelated.sqlite3",
        )
    assert not (tmp_path / "paper-execution.sqlite3").exists()

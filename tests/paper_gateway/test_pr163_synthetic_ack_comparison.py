"""Synthetic broker-ack fields can never clear an uncertain PR163 intent."""
from copy import deepcopy

import pytest

from app.paper_gateway.pr163_disposable_mutation_intents import (
    DisposableMutationIntentLedger,
)
from app.paper_gateway.pr163_synthetic_ack_comparison import (
    compare_disposable_ack_evidence,
)


def fixture(tmp_path):
    folder = tmp_path / "atlas-pr163-intent-evidence"
    folder.mkdir()
    path = folder / "intent-test.sqlite3"
    ledger = DisposableMutationIntentLedger(path)
    ledger.prepare(
        intent_key="client-123",
        account_id="paper-account",
        campaign_id="campaign-a",
        startup_id="startup-a",
    )
    ledger.mark_dispatch_uncertain(intent_key="client-123")
    intent = ledger.inspect(intent_key="client-123")
    order = {
        "client_order_id": "client-123",
        "symbol": "TEST", "side": "SELL", "quantity": "10",
    }
    observation = {
        **order, "account_id": "paper-account",
        "campaign_id": "campaign-a", "startup_id": "startup-a",
        "broker_order_id": "synthetic-order-1", "status": "ACCEPTED",
    }
    return ledger, intent, order, observation


def check(report):
    assert report["intent_acknowledged"] is False
    assert report["independent_broker_evidence_authenticated"] is False
    assert report["automatic_retry_authorized"] is False
    assert report["order_mutations_authorized"] is False
    assert report["operational_start_authorized"] is False
    assert report["broker_dispatch_performed"] is False


def test_exact_synthetic_match_does_not_clear_uncertain_intent(tmp_path):
    ledger, intent, order, observation = fixture(tmp_path)
    report = compare_disposable_ack_evidence(
        intent=intent, expected_order=order, broker_observations=[observation],
    )
    assert report["synthetic_fields_match"] is True
    assert report["issues"] == ()
    check(report)
    assert ledger.inspect(intent_key="client-123")["state"] == "UNCERTAIN"
    with pytest.raises(RuntimeError, match="INDEPENDENT_ACK_VERIFIER_NOT_IMPLEMENTED"):
        ledger.acknowledge(
            intent_key="client-123", reference="synthetic-order-1",
            verified_external_evidence=True,
        )


@pytest.mark.parametrize("field,value", [
    ("account_id", "different-account"),
    ("campaign_id", "previous-campaign"),
    ("startup_id", "stale-startup"),
    ("symbol", "OTHER"),
    ("side", "BUY"),
    ("quantity", "11"),
    ("broker_order_id", ""),
    ("status", "UNKNOWN"),
])
def test_mismatched_broker_observations_are_rejected(tmp_path, field, value):
    _, intent, order, observation = fixture(tmp_path)
    observation[field] = value
    report = compare_disposable_ack_evidence(
        intent=intent, expected_order=order, broker_observations=[observation],
    )
    assert report["synthetic_fields_match"] is False
    check(report)


@pytest.mark.parametrize("observations", [
    [], None,
    [
        {"client_order_id": "client-123"},
        {"client_order_id": "client-123"},
    ],
])
def test_missing_or_duplicate_evidence_keeps_quarantine(tmp_path, observations):
    _, intent, order, _ = fixture(tmp_path)
    report = compare_disposable_ack_evidence(
        intent=intent, expected_order=order, broker_observations=observations,
    )
    assert report["synthetic_fields_match"] is False
    check(report)


@pytest.mark.parametrize("quantity", ["0", "-1", "NaN", "Infinity"])
def test_invalid_expected_quantity_is_rejected(tmp_path, quantity):
    _, intent, order, observation = fixture(tmp_path)
    order["quantity"] = quantity
    report = compare_disposable_ack_evidence(
        intent=intent, expected_order=order, broker_observations=[observation],
    )
    assert report["synthetic_fields_match"] is False
    check(report)


def test_wrong_intent_status_and_client_id_fail_closed(tmp_path):
    _, intent, order, observation = fixture(tmp_path)
    intent["state"] = "ACKNOWLEDGED"
    order["client_order_id"] = "another-order"
    report = compare_disposable_ack_evidence(
        intent=intent, expected_order=order, broker_observations=[observation],
    )
    assert "UNCERTAIN_INTENT_REQUIRED" in report["issues"]
    assert "EXPECTED_CLIENT_ORDER_ID_MISMATCH" in report["issues"]
    check(report)

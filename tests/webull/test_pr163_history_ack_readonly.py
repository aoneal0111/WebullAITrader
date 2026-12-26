"""SDK history GET diagnostic rejects missing, inconsistent, and unsafe evidence."""
from datetime import date
from types import SimpleNamespace

import pytest

from app.webull.pr163_history_ack_readonly import (
    inspect_sandbox_history_ack_get_only as inspect,
)

ENDPOINT = "https://api.sandbox.webull.com"


def record():
    return {
        "account_id": "paper-account", "client_order_id": "target-1",
        "order_id": "broker-1", "status": "ACCEPTED",
        "symbol": "TEST", "side": "SELL", "quantity": "10",
    }


class HistoryClient:
    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    def get_order_history(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.pages.pop(0)


def run(client, **overrides):
    args = dict(
        endpoint=ENDPOINT, environment="PAPER",
        account_id="paper-account", target_client_order_id="target-1",
        start_date=date(2026, 12, 20), end_date=date(2026, 12, 21),
        trade_client=SimpleNamespace(order_v3=client),
    )
    args.update(overrides)
    return inspect(**args)


def denied(report):
    for flag in (
        "broker_source_authenticated", "order_acknowledged",
        "absence_proven", "automatic_retry_authorized",
        "order_mutations_authorized", "operational_start_authorized",
        "paper_entries_authorized", "broker_dispatch_performed",
    ):
        assert report[flag] is False


def test_consistent_sdk_history_is_never_acknowledgement_authority():
    client = HistoryClient([[record()], [record()]])
    report = run(client)
    assert report["target_record_consistent"] is True
    assert report["target_record_status"] == "ACCEPTED"
    assert report["observation_count"] == 2
    denied(report)
    assert len(client.calls) == 2
    assert all(args == ("paper-account",) for args, _ in client.calls)
    assert all(kwargs["page_size"] == 100 for _, kwargs in client.calls)


@pytest.mark.parametrize("field,value", [
    ("status", "INDETERMINATE"),
    ("quantity", "-1"),
    ("quantity", "NaN"),
    ("account_id", "wrong-account"),
    ("symbol", ""),
    ("side", "HOLD"),
    ("order_id", ""),
])
def test_invalid_history_records_never_clear_uncertainty(field, value):
    item = record()
    item[field] = value
    client = HistoryClient([[item], [item]])
    report = run(client)
    assert report["target_record_consistent"] is False
    denied(report)


def test_missing_target_first_page_does_not_prove_rejection():
    report = run(HistoryClient([[], []]))
    assert report["observation_count"] == 1
    assert "HISTORY_TARGET_UNVERIFIED_OR_AMBIGUOUS" in report["issues"]
    denied(report)


def test_duplicate_target_not_accepted():
    report = run(HistoryClient([[record(), record()]]))
    denied(report)


def test_repeat_conflict_fails_closed():
    changed = record()
    changed["status"] = "FILLED"
    report = run(HistoryClient([[record()], [changed]]))
    assert "HISTORY_REPEATED_OBSERVATIONS_CONFLICT" in report["issues"]
    denied(report)


@pytest.mark.parametrize("overrides", [
    {"environment": "LIVE"},
    {"endpoint": "https://api.webull.com"},
    {"account_id": ""},
    {"target_client_order_id": ""},
    {"end_date": date(2026, 12, 30)},
    {"start_date": date(2026, 12, 22)},
])
def test_invalid_scope_blocks_before_broker_call(overrides):
    client = HistoryClient([[record()]])
    report = run(client, **overrides)
    assert client.calls == []
    assert "SANDBOX_HISTORY_SCOPE_UNVERIFIED" in report["issues"]
    denied(report)


def test_sdk_failure_never_exposes_exception_or_order_details():
    class Broken:
        def get_order_history(self, *args, **kwargs):
            raise RuntimeError("secret-api-token")

    report = run(Broken())
    assert "secret-api-token" not in str(report)
    denied(report)


def test_bounded_pagination_finds_target_beyond_first_history_page():
    first = [
        {
            **record(), "client_order_id": f"other-{index}",
            "order_id": f"broker-{index}",
        }
        for index in range(100)
    ]
    client = HistoryClient([first, [record()], first, [record()]])
    report = run(client, expected_order={
        "client_order_id": "target-1", "symbol": "TEST",
        "side": "SELL", "quantity": "10",
    })
    assert report["target_record_consistent"] is True
    assert report["page_count"] == 4
    assert len(client.calls) == 4
    assert client.calls[1][1]["last_client_order_id"] == "other-99"
    assert client.calls[3][1]["last_client_order_id"] == "other-99"
    denied(report)


@pytest.mark.parametrize("field,value", [
    ("symbol", "OTHER"), ("side", "BUY"),
    ("quantity", "11"), ("quantity", "NaN"),
])
def test_expected_order_mismatch_never_attests_ack(field, value):
    expected = {
        "client_order_id": "target-1", "symbol": "TEST",
        "side": "SELL", "quantity": "10",
    }
    if field == "quantity" and value == "NaN":
        expected["quantity"] = value
    else:
        incorrect = record()
        incorrect[field] = value
        report = run(HistoryClient([[incorrect]]), expected_order=expected)
        assert "HISTORY_EXPECTED_ORDER_MISMATCH" in report["issues"]
        denied(report)
        return
    client = HistoryClient([[record()]])
    report = run(client, expected_order=expected)
    assert client.calls == []
    assert "SANDBOX_HISTORY_SCOPE_UNVERIFIED" in report["issues"]
    denied(report)


def test_full_page_without_terminal_confirmation_never_proves_ack():
    first = [
        {**record(), "client_order_id": f"other-{index}"}
        for index in range(100)
    ]
    # Even a valid target on the initial full page cannot be treated as
    # a complete history observation when subsequent pagination is absent.
    first[0] = record()
    report = run(HistoryClient([first, RuntimeError("missing page")]))
    assert report["target_record_consistent"] is False
    denied(report)


def test_cross_account_unrelated_history_row_blocks_comparison():
    unrelated = {**record(), "client_order_id": "other-1",
                 "account_id": "different-account"}
    report = run(HistoryClient([[unrelated, record()]]))
    assert "HISTORY_ROW_ACCOUNT_UNVERIFIED" in report["issues"]
    denied(report)


def test_duplicate_history_row_rejected_across_full_page_boundary():
    first = [
        {**record(), "client_order_id": f"other-{index}"}
        for index in range(100)
    ]
    report = run(HistoryClient([first, [first[-1], record()]]))
    assert "HISTORY_DUPLICATE_CLIENT_ORDER_ID" in report["issues"]
    denied(report)


def test_unrelated_order_change_breaks_whole_account_history_consistency():
    other = {**record(), "client_order_id": "other-1", "order_id": "other-broker"}
    changed = {**other, "status": "FILLED"}
    report = run(HistoryClient([
        [record(), other],
        [record(), changed],
    ]))
    assert "HISTORY_ACCOUNT_SNAPSHOT_CHANGED" in report["issues"]
    assert report["target_record_consistent"] is False
    denied(report)


def test_missing_identity_on_unrelated_order_blocks_snapshot_proof():
    other = {**record(), "client_order_id": "other-1", "order_id": None}
    report = run(HistoryClient([[record(), other]]))
    assert "HISTORY_ROW_IDENTITY_UNVERIFIED" in report["issues"]
    denied(report)


def test_history_order_reordering_does_not_fake_snapshot_change():
    other = {**record(), "client_order_id": "other-1", "order_id": "other-broker"}
    report = run(HistoryClient([
        [record(), other],
        [other, record()],
    ]))
    assert report["target_record_consistent"] is True
    denied(report)


def test_unrelated_order_missing_in_second_observation_is_inconsistent():
    other = {**record(), "client_order_id": "other-1", "order_id": "other-broker"}
    report = run(HistoryClient([
        [record(), other],
        [record()],
    ]))
    assert "HISTORY_ACCOUNT_SNAPSHOT_CHANGED" in report["issues"]
    denied(report)

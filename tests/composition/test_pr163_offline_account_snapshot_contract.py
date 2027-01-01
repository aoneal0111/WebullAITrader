"""Synthetic PR163 snapshot contract tests: no broker, filesystem or orders."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.composition.paper_account_snapshot_contract import (
    OfflineAccountSnapshot,
    SnapshotPosition,
    SnapshotWorkingOrder,
    classify_offline_snapshot,
)

NOW = datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc)


def _snapshot(**changes):
    fields = dict(
        account_ref="paper-account-test",
        environment="PAPER",
        snapshot_id="synthetic-snapshot-001",
        captured_at=NOW - timedelta(seconds=2),
        positions_complete=True,
        working_orders_complete=True,
        positions_page_count=1,
        working_orders_page_count=1,
        positions=(SnapshotPosition("PMI", "25"),),
        working_orders=(
            SnapshotWorkingOrder("synthetic-stop-01", "PMI", "SELL",
                                 "STOP", "25", "synthetic-lifecycle-01"),
        ),
        source="ACCOUNT_READ_ONLY_EXPORT",
    )
    fields.update(changes)
    return OfflineAccountSnapshot(**fields)


def _inspect(snapshot):
    return classify_offline_snapshot(
        snapshot, expected_account_ref="paper-account-test", evaluated_at=NOW,
    )


def test_consistent_offline_export_never_grants_authority():
    report = _inspect(_snapshot())
    assert report["evidence_contract_consistent"] is True
    assert report["issues"] == ()
    assert report["position_records"] == 1
    assert report["working_order_records"] == 1
    assert report["authoritative_account_inventory_verified"] is False
    assert report["broker_order_ownership_verified"] is False
    assert report["order_mutations_authorized"] is False
    assert report["operational_start_authorized"] is False
    assert report["paper_entries_authorized"] is False


@pytest.mark.parametrize("changes,expected", [
    ({"account_ref": "other"}, "ACCOUNT_BINDING_UNVERIFIED"),
    ({"account_ref": ""}, "ACCOUNT_BINDING_UNVERIFIED"),
    ({"environment": "LIVE"}, "PAPER_ENVIRONMENT_UNVERIFIED"),
    ({"snapshot_id": ""}, "SNAPSHOT_ID_MISSING"),
    ({"source": "LOCAL_ORDER_BOOK"}, "SNAPSHOT_PROVENANCE_UNVERIFIED"),
    ({"captured_at": NOW - timedelta(minutes=1)}, "SNAPSHOT_STALE_OR_FUTURE"),
    ({"captured_at": NOW + timedelta(seconds=1)}, "SNAPSHOT_STALE_OR_FUTURE"),
    ({"captured_at": NOW.replace(tzinfo=None)}, "SNAPSHOT_CLOCK_UNVERIFIED"),
    ({"positions_complete": False}, "POSITIONS_PAGINATION_INCOMPLETE"),
    ({"working_orders_complete": False}, "WORKING_ORDERS_PAGINATION_INCOMPLETE"),
    ({"positions_page_count": 0}, "POSITIONS_PAGINATION_INCOMPLETE"),
    ({"working_orders_page_count": 0}, "WORKING_ORDERS_PAGINATION_INCOMPLETE"),
    ({"positions": (SnapshotPosition("PMI", "25"),
                    SnapshotPosition("PMI", "25"))}, "DUPLICATE_POSITION_SYMBOL"),
    ({"positions": (SnapshotPosition("PMI", "NaN"),)}, "POSITION_RECORD_INVALID"),
    ({"positions": (SnapshotPosition("", "25"),)}, "POSITION_RECORD_INVALID"),
    ({"working_orders": (
        SnapshotWorkingOrder("same", "PMI", "SELL", "STOP", "25", "life"),
        SnapshotWorkingOrder("same", "PMI", "SELL", "STOP", "25", "life"),
    )}, "DUPLICATE_WORKING_ORDER_ID"),
    ({"working_orders": (
        SnapshotWorkingOrder("id1", "PMI", "BUY", "STOP", "25", "life"),
    )}, "STOP_ORDER_SIDE_INVALID"),
    ({"working_orders": (
        SnapshotWorkingOrder("id1", "PMI", "SELL", "STOP", "0", "life"),
    )}, "WORKING_ORDER_RECORD_INVALID"),
    ({"working_orders": (
        SnapshotWorkingOrder("id1", "PMI", "SELL", "STOP", "-3", "life"),
    )}, "WORKING_ORDER_RECORD_INVALID"),
    ({"working_orders": (
        SnapshotWorkingOrder("id1", "PMI", "SELL", "STOP", "25", ""),
    )}, "WORKING_ORDER_RECORD_INVALID"),
])
def test_missing_invalid_or_conflicting_evidence_fails_closed(changes, expected):
    report = _inspect(_snapshot(**changes))
    assert report["evidence_contract_consistent"] is False
    assert expected in report["issues"]
    assert report["operational_start_authorized"] is False
    assert report["paper_entries_authorized"] is False
    assert report["order_mutations_authorized"] is False


def test_empty_but_complete_export_still_not_authoritative():
    report = _inspect(_snapshot(positions=(), working_orders=()))
    assert report["evidence_contract_consistent"] is True
    assert report["operational_start_authorized"] is False


def test_naive_evaluation_clock_is_rejected():
    report = classify_offline_snapshot(
        _snapshot(), expected_account_ref="paper-account-test",
        evaluated_at=NOW.replace(tzinfo=None),
    )
    assert "SNAPSHOT_CLOCK_UNVERIFIED" in report["issues"]
    assert report["operational_start_authorized"] is False

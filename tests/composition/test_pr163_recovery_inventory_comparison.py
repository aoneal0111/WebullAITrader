"""PR163 synthetic recovery inventory comparison: no account connection."""
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from app.composition.paper_account_snapshot_contract import (
    OfflineAccountSnapshot, SnapshotPosition, SnapshotWorkingOrder,
)
from app.composition.paper_recovery_inventory_comparison import (
    LocalRecoveryPosition, LocalRecoveryStop, review_offline_recovery_inventory,
)

NOW = datetime(2026, 12, 22, 23, 0, tzinfo=timezone.utc)


def _snapshot(**changes):
    values = dict(
        account_ref="synthetic-paper", environment="PAPER",
        snapshot_id="fixture-01", captured_at=NOW,
        positions_complete=True, working_orders_complete=True,
        positions_page_count=1, working_orders_page_count=1,
        positions=(SnapshotPosition("PMI", "25"),),
        working_orders=(SnapshotWorkingOrder(
            "stop-01", "PMI", "SELL", "STOP", "25", "life-01",
        ),),
        source="ACCOUNT_READ_ONLY_EXPORT",
    )
    values.update(changes)
    return OfflineAccountSnapshot(**values)


def _review(**changes):
    values = dict(
        snapshot=_snapshot(),
        local_positions=(LocalRecoveryPosition("PMI", "25"),),
        local_stops=(LocalRecoveryStop(
            "stop-01", "PMI", "25", "life-01",
        ),),
        snapshot_contract_consistent=True,
    )
    values.update(changes)
    return review_offline_recovery_inventory(**values)


def test_exact_synthetic_stop_agreement_never_authorizes():
    result = _review()
    assert result["closed_world_evidence_consistent"] is True
    assert result["issues"] == ()
    assert result["account_source_authenticated"] is False
    assert result["order_ownership_authoritative"] is False
    assert result["order_mutations_authorized"] is False
    assert result["operational_start_authorized"] is False
    assert result["paper_entries_authorized"] is False


@pytest.mark.parametrize("changes,issue", [
    ({"snapshot_contract_consistent": False}, "ACCOUNT_CONTRACT_NOT_ESTABLISHED"),
    ({"snapshot": None}, "ACCOUNT_SNAPSHOT_MISSING"),
    ({"snapshot": _snapshot(source="UNVERIFIED_OFFLINE_EXPORT")}, "ACCOUNT_EXPORT_NOT_VERIFIED"),
    ({"snapshot": _snapshot(positions_complete=False)}, "ACCOUNT_EXPORT_NOT_VERIFIED"),
    ({"snapshot": _snapshot(positions=())}, "POSITION_SCOPE_DIFFERENCE"),
    ({"local_positions": ()}, "POSITION_SCOPE_DIFFERENCE"),
    ({"local_positions": (LocalRecoveryPosition("PMI", "24"),)}, "POSITION_QUANTITY_DIFFERENCE"),
    ({"snapshot": _snapshot(positions=(SnapshotPosition("PMI", "NaN"),))}, "POSITION_QUANTITY_INVALID"),
    ({"snapshot": _snapshot(working_orders=())}, "STOP_OWNERSHIP_OR_QUANTITY_DIFFERENCE"),
    ({"snapshot": _snapshot(working_orders=(
        SnapshotWorkingOrder("different", "PMI", "SELL", "STOP", "25", "life-01"),
    ))}, "STOP_OWNERSHIP_OR_QUANTITY_DIFFERENCE"),
    ({"snapshot": _snapshot(working_orders=(
        SnapshotWorkingOrder("stop-01", "PMI", "SELL", "STOP", "20", "life-01"),
    ))}, "POSITION_STOP_COVERAGE_MISMATCH"),
    ({"snapshot": _snapshot(working_orders=(
        SnapshotWorkingOrder("stop-01", "PMI", "SELL", "STOP", "25", "different"),
    ))}, "STOP_OWNERSHIP_OR_QUANTITY_DIFFERENCE"),
    ({"snapshot": _snapshot(working_orders=(
        SnapshotWorkingOrder("stop-01", "PMI", "BUY", "STOP", "25", "life-01"),
    ))}, "STOP_SIDE_INVALID"),
    ({"snapshot": _snapshot(working_orders=(
        SnapshotWorkingOrder("stop-01", "PMI", "SELL", "STOP", "25", "life-01"),
        SnapshotWorkingOrder("target-01", "PMI", "SELL", "FIRST_TARGET", "12", "life-01"),
    ))}, "NON_STOP_WORKING_ORDERS_REQUIRE_REVIEW"),
    ({"snapshot": _snapshot(working_orders=(
        SnapshotWorkingOrder("stop-01", "PMI", "SELL", "STOP", "25", "life-01"),
        SnapshotWorkingOrder("stop-02", "PMI", "SELL", "STOP", "25", "life-02"),
    ))}, "POSITION_STOP_COVERAGE_MISMATCH"),
    ({"local_stops": (LocalRecoveryStop("stop-01", "PMI", "20", "life-01"),)}, "STOP_OWNERSHIP_OR_QUANTITY_DIFFERENCE"),
    ({"snapshot": _snapshot(positions=(SnapshotPosition("PMI", "0"),))}, "FLAT_POSITION_HAS_STOP"),
    ({"snapshot": _snapshot(positions=(SnapshotPosition("GDC", "25"),))}, "ORPHAN_STOP_WITHOUT_POSITION"),
])
def test_missing_or_disputed_inventory_remains_blocked(changes, issue):
    report = _review(**changes)
    assert issue in report["issues"]
    assert report["closed_world_evidence_consistent"] is False
    assert report["order_mutations_authorized"] is False
    assert report["operational_start_authorized"] is False
    assert report["paper_entries_authorized"] is False


def test_empty_explicitly_flat_inventory_does_not_grant_start():
    result = _review(
        snapshot=_snapshot(positions=(), working_orders=()),
        local_positions=(), local_stops=(),
    )
    assert result["closed_world_evidence_consistent"] is True
    assert result["account_source_authenticated"] is False
    assert result["operational_start_authorized"] is False

"""Synthetic receipt tests; neither network nor executable order ports."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.composition.paper_account_export_adapter import OfflineExportPage
from app.composition.paper_account_snapshot_contract import (
    SnapshotPosition, SnapshotWorkingOrder,
)
from app.composition.paper_export_receipt import (
    OfflineExportReceipt, _digest_pages, compare_offline_export_receipt,\n    review_offline_export_bundle,
)

NOW = datetime(2026, 12, 22, 21, 0, tzinfo=timezone.utc)


def _pages():
    common = dict(
        account_ref="synthetic-paper",
        environment="PAPER",
        snapshot_id="synthetic-snapshot",
        captured_at=NOW - timedelta(seconds=2),
        page_number=1,
        total_pages=1,
        next_page_number=None,
    )
    positions = (OfflineExportPage(
        **common, records=(SnapshotPosition("PMI", "25"),),
    ),)
    orders = (OfflineExportPage(
        **common, records=(SnapshotWorkingOrder(
            "stop-01", "PMI", "SELL", "STOP", "25", "life-01",
        ),),
    ),)
    return positions, orders


def _receipt(positions, orders):
    return OfflineExportReceipt(
        account_ref="synthetic-paper",
        environment="PAPER",
        snapshot_id="synthetic-snapshot",
        captured_at=NOW - timedelta(seconds=2),
        position_pages=1,
        order_pages=1,
        position_digest=_digest_pages(positions, position=True),
        order_digest=_digest_pages(orders, position=False),
        position_collection_complete=True,
        order_collection_complete=True,
        collector_kind="OFFLINE_READ_ONLY_EXPORT",
    )


def _compare(receipt=None, positions=None, orders=None):
    baseline_positions, baseline_orders = _pages()
    positions = baseline_positions if positions is None else positions
    orders = baseline_orders if orders is None else orders
    if receipt is None:
        receipt = _receipt(baseline_positions, baseline_orders)
    return compare_offline_export_receipt(
        receipt=receipt,
        position_pages=positions,
        order_pages=orders,
        expected_account_ref="synthetic-paper",
    )


def test_matching_receipt_never_confers_authority():
    report = _compare()
    assert report["receipt_integrity_consistent"] is True
    assert report["issues"] == ()
    assert report["source_authenticity_verified"] is False
    assert report["account_inventory_authoritative"] is False
    assert report["order_ownership_verified"] is False
    assert report["order_mutations_authorized"] is False
    assert report["operational_start_authorized"] is False
    assert report["paper_entries_authorized"] is False


@pytest.mark.parametrize("field,value,issue", [
    ("account_ref", "other-account", "RECEIPT_ACCOUNT_MISMATCH"),
    ("environment", "LIVE", "RECEIPT_ENVIRONMENT_MISMATCH"),
    ("snapshot_id", "", "RECEIPT_IDENTITY_INVALID"),
    ("collector_kind", "UNVERIFIED", "RECEIPT_COLLECTOR_UNVERIFIED"),
    ("position_collection_complete", False, "RECEIPT_POSITIONS_INCOMPLETE"),
    ("order_collection_complete", False, "RECEIPT_ORDERS_INCOMPLETE"),
    ("position_pages", 2, "RECEIPT_POSITION_PAGE_COUNT_MISMATCH"),
    ("order_pages", 0, "RECEIPT_ORDER_PAGE_COUNT_MISMATCH"),
    ("position_digest", "0" * 64, "RECEIPT_POSITION_DIGEST_MISMATCH"),
    ("order_digest", "0" * 64, "RECEIPT_ORDER_DIGEST_MISMATCH"),
])
def test_bad_receipt_fields_are_blocked(field, value, issue):
    positions, orders = _pages()
    receipt = replace(_receipt(positions, orders), **{field: value})
    report = _compare(receipt=receipt)
    assert report["receipt_integrity_consistent"] is False
    assert issue in report["issues"]
    assert report["operational_start_authorized"] is False


def test_tampered_position_quantity_detected():
    positions, orders = _pages()
    altered = (replace(positions[0], records=(SnapshotPosition("PMI", "26"),)),)
    report = _compare(receipt=_receipt(positions, orders), positions=altered)
    assert "RECEIPT_POSITION_DIGEST_MISMATCH" in report["issues"]


def test_tampered_stop_lifecycle_detected():
    positions, orders = _pages()
    altered = (replace(orders[0], records=(replace(
        orders[0].records[0], lifecycle_id="other",
    ),)),)
    report = _compare(receipt=_receipt(positions, orders), orders=altered)
    assert "RECEIPT_ORDER_DIGEST_MISMATCH" in report["issues"]


def test_different_page_timestamp_detected():
    positions, orders = _pages()
    altered = (replace(orders[0], captured_at=NOW),)
    report = _compare(receipt=_receipt(positions, orders), orders=altered)
    assert "RECEIPT_ORDER_IDENTITY_MISMATCH" in report["issues"]


def test_no_pages_fail_closed():
    report = _compare(positions=(), orders=())
    assert "RECEIPT_POSITION_PAGE_COUNT_MISMATCH" in report["issues"]
    assert "RECEIPT_ORDER_PAGE_COUNT_MISMATCH" in report["issues"]
    assert report["operational_start_authorized"] is False


def test_unexpected_record_type_fails_closed():
    positions, orders = _pages()
    altered = (replace(positions[0], records=("invalid",)),)
    report = _compare(receipt=_receipt(positions, orders), positions=altered)
    assert "RECEIPT_POSITION_FORMAT_INVALID" in report["issues"]


def test_bundle_requires_receipt_before_pagination_review():
    positions, orders = _pages()
    receipt = replace(_receipt(positions, orders), position_digest="0" * 64)
    report = review_offline_export_bundle(
        receipt=receipt, position_pages=positions, order_pages=orders,
        expected_account_ref="synthetic-paper", evaluated_at=NOW,
    )
    assert report["snapshot"] is None
    assert "RECEIPT_POSITION_DIGEST_MISMATCH" in report["issues"]
    assert report["offline_evidence_consistent"] is False
    assert report["operational_start_authorized"] is False


def test_matching_receipt_cannot_upgrade_export_source():
    positions, orders = _pages()
    report = review_offline_export_bundle(
        receipt=_receipt(positions, orders),
        position_pages=positions, order_pages=orders,
        expected_account_ref="synthetic-paper", evaluated_at=NOW,
    )
    assert report["snapshot"] is not None
    assert report["snapshot"].source == "UNVERIFIED_OFFLINE_EXPORT"
    assert report["offline_evidence_consistent"] is False
    assert "SNAPSHOT_PROVENANCE_UNVERIFIED" in report["issues"]
    assert report["source_authenticity_verified"] is False
    assert report["operational_start_authorized"] is False


def test_receipt_matching_reordered_pages_cannot_bypass_page_validation():
    positions, orders = _pages()
    bad_order = (replace(orders[0], next_page_number=2),)
    receipt = _receipt(positions, bad_order)
    report = review_offline_export_bundle(
        receipt=receipt, position_pages=positions, order_pages=bad_order,
        expected_account_ref="synthetic-paper", evaluated_at=NOW,
    )
    assert report["snapshot"] is None
    assert "ORDER_PAGE_CHAIN_INCOMPLETE" in report["issues"]
    assert report["operational_start_authorized"] is False

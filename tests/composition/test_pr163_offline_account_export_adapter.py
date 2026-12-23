"""Synthetic-only pagination adapter checks; no account or broker access."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.composition.paper_account_export_adapter import (
    OfflineExportPage,
    adapt_offline_paper_export,
)
from app.composition.paper_account_snapshot_contract import (
    SnapshotPosition,
    SnapshotWorkingOrder,
)

NOW = datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc)


def _page(number, total, next_number, records, **changes):
    fields = dict(
        account_ref="synthetic-paper-account",
        environment="PAPER",
        snapshot_id="synthetic-001",
        captured_at=NOW - timedelta(seconds=2),
        page_number=number,
        total_pages=total,
        next_page_number=next_number,
        records=records,
    )
    fields.update(changes)
    return OfflineExportPage(**fields)


def _adapt(position_pages=None, working_order_pages=None):
    if position_pages is None:
        position_pages = (_page(1, 1, None, (SnapshotPosition("PMI", "25"),)),)
    if working_order_pages is None:
        working_order_pages = (
            _page(1, 1, None, (SnapshotWorkingOrder(
                "stop-01", "PMI", "SELL", "STOP", "25", "life-01",
            ),)),
        )
    return adapt_offline_paper_export(
        position_pages=position_pages,
        working_order_pages=working_order_pages,
        expected_account_ref="synthetic-paper-account",
        evaluated_at=NOW,
    )


def test_structurally_complete_export_remains_unverified():
    report = _adapt(
        position_pages=(
            _page(1, 2, 2, (SnapshotPosition("PMI", "25"),)),
            _page(2, 2, None, (SnapshotPosition("GDC", "3"),)),
        ),
    )
    assert report["page_chains_complete"] is True
    assert len(report["snapshot"].positions) == 2
    assert report["snapshot"].source == "UNVERIFIED_OFFLINE_EXPORT"
    assert report["issues"] == ("SNAPSHOT_PROVENANCE_UNVERIFIED",)
    assert report["operational_start_authorized"] is False
    assert report["paper_entries_authorized"] is False
    assert report["order_mutations_authorized"] is False


@pytest.mark.parametrize("position_pages,working_order_pages,expected", [
    ((), None, "POSITION_PAGES_MISSING"),
    (None, (), "ORDER_PAGES_MISSING"),
    ((_page(1, 2, 2, (SnapshotPosition("PMI", "25"),)),), None,
     "POSITION_PAGE_COUNT_MISMATCH"),
    ((_page(2, 1, None, (SnapshotPosition("PMI", "25"),)),), None,
     "POSITION_PAGE_SEQUENCE_INVALID"),
    ((_page(1, 1, 2, (SnapshotPosition("PMI", "25"),)),), None,
     "POSITION_PAGE_CHAIN_INCOMPLETE"),
    ((_page(1, 1, None, (SnapshotPosition("PMI", "25"),),
            account_ref="unexpected"),), None, "POSITION_PAGE_IDENTITY_MISMATCH"),
    ((_page(1, 1, None, (SnapshotPosition("PMI", "25"),),
            environment="LIVE"),), None, "POSITION_PAGE_IDENTITY_MISMATCH"),
    ((_page(1, 1, None, (SnapshotPosition("PMI", "25"),),
            snapshot_id="another-snapshot"),), None, "EXPORT_STREAM_IDENTITY_MISMATCH"),
    (None, (_page(1, 2, None, ()),), "ORDER_PAGE_COUNT_MISMATCH"),
    (None, (_page(1, 1, None, (SnapshotPosition("wrong-record-type", "5"),)),),
     "ORDER_RECORD_TYPE_INVALID"),
    ((_page(1, 1, None, (SnapshotWorkingOrder(
        "wrong-kind", "PMI", "SELL", "STOP", "25", "life"),)),), None,
     "POSITION_RECORD_TYPE_INVALID"),
])
def test_missing_inconsistent_or_misordered_pages_block(
    position_pages, working_order_pages, expected,
):
    report = _adapt(position_pages, working_order_pages)
    assert report["page_chains_complete"] is False
    assert report["snapshot"] is None
    assert expected in report["issues"]
    assert report["operational_start_authorized"] is False


def test_stale_timestamp_retained_as_negative_evidence():
    report = _adapt(
        position_pages=(_page(1, 1, None, (
            SnapshotPosition("PMI", "25"),
        ), captured_at=NOW - timedelta(minutes=2)),),
        working_order_pages=(_page(1, 1, None, (
            SnapshotWorkingOrder("stop-01", "PMI", "SELL", "STOP", "25", "life-01"),
        ), captured_at=NOW - timedelta(minutes=2)),),
    )
    assert report["page_chains_complete"] is True
    assert "SNAPSHOT_STALE_OR_FUTURE" in report["issues"]
    assert report["operational_start_authorized"] is False


def test_duplicate_records_across_pages_are_not_silently_deduplicated():
    report = _adapt(
        working_order_pages=(
            _page(1, 2, 2, (SnapshotWorkingOrder(
                "same-id", "PMI", "SELL", "STOP", "25", "life-01",
            ),)),
            _page(2, 2, None, (SnapshotWorkingOrder(
                "same-id", "GDC", "SELL", "STOP", "3", "life-02",
            ),)),
        ),
    )
    assert report["page_chains_complete"] is True
    assert "DUPLICATE_WORKING_ORDER_ID" in report["issues"]
    assert report["order_mutations_authorized"] is False


def test_order_stream_identity_mismatch_is_symmetric():
    report = _adapt(
        working_order_pages=(_page(
            1, 1, None,
            (SnapshotWorkingOrder(
                "stop-01", "PMI", "SELL", "STOP", "25", "life-01",
            ),),
            snapshot_id="different-order-snapshot",
        ),),
    )
    assert report["snapshot"] is None
    assert report["page_chains_complete"] is False
    assert "EXPORT_STREAM_IDENTITY_MISMATCH" in report["issues"]
    assert report["operational_start_authorized"] is False
    assert report["order_mutations_authorized"] is False

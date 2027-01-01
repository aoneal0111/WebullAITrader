"""Offline synthetic reader boundary regression; never construct a broker."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.composition.paper_account_export_adapter import OfflineExportPage
from app.composition.paper_account_snapshot_contract import (
    SnapshotPosition, SnapshotWorkingOrder,
)
from app.composition.paper_synthetic_page_collector import (
    SyntheticPageReader, collect_synthetic_paper_pages,
)

NOW = datetime(2026, 12, 22, 22, 0, tzinfo=timezone.utc)


def _page(number, total, next_number, records, **changes):
    fields = dict(
        account_ref="synthetic-paper", environment="PAPER",
        snapshot_id="offline-fixture-01", captured_at=NOW - timedelta(seconds=2),
        page_number=number, total_pages=total, next_page_number=next_number,
        records=records,
    )
    fields.update(changes)
    return OfflineExportPage(**fields)


def _run(position_pages=None, order_pages=None, *, max_pages=16):
    if position_pages is None:
        position_pages = (
            _page(1, 1, None, (SnapshotPosition("PMI", "25"),)),
        )
    if order_pages is None:
        order_pages = (
            _page(1, 1, None, (SnapshotWorkingOrder(
                "stop-1", "PMI", "SELL", "STOP", "25", "life-1",
            ),)),
        )
    calls = [[], []]
    def reader(pages, seen):
        def get(index):
            seen.append(index)
            return pages[index - 1]
        return SyntheticPageReader(get)
    report = collect_synthetic_paper_pages(
        position_reader=reader(position_pages, calls[0]),
        working_order_reader=reader(order_pages, calls[1]),
        expected_account_ref="synthetic-paper",
        evaluated_at=NOW, max_pages_per_stream=max_pages,
    )
    return report, calls


def test_complete_synthetic_collection_never_authorizes():
    report, calls = _run()
    assert calls == [[1], [1]]
    assert report["structural_collection_complete"] is True
    assert report["snapshot"] is not None
    assert report["snapshot"].source == "UNVERIFIED_OFFLINE_EXPORT"
    assert "SNAPSHOT_PROVENANCE_UNVERIFIED" in report["issues"]
    assert report["source_authenticity_verified"] is False
    assert report["account_inventory_authoritative"] is False
    assert report["operational_start_authorized"] is False
    assert report["paper_entries_authorized"] is False
    assert report["order_mutations_authorized"] is False


def test_two_pages_read_sequentially_without_extra_calls():
    positions = (
        _page(1, 2, 2, (SnapshotPosition("PMI", "25"),)),
        _page(2, 2, None, (SnapshotPosition("GDC", "3"),)),
    )
    report, calls = _run(position_pages=positions)
    assert calls == [[1, 2], [1]]
    assert report["position_page_count"] == 2
    assert report["structural_collection_complete"] is True


@pytest.mark.parametrize("page,expected", [
    (_page(1, 1, None, (), environment="LIVE"), "POSITIONS_ACCOUNT_OR_MODE_MISMATCH"),
    (_page(1, 1, None, (), account_ref="other"), "POSITIONS_ACCOUNT_OR_MODE_MISMATCH"),
    (_page(2, 1, None, ()), "POSITIONS_PAGE_BOUNDS_INVALID"),
    (_page(1, 2, None, ()), "POSITIONS_PAGE_CHAIN_BROKEN"),
    (_page(1, 1, 2, ()), "POSITIONS_PAGE_CHAIN_BROKEN"),
    (_page(1, 101, 2, ()), "POSITIONS_PAGE_BOUNDS_INVALID"),
    (_page(1, 1, None, [],), "POSITIONS_RECORDS_INVALID"),
])
def test_invalid_position_pages_stop_before_order_reader(page, expected):
    report, calls = _run(position_pages=(page,))
    assert report["snapshot"] is None
    assert expected in report["issues"]
    assert calls[1] == []
    assert report["operational_start_authorized"] is False


def test_inconsistent_second_page_aborts():
    positions = (
        _page(1, 2, 2, ()),
        _page(2, 2, None, (), snapshot_id="changed"),
    )
    report, calls = _run(position_pages=positions)
    assert "POSITIONS_PAGE_IDENTITY_CHANGED" in report["issues"]
    assert calls == [[1, 2], []]


def test_bounded_page_limit_aborts_without_order_reads():
    positions = (_page(1, 2, 2, ()),)
    report, calls = _run(position_pages=positions, max_pages=1)
    assert "POSITIONS_PAGE_BOUNDS_INVALID" in report["issues"]
    assert calls == [[1], []]


def test_reader_exception_is_contained_and_no_order_read():
    calls = []
    def deny(_):
        calls.append("positions")
        raise RuntimeError("offline fixture unavailable")
    report = collect_synthetic_paper_pages(
        position_reader=SyntheticPageReader(deny),
        working_order_reader=SyntheticPageReader(lambda _: (_ for _ in ()).throw(
            AssertionError("ORDER_READER_MUST_NOT_RUN")
        )),
        expected_account_ref="synthetic-paper", evaluated_at=NOW,
    )
    assert calls == ["positions"]
    assert "POSITIONS_READ_FAILED" in report["issues"]
    assert report["snapshot"] is None
    assert report["order_mutations_authorized"] is False


def test_cross_stream_snapshot_disagreement_cannot_be_reconciled():
    orders = (
        _page(1, 1, None, (SnapshotWorkingOrder(
            "stop-1", "PMI", "SELL", "STOP", "25", "life-1",
        ),), snapshot_id="another"),
    )
    report, calls = _run(order_pages=orders)
    assert calls == [[1], [1]]
    assert "EXPORT_STREAM_IDENTITY_MISMATCH" in report["issues"]
    assert report["snapshot"] is None
    assert report["operational_start_authorized"] is False


def test_no_reader_capability_is_rejected():
    report = collect_synthetic_paper_pages(
        position_reader=object(),
        working_order_reader=object(),
        expected_account_ref="synthetic-paper", evaluated_at=NOW,
    )
    assert "POSITIONS_READER_INVALID" in report["issues"]
    assert report["paper_entries_authorized"] is False

"""Offline, inert multi-page account-export adapter for PR163.

Consumes caller-supplied records only; never touches a broker, gateway, disk
or account. Pagination and source agreement are structural requirements, not
proof of provider authenticity. The result retains UNVERIFIED_OFFLINE_EXPORT
provenance even when all pages agree. No mutation or startup permissions.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Generic, TypeVar

from .paper_account_snapshot_contract import (
    OfflineAccountSnapshot,
    SnapshotPosition,
    SnapshotWorkingOrder,
    classify_offline_snapshot,
)

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class OfflineExportPage(Generic[T]):
    account_ref: str
    environment: str
    snapshot_id: str
    captured_at: datetime
    page_number: int
    total_pages: int
    next_page_number: int | None
    records: tuple[T, ...]


def _assemble(
    pages: tuple[OfflineExportPage[T], ...], *,
    label: str,
    expected_account_ref: str,
    snapshot_id: str,
    captured_at: datetime,
) -> tuple[tuple[T, ...], bool, tuple[str, ...]]:
    problems: list[str] = []
    if not pages:
        return (), False, (label + "_PAGES_MISSING",)
    if any(type(page) is not OfflineExportPage for page in pages):
        return (), False, (label + "_PAGE_TYPE_INVALID",)
    total = pages[0].total_pages
    if (type(total) is not int or total < 1 or total > 1000
        or len(pages) != total):
        problems.append(label + "_PAGE_COUNT_MISMATCH")
    indices = [p.page_number for p in pages]
    if any(type(n) is not int for n in indices) or indices != list(range(1, len(pages) + 1)):
        problems.append(label + "_PAGE_SEQUENCE_INVALID")
    for index, page in enumerate(pages):
        if (page.account_ref != expected_account_ref
            or page.environment != "PAPER"
            or page.snapshot_id != snapshot_id
            or page.captured_at != captured_at
            or page.total_pages != total):
            problems.append(label + "_PAGE_IDENTITY_MISMATCH")
        expected_next = index + 2 if index + 1 < len(pages) else None
        if page.next_page_number != expected_next:
            problems.append(label + "_PAGE_CHAIN_INCOMPLETE")
        if not isinstance(page.records, tuple):
            problems.append(label + "_PAGE_RECORDS_INVALID")
    valid_records = all(
        isinstance(page.records, tuple)
        and all(isinstance(record, SnapshotPosition if label == "POSITION" else SnapshotWorkingOrder)
                for record in page.records)
        for page in pages
    )
    if not valid_records:
        problems.append(label + "_RECORD_TYPE_INVALID")
    if problems:
        return (), False, tuple(dict.fromkeys(problems))
    return tuple(record for page in pages for record in page.records), True, ()


def adapt_offline_paper_export(
    *, position_pages: tuple[OfflineExportPage[SnapshotPosition], ...],
    working_order_pages: tuple[OfflineExportPage[SnapshotWorkingOrder], ...],
    expected_account_ref: str,
    evaluated_at: datetime,
) -> dict[str, object]:
    """Validate complete page chains and classify records without authorization."""
    issues: list[str] = []
    if not expected_account_ref or not isinstance(expected_account_ref, str):
        issues.append("ACCOUNT_BINDING_UNVERIFIED")
    all_pages = tuple(position_pages) + tuple(working_order_pages)
    if not all_pages:
        issues.append("EXPORT_PAGES_MISSING")
        return _result(None, issues)
    first = all_pages[0]
    if type(first) is not OfflineExportPage:
        return _result(None, ["EXPORT_PAGE_TYPE_INVALID"])
    # No stream is intrinsically authoritative. An identity disagreement
    # between position and order streams must be reported symmetrically.
    if position_pages and working_order_pages:
        p_first, o_first = position_pages[0], working_order_pages[0]
        if type(p_first) is OfflineExportPage and type(o_first) is OfflineExportPage:
            if (p_first.account_ref != o_first.account_ref
                or p_first.environment != o_first.environment
                or p_first.snapshot_id != o_first.snapshot_id
                or p_first.captured_at != o_first.captured_at):
                issues.append("EXPORT_STREAM_IDENTITY_MISMATCH")
    positions, position_complete, p_issues = _assemble(
        position_pages, label="POSITION",
        expected_account_ref=expected_account_ref,
        snapshot_id=first.snapshot_id, captured_at=first.captured_at,
    )
    orders, order_complete, o_issues = _assemble(
        working_order_pages, label="ORDER",
        expected_account_ref=expected_account_ref,
        snapshot_id=first.snapshot_id, captured_at=first.captured_at,
    )
    issues.extend(p_issues)
    issues.extend(o_issues)
    if issues:
        return _result(None, issues)
    snapshot = OfflineAccountSnapshot(
        account_ref=first.account_ref,
        environment=first.environment,
        snapshot_id=first.snapshot_id,
        captured_at=first.captured_at,
        positions_complete=position_complete,
        working_orders_complete=order_complete,
        positions_page_count=len(position_pages),
        working_orders_page_count=len(working_order_pages),
        positions=positions,
        working_orders=orders,
        source="UNVERIFIED_OFFLINE_EXPORT",
    )
    evaluation = classify_offline_snapshot(
        snapshot, expected_account_ref=expected_account_ref,
        evaluated_at=evaluated_at,
    )
    if not evaluation["evidence_contract_consistent"]:
        # The absence of an authenticated exporter is expected. Report that
        # separately; all other structural issues are still blockers.
        issues.extend(evaluation["issues"])
    return _result(snapshot, issues)


def _result(
    snapshot: OfflineAccountSnapshot | None, issues: list[str],
) -> dict[str, object]:
    return {
        "mode": "OFFLINE_ACCOUNT_EXPORT_ADAPTER_ONLY",
        "snapshot": snapshot,
        "page_chains_complete": snapshot is not None,
        "issues": tuple(dict.fromkeys(issues)),
        "account_provenance_verified": False,
        "authoritative_account_inventory_verified": False,
        "order_mutations_authorized": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "next_gate": "INDEPENDENT_READ_ONLY_EXPORT_SOURCE_ATTESTATION",
    }

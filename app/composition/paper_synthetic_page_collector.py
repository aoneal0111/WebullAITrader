"""PR163 capability-minimal, injected page collector for isolated PAPER research.

The injected readers MUST be inert, synthetic providers. This orchestration
module knows only two page-reading callables, not an account or order-command
interface. It cannot attest provider authenticity and is not wired to GUI
startup. Errors and pagination uncertainty fail closed without retry.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Generic, TypeVar

from .paper_account_export_adapter import OfflineExportPage, adapt_offline_paper_export
from .paper_account_snapshot_contract import SnapshotPosition, SnapshotWorkingOrder

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class SyntheticPageReader(Generic[T]):
    """Explicitly injected offline fixture reader, not a broker adapter."""
    read_page: Callable[[int], OfflineExportPage[T]]


def _collect(
    reader: SyntheticPageReader[T], *,
    label: str, account_ref: str, max_pages: int,
) -> tuple[tuple[OfflineExportPage[T], ...], tuple[str, ...]]:
    pages: list[OfflineExportPage[T]] = []
    if type(reader) is not SyntheticPageReader or not callable(reader.read_page):
        return (), (label + "_READER_INVALID",)
    for index in range(1, max_pages + 1):
        try:
            page = reader.read_page(index)
        except Exception:
            return (), (label + "_READ_FAILED",)
        if type(page) is not OfflineExportPage:
            return (), (label + "_PAGE_INVALID",)
        if (page.account_ref != account_ref or page.environment != "PAPER"):
            return (), (label + "_ACCOUNT_OR_MODE_MISMATCH",)
        if (type(page.page_number) is not int or page.page_number != index
            or type(page.total_pages) is not int or not 1 <= page.total_pages <= max_pages):
            return (), (label + "_PAGE_BOUNDS_INVALID",)
        if pages and (page.snapshot_id != pages[0].snapshot_id
                      or page.captured_at != pages[0].captured_at
                      or page.total_pages != pages[0].total_pages):
            return (), (label + "_PAGE_IDENTITY_CHANGED",)
        if index < page.total_pages:
            if type(page.next_page_number) is not int or page.next_page_number != index + 1:
                return (), (label + "_PAGE_CHAIN_BROKEN",)
        elif page.next_page_number is not None:
            return (), (label + "_PAGE_CHAIN_BROKEN",)
        if not isinstance(page.records, tuple):
            return (), (label + "_RECORDS_INVALID",)
        pages.append(page)
        if index == page.total_pages:
            return tuple(pages), ()
    return (), (label + "_PAGE_LIMIT_EXCEEDED",)


def collect_synthetic_paper_pages(
    *, position_reader: SyntheticPageReader[SnapshotPosition],
    working_order_reader: SyntheticPageReader[SnapshotWorkingOrder],
    expected_account_ref: str,
    evaluated_at: datetime,
    max_pages_per_stream: int = 16,
) -> dict[str, object]:
    """Inspect bounded synthetic fixtures and produce non-authorizing evidence."""
    if (not isinstance(expected_account_ref, str) or not expected_account_ref.strip()
        or type(max_pages_per_stream) is not int or not 1 <= max_pages_per_stream <= 100):
        return _blocked(("COLLECTION_INPUT_INVALID",))
    positions, p_issues = _collect(
        position_reader, label="POSITIONS",
        account_ref=expected_account_ref, max_pages=max_pages_per_stream,
    )
    if p_issues:
        return _blocked(p_issues)
    orders, o_issues = _collect(
        working_order_reader, label="ORDERS",
        account_ref=expected_account_ref, max_pages=max_pages_per_stream,
    )
    if o_issues:
        return _blocked(o_issues)
    report = adapt_offline_paper_export(
        position_pages=positions, working_order_pages=orders,
        expected_account_ref=expected_account_ref, evaluated_at=evaluated_at,
    )
    return {
        **_blocked(report["issues"]),
        "snapshot": report["snapshot"],
        "position_page_count": len(positions),
        "order_page_count": len(orders),
        "structural_collection_complete": report["page_chains_complete"],
    }


def _blocked(issues: tuple[str, ...]) -> dict[str, object]:
    return {
        "mode": "SYNTHETIC_READ_ONLY_PAGE_COLLECTION",
        "snapshot": None,
        "issues": issues,
        "structural_collection_complete": False,
        "source_authenticity_verified": False,
        "account_inventory_authoritative": False,
        "order_mutations_authorized": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "next_gate": "INDEPENDENT_BROKER_READ_ONLY_EXPORT_REVIEW",
    }

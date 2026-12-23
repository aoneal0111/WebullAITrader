"""Inert PAPER export receipt comparison for PR163.

Checks that an externally supplied receipt still matches the supplied offline
pages. A digest comparison detects changed bytes but cannot establish who
created the receipt. No broker interaction, persistence, or startup authority.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from json import dumps

from .paper_account_export_adapter import OfflineExportPage
from .paper_account_snapshot_contract import SnapshotPosition, SnapshotWorkingOrder


@dataclass(frozen=True, slots=True)
class OfflineExportReceipt:
    account_ref: str
    environment: str
    snapshot_id: str
    captured_at: datetime
    position_pages: int
    order_pages: int
    position_digest: str
    order_digest: str
    position_collection_complete: bool
    order_collection_complete: bool
    collector_kind: str


def _digest_pages(pages: tuple[OfflineExportPage, ...], *, position: bool) -> str:
    """Canonical digest of every page and record, including page links."""
    encoded = []
    for page in pages:
        if type(page) is not OfflineExportPage or not isinstance(page.records, tuple):
            raise ValueError("INVALID_OFFLINE_PAGE")
        records = []
        for record in page.records:
            if position and type(record) is SnapshotPosition:
                records.append([record.symbol, record.quantity])
            elif not position and type(record) is SnapshotWorkingOrder:
                records.append([
                    record.order_id, record.symbol, record.side, record.role,
                    record.remaining_quantity, record.lifecycle_id,
                ])
            else:
                raise ValueError("INVALID_OFFLINE_RECORD")
        if type(page.captured_at) is not datetime:
            raise ValueError("INVALID_CAPTURE_TIME")
        encoded.append([
            page.account_ref, page.environment, page.snapshot_id,
            page.captured_at.isoformat(), page.page_number, page.total_pages,
            page.next_page_number, records,
        ])
    return sha256(dumps(encoded, separators=(",", ":"), ensure_ascii=True).encode("utf-8")).hexdigest()


def compare_offline_export_receipt(
    *, receipt: OfflineExportReceipt,
    position_pages: tuple[OfflineExportPage[SnapshotPosition], ...],
    order_pages: tuple[OfflineExportPage[SnapshotWorkingOrder], ...],
    expected_account_ref: str,
) -> dict[str, object]:
    """Fail closed on absent, altered, or incomplete evidence; never authorize."""
    issues: list[str] = []
    if (type(receipt) is not OfflineExportReceipt
        or not isinstance(position_pages, tuple)
        or not isinstance(order_pages, tuple)):
        return _report(("RECEIPT_INPUT_INVALID",))
    if not expected_account_ref or receipt.account_ref != expected_account_ref:
        issues.append("RECEIPT_ACCOUNT_MISMATCH")
    if receipt.environment != "PAPER":
        issues.append("RECEIPT_ENVIRONMENT_MISMATCH")
    if not receipt.snapshot_id or type(receipt.captured_at) is not datetime:
        issues.append("RECEIPT_IDENTITY_INVALID")
    if receipt.collector_kind != "OFFLINE_READ_ONLY_EXPORT":
        issues.append("RECEIPT_COLLECTOR_UNVERIFIED")
    if receipt.position_collection_complete is not True:
        issues.append("RECEIPT_POSITIONS_INCOMPLETE")
    if receipt.order_collection_complete is not True:
        issues.append("RECEIPT_ORDERS_INCOMPLETE")
    if (type(receipt.position_pages) is not int
        or receipt.position_pages < 1
        or receipt.position_pages != len(position_pages)):
        issues.append("RECEIPT_POSITION_PAGE_COUNT_MISMATCH")
    if (type(receipt.order_pages) is not int
        or receipt.order_pages < 1
        or receipt.order_pages != len(order_pages)):
        issues.append("RECEIPT_ORDER_PAGE_COUNT_MISMATCH")
    for label, pages in (("POSITION", position_pages), ("ORDER", order_pages)):
        for page in pages:
            if (type(page) is not OfflineExportPage
                or page.account_ref != receipt.account_ref
                or page.environment != receipt.environment
                or page.snapshot_id != receipt.snapshot_id
                or page.captured_at != receipt.captured_at):
                issues.append("RECEIPT_" + label + "_IDENTITY_MISMATCH")
                break
        try:
            digest = _digest_pages(pages, position=label == "POSITION")
        except (ValueError, TypeError, AttributeError):
            issues.append("RECEIPT_" + label + "_FORMAT_INVALID")
            continue
        expected = receipt.position_digest if label == "POSITION" else receipt.order_digest
        if type(expected) is not str or len(expected) != 64 or any(ch not in "0123456789abcdef" for ch in expected) or digest != expected:
            issues.append("RECEIPT_" + label + "_DIGEST_MISMATCH")
    return _report(tuple(dict.fromkeys(issues)))


def review_offline_export_bundle(
    *, receipt: OfflineExportReceipt,
    position_pages: tuple[OfflineExportPage[SnapshotPosition], ...],
    order_pages: tuple[OfflineExportPage[SnapshotWorkingOrder], ...],
    expected_account_ref: str,
    evaluated_at: datetime,
) -> dict[str, object]:
    """Require both receipt and page checks without upgrading trust."""
    from .paper_account_export_adapter import adapt_offline_paper_export

    receipt_report = compare_offline_export_receipt(
        receipt=receipt,
        position_pages=position_pages,
        order_pages=order_pages,
        expected_account_ref=expected_account_ref,
    )
    if not receipt_report["receipt_integrity_consistent"]:
        return {
            "mode": "OFFLINE_EXPORT_BUNDLE_REVIEW_ONLY",
            "snapshot": None,
            "issues": receipt_report["issues"],
            "offline_evidence_consistent": False,
            "source_authenticity_verified": False,
            "order_mutations_authorized": False,
            "operational_start_authorized": False,
            "paper_entries_authorized": False,
        }
    adapter_report = adapt_offline_paper_export(
        position_pages=position_pages,
        working_order_pages=order_pages,
        expected_account_ref=expected_account_ref,
        evaluated_at=evaluated_at,
    )
    return {
        "mode": "OFFLINE_EXPORT_BUNDLE_REVIEW_ONLY",
        "snapshot": adapter_report["snapshot"],
        "issues": adapter_report["issues"],
        "offline_evidence_consistent": (
            adapter_report["page_chains_complete"]
            and not adapter_report["issues"]
        ),
        "source_authenticity_verified": False,
        "order_mutations_authorized": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
    }


def _report(issues: tuple[str, ...]) -> dict[str, object]:
    return {
        "mode": "OFFLINE_EXPORT_RECEIPT_COMPARISON_ONLY",
        "receipt_integrity_consistent": not issues,
        "issues": issues,
        "source_authenticity_verified": False,
        "account_inventory_authoritative": False,
        "order_ownership_verified": False,
        "order_mutations_authorized": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "next_gate": "INDEPENDENT_ACCOUNT_SOURCE_AUTHENTICATION",
    }

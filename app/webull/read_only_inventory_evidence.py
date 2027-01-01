"""Fail-closed audit of raw native Webull open-order response envelopes.

This classifier consumes already captured data only. It never calls the broker,
authenticates, creates an execution transport, or modifies order state. The
current native get_orders single-page list response does not prove that all
working orders were retrieved, even when the returned list is empty.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True, slots=True)
class NativeWorkingOrderPage:
    account_ref: str
    snapshot_ref: str
    page_number: int
    total_pages: int
    total_orders: int
    orders: tuple[Mapping[str, object], ...]
    terminal: bool


def audit_native_working_order_pages(
    *, pages: tuple[NativeWorkingOrderPage, ...],
    expected_account_ref: str,
) -> dict[str, object]:
    """Verify complete, explicitly bounded, identity-consistent offline pages."""
    if (not isinstance(pages, tuple) or not pages
        or type(expected_account_ref) is not str or not expected_account_ref.strip()):
        return _report(("NATIVE_ORDER_EVIDENCE_MISSING",))
    if any(type(p) is not NativeWorkingOrderPage for p in pages):
        return _report(("NATIVE_ORDER_PAGE_TYPE_INVALID",))
    issues: list[str] = []
    first = pages[0]
    if (not isinstance(first.snapshot_ref, str) or not first.snapshot_ref
        or type(first.total_pages) is not int or not 1 <= first.total_pages <= 100
        or type(first.total_orders) is not int or not 0 <= first.total_orders <= 10000):
        return _report(("NATIVE_ORDER_PAGE_BOUNDARIES_INVALID",))
    if len(pages) != first.total_pages:
        issues.append("NATIVE_ORDER_PAGES_INCOMPLETE")
    if (any(type(p.page_number) is not int for p in pages)
        or [p.page_number for p in pages] != list(range(1, len(pages) + 1))):
        issues.append("NATIVE_ORDER_PAGE_SEQUENCE_INVALID")
    ids: list[str] = []
    for i, page in enumerate(pages):
        if (page.account_ref != expected_account_ref
            or page.snapshot_ref != first.snapshot_ref
            or page.total_pages != first.total_pages
            or page.total_orders != first.total_orders):
            issues.append("NATIVE_ORDER_PAGE_IDENTITY_MISMATCH")
        if page.terminal is not (i == len(pages) - 1 and len(pages) == first.total_pages):
            issues.append("NATIVE_ORDER_TERMINAL_MARKER_INVALID")
        if not isinstance(page.orders, tuple):
            issues.append("NATIVE_ORDER_RECORDS_INVALID")
            continue
        for order in page.orders:
            if not isinstance(order, Mapping):
                issues.append("NATIVE_ORDER_RECORDS_INVALID")
                continue
            order_id = order.get("order_id")
            if not isinstance(order_id, str) or not order_id.strip():
                issues.append("NATIVE_ORDER_ID_MISSING")
            else:
                ids.append(order_id)
            # The account ID is mandatory on every order, not inferred
            # from the containing page.
            if order.get("account_id") != expected_account_ref:
                issues.append("NATIVE_ORDER_ACCOUNT_MISMATCH")
    if len(ids) != len(set(ids)):
        issues.append("NATIVE_ORDER_ID_DUPLICATE")
    if first.total_orders != sum(
        len(p.orders) for p in pages if isinstance(p.orders, tuple)
    ):
        issues.append("NATIVE_ORDER_TOTAL_COUNT_MISMATCH")
    return _report(tuple(dict.fromkeys(issues)))


def audit_current_native_single_page_response(
    response: object,
) -> dict[str, object]:
    """Current get_orders returns a flattened list, not completion evidence."""
    # Reject even an empty list: it may represent the first page of a
    # multi-page inventory or an incomplete gateway response.
    return _report(("NATIVE_SINGLE_PAGE_COMPLETENESS_UNVERIFIED",))


def _report(issues: tuple[str, ...]) -> dict[str, object]:
    return {
        "mode": "NATIVE_WORKING_ORDER_COMPLETENESS_AUDIT_ONLY",
        "offline_page_evidence_consistent": not issues,
        "issues": issues,
        "source_authenticity_verified": False,
        "independent_account_inventory_verified": False,
        "order_mutations_authorized": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "next_gate": "VERIFY_NATIVE_PAPER_ORDER_RESPONSE_PAGINATION_AND_ACCOUNT_BINDING",
    }

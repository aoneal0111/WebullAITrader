"""Native Webull evidence tests: no broker construction or account traffic."""
from dataclasses import replace

import pytest

from app.webull.read_only_inventory_evidence import (
    NativeWorkingOrderPage,
    audit_current_native_single_page_response,
    audit_native_working_order_pages,
)


def _page(**changes):
    fields = dict(
        account_ref="synthetic-paper",
        snapshot_ref="synthetic-snapshot",
        page_number=1,
        total_pages=1,
        total_orders=1,
        orders=({"account_id": "synthetic-paper", "order_id": "stop-01"},),
        terminal=True,
    )
    fields.update(changes)
    return NativeWorkingOrderPage(**fields)


def test_matching_closed_world_pages_are_only_offline_evidence():
    report = audit_native_working_order_pages(
        pages=(_page(),), expected_account_ref="synthetic-paper",
    )
    assert report["offline_page_evidence_consistent"] is True
    assert report["issues"] == ()
    assert report["source_authenticity_verified"] is False
    assert report["independent_account_inventory_verified"] is False
    assert report["operational_start_authorized"] is False
    assert report["order_mutations_authorized"] is False


@pytest.mark.parametrize("pages,issue", [
    ((), "NATIVE_ORDER_EVIDENCE_MISSING"),
    ((_page(total_pages=2, terminal=False),), "NATIVE_ORDER_PAGES_INCOMPLETE"),
    ((_page(page_number=2),), "NATIVE_ORDER_PAGE_SEQUENCE_INVALID"),
    ((_page(account_ref="other"),), "NATIVE_ORDER_PAGE_IDENTITY_MISMATCH"),
    ((_page(terminal=False),), "NATIVE_ORDER_TERMINAL_MARKER_INVALID"),
    ((_page(total_orders=2),), "NATIVE_ORDER_TOTAL_COUNT_MISMATCH"),
    ((_page(snapshot_ref=""),), "NATIVE_ORDER_PAGE_BOUNDARIES_INVALID"),
    ((_page(total_pages=0),), "NATIVE_ORDER_PAGE_BOUNDARIES_INVALID"),
    ((_page(orders=({"account_id": "other", "order_id": "stop-01"},)),),
     "NATIVE_ORDER_ACCOUNT_MISMATCH"),
    ((_page(orders=({"account_id": "synthetic-paper"},)),), "NATIVE_ORDER_ID_MISSING"),
    ((_page(orders=("bad-record",)),), "NATIVE_ORDER_RECORDS_INVALID"),
    ((_page(orders=(
        {"account_id": "synthetic-paper", "order_id": "stop-01"},
        {"account_id": "synthetic-paper", "order_id": "stop-01"},
    ), total_orders=2),), "NATIVE_ORDER_ID_DUPLICATE"),
])
def test_discrepant_native_order_evidence_blocks(pages, issue):
    report = audit_native_working_order_pages(
        pages=pages, expected_account_ref="synthetic-paper",
    )
    assert issue in report["issues"]
    assert report["offline_page_evidence_consistent"] is False
    assert report["operational_start_authorized"] is False


def test_explicit_two_page_inventory_and_zero_count():
    first = _page(
        page_number=1, total_pages=2, total_orders=1, terminal=False,
    )
    last = _page(
        page_number=2, total_pages=2, total_orders=1, terminal=True,
        orders=(),
    )
    result = audit_native_working_order_pages(
        pages=(first, last), expected_account_ref="synthetic-paper",
    )
    assert result["offline_page_evidence_consistent"] is True
    empty = audit_native_working_order_pages(
        pages=(_page(total_orders=0, orders=()),),
        expected_account_ref="synthetic-paper",
    )
    assert empty["offline_page_evidence_consistent"] is True


@pytest.mark.parametrize("response", [[], (), {}, {"orders": []}, None])
def test_current_single_page_response_always_lacks_completion_proof(response):
    report = audit_current_native_single_page_response(response)
    assert "NATIVE_SINGLE_PAGE_COMPLETENESS_UNVERIFIED" in report["issues"]
    assert report["operational_start_authorized"] is False
    assert report["order_mutations_authorized"] is False


def test_classifier_never_constructs_or_calls_transport():
    from pathlib import Path
    code = Path("app/webull/read_only_inventory_evidence.py").read_text(encoding="utf-8")
    assert "WebullBrokerTransport(" not in code
    assert ".get_orders(" not in code
    assert ".get_positions(" not in code
    assert ".dispatch_submit(" not in code
    assert ".dispatch_cancel(" not in code

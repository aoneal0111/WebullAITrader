"""Offline v3 cursor-chain regressions; no Webull network connections."""
import pytest

from app.webull.offline_v3_open_order_cursor import collect_offline_v3_open_order_pages


def _order(number):
    return {"account_id": "synthetic-paper", "client_order_id": f"order-{number}"}


def _collect(pages, **changes):
    calls = []
    def reader(cursor):
        calls.append(cursor)
        return pages[len(calls) - 1]
    args = dict(
        read_page=reader, expected_account_id="synthetic-paper",
        maximum_pages=4, maximum_records=10,
    )
    args.update(changes)
    return collect_offline_v3_open_order_pages(**args), calls


def test_two_page_cursor_chain_still_denies_authority():
    result, calls = _collect([
        {"data": [_order(1)], "pagination_key": "page-2"},
        {"data": [_order(2)], "pagination_key": None},
    ])
    assert calls == [None, "page-2"]
    assert result["cursor_chain_complete"] is True
    assert result["page_count"] == 2
    assert result["order_count"] == 2
    assert result["issues"] == ("OFFLINE_V3_SOURCE_ATTESTATION_UNVERIFIED",)
    assert result["source_authenticated"] is False
    assert result["operational_start_authorized"] is False
    assert result["order_mutations_authorized"] is False


def test_explicit_empty_terminal_page_is_not_broker_authority():
    result, calls = _collect([{"data": [], "pagination_key": None}])
    assert calls == [None]
    assert result["cursor_chain_complete"] is True
    assert result["order_count"] == 0
    assert result["account_inventory_authoritative"] is False


@pytest.mark.parametrize("responses,issue", [
    ([[]], "OFFLINE_V3_RESPONSE_ENVELOPE_INVALID"),
    ([{"data": [_order(1)]}], "OFFLINE_V3_RESPONSE_ENVELOPE_INVALID"),
    ([{"data": [], "pagination_key": ""}], "OFFLINE_V3_CURSOR_INVALID"),
    ([{"data": [], "pagination_key": 4}], "OFFLINE_V3_CURSOR_INVALID"),
    ([{"data": {}, "pagination_key": None}], "OFFLINE_V3_PAGE_RECORDS_INVALID"),
    ([{"data": [{"client_order_id": "x"}], "pagination_key": None}],
     "OFFLINE_V3_ORDER_ACCOUNT_UNVERIFIED"),
    ([{"data": [{"account_id": "synthetic-paper"}], "pagination_key": None}],
     "OFFLINE_V3_ORDER_ID_UNVERIFIED"),
    ([{"data": [_order(1), _order(1)], "pagination_key": None}],
     "OFFLINE_V3_DUPLICATE_ORDER_ID"),
    ([{"data": [], "pagination_key": "x"}, {"data": [], "pagination_key": "x"}],
     "OFFLINE_V3_CURSOR_REPEATED"),
    ([{"data": [_order(1)], "pagination_key": None}],
     "OFFLINE_V3_RECORD_LIMIT_EXCEEDED"),
])
def test_invalid_cursor_envelope_identity_or_count_fail_closed(responses, issue):
    opts = {"maximum_records": 0} if issue == "OFFLINE_V3_RECORD_LIMIT_EXCEEDED" else {}
    report, _ = _collect(responses, **opts)
    assert report["cursor_chain_complete"] is False
    assert issue in report["issues"]
    assert report["operational_start_authorized"] is False


def test_nonterminating_pages_fail_at_bounded_limit():
    response = [
        {"data": [], "pagination_key": "x"},
        {"data": [], "pagination_key": "y"},
    ]
    report, calls = _collect(response, maximum_pages=2)
    assert calls == [None, "x"]
    assert "OFFLINE_V3_PAGE_LIMIT_EXCEEDED" in report["issues"]


def test_reader_failure_is_contained():
    def unavailable(_):
        raise RuntimeError("synthetic fail")
    report = collect_offline_v3_open_order_pages(
        read_page=unavailable, expected_account_id="synthetic-paper",
    )
    assert report["issues"] == ("OFFLINE_V3_PAGE_READ_FAILED",)
    assert report["operational_start_authorized"] is False


def test_source_contains_no_broker_execution_calls():
    from pathlib import Path
    source = Path("app/webull/offline_v3_open_order_cursor.py").read_text(encoding="utf-8")
    assert "WebullBrokerTransport(" not in source
    assert ".get(" not in source.split("def _blocked")[0].replace("record.get(", "")
    assert "dispatch_submit(" not in source
    assert "dispatch_cancel(" not in source
    assert "dispatch_replace(" not in source


def test_cursorless_empty_terminal_candidate_remains_unattested():
    report, calls = _collect([{"data": []}])
    assert calls == [None]
    assert report["issues"] == ("OFFLINE_V3_EMPTY_CURSORLESS_TERMINAL_UNATTESTED",)
    assert report["terminal_page_candidate"] is True
    assert report["cursor_chain_complete"] is False
    assert report["page_count"] == 1
    assert report["order_count"] == 0
    assert report["account_inventory_authoritative"] is False
    assert report["source_authenticated"] is False
    assert report["operational_start_authorized"] is False


def test_missing_cursor_after_previous_page_never_claims_complete_chain():
    report, calls = _collect([
        {"data": [_order(1)], "pagination_key": "next"},
        {"data": []},
    ])
    assert calls == [None, "next"]
    assert report["issues"] == ("OFFLINE_V3_EMPTY_CURSORLESS_TERMINAL_UNATTESTED",)
    assert report["terminal_page_candidate"] is True
    assert report["cursor_chain_complete"] is False
    assert report["order_count"] == 1

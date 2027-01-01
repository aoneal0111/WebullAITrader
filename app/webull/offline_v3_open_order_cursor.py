"""Offline Webull v3 open-order cursor collection, isolated from trading.

Webull documented the pagination_key cursor and {data, pagination_key}
envelope in September 2026. This module accepts an injected synchronous
fixture reader only. It never constructs a native broker, accesses secrets,
or authorizes startup. Cursor termination is necessary, not a guarantee
of snapshot consistency or account authority.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping


def collect_offline_v3_open_order_pages(
    *, read_page: Callable[[str | None], object],
    expected_account_id: str,
    maximum_pages: int = 32,
    maximum_records: int = 10000,
) -> dict[str, object]:
    """Validate bounded cursor progression and complete offline page envelopes."""
    if (not callable(read_page)
        or type(expected_account_id) is not str
        or not expected_account_id.strip()
        or type(maximum_pages) is not int or not 1 <= maximum_pages <= 100
        or type(maximum_records) is not int or not 0 <= maximum_records <= 100000):
        return _blocked(("OFFLINE_V3_COLLECTION_INPUT_INVALID",))
    seen: set[str] = set()
    cursor: str | None = None
    records: list[dict[str, object]] = []
    ids: set[str] = set()
    for index in range(maximum_pages):
        try:
            response = read_page(cursor)
        except Exception:
            return _blocked(("OFFLINE_V3_PAGE_READ_FAILED",))
        if not isinstance(response, Mapping):
            return _blocked(("OFFLINE_V3_RESPONSE_ENVELOPE_INVALID",))
        if "data" not in response:
            return _blocked(("OFFLINE_V3_RESPONSE_ENVELOPE_INVALID",))
        if "pagination_key" not in response:
            # Webull's history docs describe absent cursors on final pages,
            # but the Open Orders endpoint's current response contract is not
            # independently attested. An empty list is a terminal CANDIDATE,
            # never proof of complete broker inventory or STOP protection.
            if response["data"] == []:
                return {
                    **_blocked(("OFFLINE_V3_EMPTY_CURSORLESS_TERMINAL_UNATTESTED",)),
                    "page_count": index + 1,
                    "order_count": len(records),
                    "terminal_page_candidate": True,
                }
            return _blocked(("OFFLINE_V3_RESPONSE_ENVELOPE_INVALID",))
        page_data, next_key = response["data"], response["pagination_key"]
        if (not isinstance(page_data, list)
            or not all(isinstance(item, Mapping) for item in page_data)):
            return _blocked(("OFFLINE_V3_PAGE_RECORDS_INVALID",))
        if (next_key is not None
            and (type(next_key) is not str or not next_key.strip())):
            return _blocked(("OFFLINE_V3_CURSOR_INVALID",))
        if next_key is not None and next_key in seen | ({cursor} if cursor else set()):
            return _blocked(("OFFLINE_V3_CURSOR_REPEATED",))
        if len(records) + len(page_data) > maximum_records:
            return _blocked(("OFFLINE_V3_RECORD_LIMIT_EXCEEDED",))
        for record in page_data:
            account = record.get("account_id")
            # A broker account ID must be present on each returned order.
            # If this API version omits it, reject rather than infer ownership.
            if account != expected_account_id:
                return _blocked(("OFFLINE_V3_ORDER_ACCOUNT_UNVERIFIED",))
            order_id = record.get("client_order_id")
            if type(order_id) is not str or not order_id.strip():
                return _blocked(("OFFLINE_V3_ORDER_ID_UNVERIFIED",))
            if order_id in ids:
                return _blocked(("OFFLINE_V3_DUPLICATE_ORDER_ID",))
            ids.add(order_id)
            records.append(dict(record))
        if next_key is None:
            return {
                **_blocked(("OFFLINE_V3_SOURCE_ATTESTATION_UNVERIFIED",)),
                "cursor_chain_complete": True,
                "page_count": index + 1,
                "order_count": len(records),
                # Do not include order details in default diagnostic output.
            }
        seen.add(next_key)
        cursor = next_key
    return _blocked(("OFFLINE_V3_PAGE_LIMIT_EXCEEDED",))


def _blocked(issues: tuple[str, ...]) -> dict[str, object]:
    return {
        "mode": "OFFLINE_WEBULL_V3_CURSOR_CHAIN_ONLY",
        "issues": issues,
        "cursor_chain_complete": False,
        "page_count": 0,
        "order_count": 0,
        "source_authenticated": False,
        "account_inventory_authoritative": False,
        "order_mutations_authorized": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "next_gate": "NATIVE_PAPER_READ_ONLY_ACCOUNT_SOURCE_ATTESTATION",
    }

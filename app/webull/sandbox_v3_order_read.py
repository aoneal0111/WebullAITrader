"""Opt-in, read-only Webull v3 sandbox open-order page adapter.

Not wired into Atlas startup, broker mutation transport, or PAPER entries.
The caller must supply a strictly sandbox-bound, read-only GET callable.
Account data is never returned or logged: only a bounded diagnostic report.
Even a completed cursor chain remains untrusted recovery evidence.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from urllib.parse import urlsplit

from .offline_v3_open_order_cursor import collect_offline_v3_open_order_pages


_SANDBOX_URL = "https://api.sandbox.webull.com"
_OPEN_ORDERS_PATH = "/trading/orders/open-orders/list"


def read_only_sandbox_order_inventory(
    *,
    configured_api_endpoint: str,
    declared_environment: str,
    account_id: str,
    read_get: Callable[..., object],
    maximum_pages: int = 16,
    maximum_records: int = 10000,
) -> dict[str, object]:
    """Require explicit PAPER sandbox scope before any GET is attempted."""
    if (type(declared_environment) is not str
        or declared_environment.upper() != "PAPER"
        or type(configured_api_endpoint) is not str
        or configured_api_endpoint != _SANDBOX_URL
        or type(account_id) is not str or not account_id.strip()
        or not callable(read_get)):
        return _blocked("SANDBOX_ACCOUNT_SCOPE_NOT_VERIFIED")

    def read_page(cursor: str | None) -> object:
        query = {"account_id": account_id}
        if cursor is not None:
            query["pagination_key"] = cursor
        # Only the injected GET callable can be reached. There is no
        # transport construction, order tool, or POST capability here.
        response = read_get(_OPEN_ORDERS_PATH, query=query)
        if not isinstance(response, Mapping):
            return response
        return response

    report = collect_offline_v3_open_order_pages(
        read_page=read_page,
        expected_account_id=account_id,
        maximum_pages=maximum_pages,
        maximum_records=maximum_records,
    )
    return {
        **report,
        "mode": "NATIVE_SANDBOX_V3_GET_ONLY",
        "sandbox_scope_declared": True,
        "account_inventory_authoritative": False,
        "operational_start_authorized": False,
        "order_mutations_authorized": False,
        "paper_entries_authorized": False,
    }


def _blocked(issue: str) -> dict[str, object]:
    return {
        "mode": "NATIVE_SANDBOX_V3_GET_ONLY",
        "issues": (issue,),
        "sandbox_scope_declared": False,
        "cursor_chain_complete": False,
        "source_authenticated": False,
        "account_inventory_authoritative": False,
        "operational_start_authorized": False,
        "order_mutations_authorized": False,
        "paper_entries_authorized": False,
    }

"""Read-only native Webull probe is sandbox scoped and never authorizes startup."""
import json

import pytest

from app.webull.native_paper_readonly_probe import (
    SANDBOX, inspect_native_readonly, main,
)


class Account:
    def __init__(self):
        self.calls = []
    def get_account_list(self):
        self.calls.append("accounts")
        return [{"account_id": "synthetic-paper"}]
    def get_account_position(self, account_id):
        self.calls.append("positions")
        assert account_id == "synthetic-paper"
        return [{"symbol": "AAPL", "quantity": "10"}]


class Orders:
    def __init__(self, pages):
        self.pages = iter(pages)
        self.calls = []
    def get_order_open(self, account_id, pagination_key=None):
        assert account_id == "synthetic-paper"
        self.calls.append(pagination_key)
        return next(self.pages)


class LegacyOrders:
    def get_order_open(self, account_id, page_size=None):
        raise AssertionError("legacy SDK must never query orders")


class Client:
    def __init__(self, orders):
        self.account_v2 = Account()
        self.order_v3 = orders


def _probe(client, **changes):
    arguments = dict(environment="PAPER", endpoint=SANDBOX,
                     account_id="synthetic-paper", client=client)
    arguments.update(changes)
    return inspect_native_readonly(**arguments)


def test_default_cli_does_not_connect_or_authorize(capsys):
    assert main([]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["issues"] == ["NETWORK_NOT_REQUESTED"]
    assert report["order_mutations_authorized"] is False
    assert report["startup_authorized"] is False


@pytest.mark.parametrize("changes", [
    {"environment": "LIVE"},
    {"endpoint": "https://api.webull.com"},
    {"endpoint": SANDBOX + "/"},
    {"account_id": ""},
])
def test_unsafe_scopes_refuse_every_sdk_call(changes):
    client = Client(Orders([]))
    report = _probe(client, **changes)
    assert report["issues"] == ["SANDBOX_SCOPE_INVALID"]
    assert client.account_v2.calls == []
    assert client.order_v3.calls == []


def test_unsupported_sdk_cursor_blocks_before_account_network():
    client = Client(LegacyOrders())
    report = _probe(client)
    assert report["issues"] == ["ORDER_PAGINATION_SDK_UPGRADE_REQUIRED"]
    assert client.account_v2.calls == []


def test_bounded_complete_cursor_chain_is_still_not_trade_authority():
    orders = Orders([
        {"data": [{"client_order_id": "stop-one"}], "pagination_key": "next"},
        {"data": [], "pagination_key": None},
    ])
    client = Client(orders)
    report = _probe(client)
    assert orders.calls == [None, "next"]
    assert report["position_count"] == 1
    assert report["open_order_count"] == 1
    assert report["page_count"] == 2
    assert report["order_inventory_authoritative"] is False
    assert report["position_coverage_verified"] is False
    assert report["startup_authorized"] is False
    assert "synthetic-paper" not in repr(report)
    assert "stop-one" not in repr(report)


@pytest.mark.parametrize("pages,issue", [
    ([{"data": [], "pagination_key": "x"},
      {"data": [], "pagination_key": "x"}], "ORDER_CURSOR_REPEATED_OR_INVALID"),
    ([{"data": [{"client_order_id": "a"}, {"client_order_id": "a"}],
       "pagination_key": None}], "ORDER_IDENTITY_MISSING_OR_DUPLICATE"),
    ([{"data": []}], "ORDER_CURSOR_TERMINATION_UNVERIFIED"),
    ([{"data": "bad", "pagination_key": None}], "ORDER_CURSOR_ENVELOPE_UNVERIFIED"),
])
def test_cursor_or_identity_anomalies_fail_closed(pages, issue):
    report = _probe(Client(Orders(pages)))
    assert report["issues"] == [issue]
    assert report["startup_authorized"] is False


def test_truncated_page_chain_is_bounded():
    orders = Orders([
        {"data": [], "pagination_key": "page-1"},
        {"data": [], "pagination_key": "page-2"},
    ])
    report = _probe(Client(orders), maximum_pages=2)
    assert report["issues"] == ["ORDER_PAGE_BOUND_EXCEEDED"]
    assert orders.calls == [None, "page-1"]


def test_probe_has_no_mutation_dispatch_dependencies():
    from pathlib import Path
    source = Path("app/webull/native_paper_readonly_probe.py").read_text(encoding="utf-8")
    for forbidden in ("place_order(", "cancel_order(", "replace_order(",
                      "dispatch_submit(", "dispatch_cancel(", "dispatch_replace(",
                      "OperationalRuntimeSession(", "reconcile_startup("):
        assert forbidden not in source

"""Native Webull order inventory must never silently discard cursor pages."""
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.webull.configuration import (
    ReconnectPolicy, RetryPolicy, WebSocketSettings, WebullConfiguration,
)
from app.webull.errors import ValidationError
from app.webull.transport import WebullBrokerTransport

NOW = datetime(2026, 12, 23, tzinfo=UTC)


class Http:
    def __init__(self, orders):
        self.orders = orders
        self.calls = []

    def get(self, path, query=None):
        self.calls.append((path, query))
        if path == "/openapi/account/list":
            return [{"account_id": "synthetic-paper"}]
        if path == "/openapi/trade/order/open":
            return self.orders
        raise AssertionError("unexpected endpoint")


class Log:
    def log(self, *args, **kwargs):
        pass


def _transport(response):
    configuration = WebullConfiguration(
        "https://api.sandbox.webull.com", "synthetic-paper",
        Decimal("5"),
        RetryPolicy(),
        ReconnectPolicy(),
        WebSocketSettings("wss://data-api.sandbox.webull.com/mqtt"),
    )
    http = Http(response)
    transport = WebullBrokerTransport(configuration, http, None, Log(), lambda: NOW)
    transport.connect()
    return transport, http


@pytest.mark.parametrize("cursor", [None, "next-page"])
def test_v3_envelope_cannot_be_mistaken_for_verified_single_page(cursor):
    transport, http = _transport({"data": [], "pagination_key": cursor})
    with pytest.raises(ValidationError, match="cursor completeness"):
        transport.get_orders()
    assert len(http.calls) == 2
    assert transport._known == {}


def test_full_legacy_page_rejected_before_parse_or_cache():
    transport, _ = _transport([{}] * 100)
    with pytest.raises(ValidationError, match="truncated"):
        transport.get_orders()
    assert transport._known == {}


def test_malformed_order_response_not_coerced_to_empty_inventory():
    transport, _ = _transport({"data": "not-a-list"})
    with pytest.raises(Exception):
        transport.get_orders()
    assert transport._known == {}


def test_empty_legacy_response_does_not_claim_v3_attestation():
    transport, _ = _transport([])
    assert transport.get_orders() == ()
    assert transport._known == {}
    # Legacy parsing compatibility does not attest to broker snapshot authority.
    assert not hasattr(transport, "account_inventory_authoritative")

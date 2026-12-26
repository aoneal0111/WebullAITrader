"""PR163 official SDK diagnostic transport must never invoke order POSTs."""
from types import SimpleNamespace

import pytest

from app.webull.http_client import WebullHttpClient
from app.webull.errors import ValidationError


class Limiter:
    def __init__(self):
        self.calls = 0

    def acquire(self):
        self.calls += 1


class Logger:
    def __init__(self):
        self.calls = []

    def log(self, *args, **kwargs):
        self.calls.append((args, kwargs))


class OrderSdk:
    def __init__(self):
        self.calls = []

    def place_order(self, *args, **kwargs):
        self.calls.append("place")
        raise AssertionError("PR163 order placement reached SDK")

    def replace_order(self, *args, **kwargs):
        self.calls.append("replace")
        raise AssertionError("PR163 order replacement reached SDK")

    def cancel_order(self, *args, **kwargs):
        self.calls.append("cancel")
        raise AssertionError("PR163 order cancellation reached SDK")

    def get_order_history(self, *args, **kwargs):
        self.calls.append("history")
        return {"data": []}


def make(read_only=True):
    sdk = OrderSdk()
    limiter = Limiter()
    logger = Logger()
    client = WebullHttpClient(
        SimpleNamespace(order_v3=sdk), limiter, logger,
        endpoint="https://api.sandbox.webull.com",
        pr163_read_only_recovery=read_only,
    )
    return client, sdk, limiter, logger


@pytest.mark.parametrize("path,payload", [
    ("/openapi/trade/order/place", {"account_id": "paper", "new_orders": []}),
    ("/openapi/trade/order/cancel", {"account_id": "paper", "client_order_id": "a"}),
    ("/openapi/trade/order/replace", {"account_id": "paper", "modify_orders": []}),
    ("/openapi/trade/order/unknown", {"account_id": "paper"}),
])
def test_pr163_transport_denies_any_post_before_sdk_or_side_effects(path, payload):
    client, sdk, limiter, logger = make()
    with pytest.raises(RuntimeError, match="PR163_BROKER_ORDER_MUTATIONS_NOT_AUTHORIZED"):
        client.post(path, payload=payload)
    assert sdk.calls == []
    assert limiter.calls == 0
    assert logger.calls == []


def test_pr163_transport_denies_even_malformed_payload():
    client, sdk, limiter, logger = make()
    with pytest.raises(RuntimeError, match="PR163_BROKER_ORDER_MUTATIONS_NOT_AUTHORIZED"):
        client.post("/openapi/trade/order/place", payload=object())
    assert sdk.calls == []
    assert limiter.calls == 0
    assert logger.calls == []


def test_pr163_transport_allows_history_get_as_non_authorizing_diagnostic():
    client, sdk, limiter, logger = make()
    assert client.get("/openapi/trade/order/history", query={
        "account_id": "paper",
    }) == {"data": []}
    assert sdk.calls == ["history"]
    assert limiter.calls == 1


@pytest.mark.parametrize("claimed", [None, 1, "true", object()])
def test_pr163_transport_mode_rejects_ambiguous_configuration(claimed):
    sdk = OrderSdk()
    with pytest.raises(ValidationError, match="PR163 recovery transport mode must be boolean"):
        WebullHttpClient(
            SimpleNamespace(order_v3=sdk), Limiter(), Logger(),
            pr163_read_only_recovery=claimed,
        )
    assert sdk.calls == []

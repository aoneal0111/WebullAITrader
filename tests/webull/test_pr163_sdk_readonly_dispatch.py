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


class FactoryGuard:
    def identity(self, service):
        return service

    def record(self, *args, **kwargs):
        pass


def _factory_config(**overrides):
    from app.configuration.models import TradingEnvironment

    values = dict(
        environment=TradingEnvironment.PAPER,
        live_trading_enabled=False,
        account_id="synthetic-paper",
        api_key="synthetic-key",
        api_secret="synthetic-secret",
        api_base_url="https://api.sandbox.webull.com",
        stream_url="wss://data-api.sandbox.webull.com/mqtt",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def test_pr163_real_broker_factory_enforces_read_only_through_adapter(monkeypatch):
    from app.live_execution import broker_factory

    sdk = OrderSdk()
    calls = []

    def account_list():
        calls.append("account_list")
        return {"data": [{"account_id": "synthetic-paper"}]}

    def positions(account_id):
        assert account_id == "synthetic-paper"
        calls.append("positions")
        return {"data": []}

    client = SimpleNamespace(
        account_v2=SimpleNamespace(
            get_account_list=account_list,
            get_account_position=positions,
        ),
        order_v3=sdk,
    )
    monkeypatch.setattr(broker_factory, "create_official_trade_client", lambda **kwargs: client)
    adapter = broker_factory.build_webull_broker(
        _factory_config(), request_guard=FactoryGuard(),
        pr163_read_only_recovery=True,
    )
    adapter.connect()
    assert adapter.get_positions() == ()
    assert adapter.get_fills() == ()
    assert calls == ["account_list", "positions"]
    assert sdk.calls == ["history"]

    # The real adapter binds a capability, but it cannot bypass read-only scope.
    # Invalid payload objects prove denial precedes serialization.
    for invoke in (
        lambda: adapter.submit_order(object()),
        lambda: adapter.cancel_order("unknown"),
        lambda: adapter.replace_order("unknown", object()),
    ):
        with pytest.raises(RuntimeError, match="PR163_BROKER_ORDER_MUTATIONS_NOT_AUTHORIZED"):
            invoke()

    # Even direct access to the underlying SDK wrapper stays deny-only.
    with pytest.raises(RuntimeError, match="PR163_BROKER_ORDER_MUTATIONS_NOT_AUTHORIZED"):
        adapter._transport.http.post("/openapi/trade/order/place", payload=object())
    assert sdk.calls == ["history"]
    adapter.disconnect()


@pytest.mark.parametrize("kind", ["live", "armed", "endpoint", "scoped_live", "missing_live_flag"])
def test_pr163_factory_rejects_unsafe_scope_before_sdk_construction(monkeypatch, kind):
    from app.configuration.models import TradingConfiguration, TradingEnvironment
    from app.live_execution import broker_factory

    configuration = _factory_config()
    if kind == "live":
        configuration.environment = TradingEnvironment.LIVE
    elif kind == "armed":
        configuration.live_trading_enabled = True
    elif kind == "endpoint":
        configuration.api_base_url = "https://api.webull.com"
    elif kind == "scoped_live":
        configuration.trading = TradingConfiguration(
            TradingEnvironment.LIVE, "synthetic-paper", "key", "secret",
            "https://api.sandbox.webull.com", configuration.stream_url,
        )
    else:
        del configuration.live_trading_enabled

    def unexpected(**kwargs):
        raise AssertionError("SDK construction reached with unsafe recovery scope")

    monkeypatch.setattr(broker_factory, "create_official_trade_client", unexpected)
    with pytest.raises(ValueError, match="PR163_READ_ONLY_RECOVERY_REQUIRES_PAPER_SANDBOX"):
        broker_factory.build_webull_broker(
            configuration, request_guard=FactoryGuard(),
            pr163_read_only_recovery=True,
        )


@pytest.mark.parametrize("claimed", [None, 1, "true", object()])
def test_pr163_factory_rejects_non_boolean_mode_before_sdk_construction(monkeypatch, claimed):
    from app.live_execution import broker_factory

    def unexpected(**kwargs):
        raise AssertionError("SDK construction reached with ambiguous recovery mode")

    monkeypatch.setattr(broker_factory, "create_official_trade_client", unexpected)
    with pytest.raises(ValueError, match="PR163 recovery transport mode must be boolean"):
        broker_factory.build_webull_broker(
            _factory_config(), request_guard=FactoryGuard(),
            pr163_read_only_recovery=claimed,
        )

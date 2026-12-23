"""Native PAPER probe setup errors must be distinguishable and sanitized."""
import json
from types import SimpleNamespace

import pytest

from app.webull.native_paper_readonly_probe import main, SANDBOX


def _config(**changes):
    trade = SimpleNamespace(
        api_base_url=SANDBOX, account_id="synthetic-paper",
        api_key="synthetic-key", api_secret="synthetic-secret",
        environment="PAPER",
    )
    configuration = SimpleNamespace(trading=trade, live_trading_enabled=False)
    for key, value in changes.items():
        if hasattr(trade, key):
            setattr(trade, key, value)
        else:
            setattr(configuration, key, value)
    return configuration


def _run(capsys):
    assert main(["--connect-readonly"]) == 2
    return json.loads(capsys.readouterr().out)


def test_config_load_error_is_categorical(monkeypatch, capsys):
    from app.configuration import loader
    def unavailable():
        raise RuntimeError("private access token must never leak")
    monkeypatch.setattr(loader, "load_configuration", unavailable)
    report = _run(capsys)
    assert report["issues"] == ["CONFIGURATION_LOAD_FAILED"]
    assert "private" not in repr(report)


@pytest.mark.parametrize("changes,reason", [
    ({"environment": "LIVE"}, "SANDBOX_SCOPE_INVALID"),
    ({"api_base_url": "https://api.webull.com"}, "SANDBOX_SCOPE_INVALID"),
    ({"live_trading_enabled": True}, "LIVE_TRADING_FLAG_ENABLED"),
    ({"api_key": ""}, "TRADING_CREDENTIALS_OR_ACCOUNT_MISSING"),
    ({"account_id": ""}, "TRADING_CREDENTIALS_OR_ACCOUNT_MISSING"),
])
def test_setup_gates_fail_before_sdk_initialization(monkeypatch, capsys, changes, reason):
    from app.configuration import loader
    from app.webull import http_client
    config = _config(**changes)
    monkeypatch.setattr(loader, "load_configuration", lambda: config)
    def forbidden(**kwargs):
        raise AssertionError("SDK initialization should not be attempted")
    monkeypatch.setattr(http_client, "create_official_trade_client", forbidden)
    report = _run(capsys)
    assert report["issues"] == [reason]
    assert report["startup_authorized"] is False


def test_sdk_initialization_failure_is_distinct_and_secret_free(monkeypatch, capsys):
    from app.configuration import loader
    from app.webull import http_client
    monkeypatch.setattr(loader, "load_configuration", lambda: _config())
    def fail(**kwargs):
        raise ValueError("synthetic-secret")
    monkeypatch.setattr(http_client, "create_official_trade_client", fail)
    report = _run(capsys)
    assert report["issues"] == ["WEBULL_SDK_INITIALIZATION_FAILED"]
    assert "synthetic-secret" not in repr(report)


def test_sdk_capability_issue_is_not_masked_by_setup(monkeypatch, capsys):
    from app.configuration import loader
    from app.webull import http_client
    monkeypatch.setattr(loader, "load_configuration", lambda: _config())
    class LegacyOrders:
        def get_order_open(self, account_id, page_size=None):
            raise AssertionError("legacy method must never be called")
    class Client:
        account_v2 = SimpleNamespace(
            get_account_list=lambda: [],
            get_account_position=lambda account_id: [],
        )
        order_v3 = LegacyOrders()
    monkeypatch.setattr(http_client, "create_official_trade_client", lambda **kw: Client())
    report = _run(capsys)
    assert report["issues"] == ["ORDER_PAGINATION_SDK_UPGRADE_REQUIRED"]
    assert report["startup_authorized"] is False

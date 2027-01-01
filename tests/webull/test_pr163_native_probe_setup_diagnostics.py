"""Probe configuration is explicit, sanitized, and isolated from runtime loader."""
import json
from types import SimpleNamespace

import pytest

from app.webull.native_paper_readonly_probe import main, SANDBOX


def _env(monkeypatch, **changes):
    values = dict(
        WEBULL_TRADING_ENVIRONMENT="PAPER",
        WEBULL_TRADING_API_BASE_URL=SANDBOX,
        WEBULL_ACCOUNT_ID="synthetic-paper",
        WEBULL_API_KEY="synthetic-key",
        WEBULL_API_SECRET="synthetic-secret",
        LIVE_TRADING_ENABLED="false",
    )
    values.update(changes)
    names = set(values) | {
        "WEBULL_TRADING_ACCOUNT_ID", "WEBULL_TRADING_APP_KEY",
        "WEBULL_TRADING_APP_SECRET", "WEBULL_API_BASE_URL",
        "TRADING_ENVIRONMENT",
    }
    for name in names:
        monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        if value is not None:
            monkeypatch.setenv(name, value)


def _run(capsys):
    assert main(["--connect-readonly"]) == 2
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("changes,issue", [
    ({"WEBULL_TRADING_ENVIRONMENT": "LIVE"}, "SANDBOX_SCOPE_INVALID"),
    ({"WEBULL_TRADING_API_BASE_URL": "https://api.webull.com"}, "SANDBOX_SCOPE_INVALID"),
    ({"LIVE_TRADING_ENABLED": "true"}, "LIVE_TRADING_FLAG_ENABLED_OR_INVALID"),
    ({"LIVE_TRADING_ENABLED": "unknown"}, "LIVE_TRADING_FLAG_ENABLED_OR_INVALID"),
    ({"WEBULL_API_KEY": None}, "TRADING_CREDENTIALS_OR_ACCOUNT_MISSING"),
    ({"WEBULL_ACCOUNT_ID": None}, "TRADING_CREDENTIALS_OR_ACCOUNT_MISSING"),
    ({"WEBULL_TRADING_APP_KEY": "partial"}, "PARTIAL_SCOPED_TRADING_IDENTITY"),
])
def test_unsafe_setup_blocks_before_sdk_initialization(monkeypatch, capsys, changes, issue):
    from app.webull import http_client
    _env(monkeypatch, **changes)
    def forbidden(**kwargs):
        raise AssertionError("SDK initialization must not happen")
    monkeypatch.setattr(http_client, "create_official_trade_client", forbidden)
    report = _run(capsys)
    assert report["issues"] == [issue]
    assert not report["startup_authorized"]


def test_sdk_initialization_error_is_sanitized(monkeypatch, capsys):
    from app.webull import http_client
    _env(monkeypatch)
    def fail(**kwargs):
        raise RuntimeError("synthetic-secret should not leak")
    monkeypatch.setattr(http_client, "create_official_trade_client", fail)
    report = _run(capsys)
    assert report["issues"] == ["WEBULL_SDK_INITIALIZATION_FAILED"]
    assert "synthetic-secret" not in repr(report)


def test_legacy_sdk_capability_is_reported_without_order_query(monkeypatch, capsys):
    from app.webull import http_client
    _env(monkeypatch)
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
    assert not report["startup_authorized"]


def test_existing_operational_loader_is_never_imported(monkeypatch, capsys):
    from app.webull import http_client
    _env(monkeypatch)
    monkeypatch.setattr(http_client, "create_official_trade_client",
                        lambda **kw: object())
    report = _run(capsys)
    assert report["issues"] == ["READ_ONLY_SDK_METHODS_MISSING"]
    assert not report["order_mutations_authorized"]

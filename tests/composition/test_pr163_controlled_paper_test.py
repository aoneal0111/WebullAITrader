"""Fresh native PAPER launcher boundaries; no network or operational authority."""
from __future__ import annotations

import json
from pathlib import Path
from inspect import signature
from types import SimpleNamespace

import pytest

from tools import atlas_pr163_controlled_paper_test as launcher


def settings(**changes):
    return {
        "WEBULL_TRADING_ENVIRONMENT": "PAPER",
        "LIVE_TRADING_ENABLED": "false",
        "WEBULL_ACCOUNT_ID": "example-paper-account",
        "WEBULL_API_KEY": "example-key",
        "WEBULL_API_SECRET": "example-secret",
        "WEBULL_API_BASE_URL": "https://api.sandbox.webull.com",
        "WEBULL_STREAM_URL": "wss://data-api.sandbox.webull.com:8883/mqtt",
        **changes,
    }


def test_fresh_environment_redirects_all_mutable_paths_and_drops_old_flags(tmp_path):
    old = tmp_path / "production.sqlite3"
    old.write_bytes(b"historical data")
    root = tmp_path / (launcher.PREFIX + "test")
    root.mkdir()
    env = launcher.build_environment(settings(
        EXECUTION_DATABASE_PATH=str(old),
        ATLAS_EQUITY_PAPER_EXPERIMENT=str(old),
        LOCALAPPDATA=str(tmp_path),
        ATLAS_GROK_EXECUTION_TRIAL=str(old),
        GROK_API_KEY="do-not-inherit",
        ATLAS_CRYPTO_SHARED_ALLOCATION_ENABLED="true",
        WARRIOR_FORWARD_PAPER_ENABLED="false",
        QUICK_SCALPER_ENABLED="false",
        PYTHONPATH=str(tmp_path),
    ), root)
    assert all(Path(env[name]).is_relative_to(root) for name in launcher.PATHS)
    assert Path(env["LOCALAPPDATA"]).is_relative_to(root)
    assert env["PYTHONPATH"] == str(launcher.SOURCE_ROOT)
    assert "ATLAS_GROK_EXECUTION_TRIAL" not in env
    assert "GROK_API_KEY" not in env
    assert env["ATLAS_CRYPTO_SHARED_ALLOCATION_ENABLED"] == "false"
    config = launcher.validate_configuration(env)
    assert config.warrior_forward_paper_enabled and config.quick_scalper_enabled
    assert config.daily_research_enabled and config.paper_controller_enabled
    assert not config.grok_paper_entries_enabled
    assert old.read_bytes() == b"historical data"


@pytest.mark.parametrize("changes", [
    {"WEBULL_TRADING_ENVIRONMENT": "LIVE"},
    {"LIVE_TRADING_ENABLED": "true"},
    {"TRADING_ENVIRONMENT": "LIVE"},
])
def test_explicit_paper_scope_never_overrides_unsafe_trading_declaration(tmp_path, changes):
    with pytest.raises(launcher.ControlledPaperError):
        launcher.build_environment(settings(**changes), tmp_path)


@pytest.mark.parametrize("changes", [
    {"WEBULL_API_BASE_URL": "https://api.webull.com"},
    {"WEBULL_STREAM_URL": "ws://data-api.sandbox.webull.com:8883/mqtt"},
    {"WEBULL_STREAM_URL": "wss://example.org:8883/mqtt"},
    {"WEBULL_MARKET_DATA_ENVIRONMENT": "PRODUCTION"},
    {"WEBULL_API_SECRET": ""},
])
def test_invalid_account_endpoint_or_scope_blocks_before_desktop(tmp_path, changes):
    with pytest.raises(ValueError):
        launcher.validate_configuration(launcher.build_environment(settings(**changes), tmp_path))


def test_production_market_data_needs_separate_scope_and_smoke_loses_secrets(tmp_path):
    source = settings(
        WEBULL_MARKET_DATA_ENVIRONMENT="PRODUCTION",
        WEBULL_MARKET_DATA_APP_KEY="other-key",
        WEBULL_MARKET_DATA_APP_SECRET="other-secret",
        WEBULL_MARKET_DATA_API_BASE_URL="https://api.webull.com",
        WEBULL_MARKET_DATA_STREAM_URL="wss://data-api.webull.com:8883/mqtt",
    )
    checked = launcher.validate_configuration(launcher.build_environment(source, tmp_path))
    assert checked.environment.value == "PAPER"
    assert checked.market_data.environment.value == "PRODUCTION"
    smoke = launcher.build_environment(source, tmp_path, smoke=True)
    assert smoke["QT_QPA_PLATFORM"] == "offscreen"
    assert not {"example-paper-account", "example-key", "example-secret",
                "other-key", "other-secret"}.intersection(smoke.values())
    launcher.validate_configuration(smoke)
    source["WEBULL_MARKET_DATA_APP_KEY"] = source["WEBULL_API_KEY"]
    source["WEBULL_MARKET_DATA_APP_SECRET"] = source["WEBULL_API_SECRET"]
    with pytest.raises(Exception, match="distinct identities"):
        launcher.validate_configuration(launcher.build_environment(source, tmp_path))


def test_root_claim_is_one_use_and_non_authoritative(tmp_path, monkeypatch):
    root = tmp_path / (launcher.PREFIX + "fresh")
    root.mkdir()
    root = root.resolve()
    monkeypatch.chdir(root)
    receipt = launcher._claim_fresh_root(root)
    content = json.loads(receipt.read_text())
    assert content["state"] == "PREPARING"
    assert content["scope"] == "FRESH_LOCAL_SIMULATOR_ONLY"
    assert content["broker_order_mutations_authorized"] is False
    assert content["historical_recovery_authorized"] is False
    assert content["operational_start_authorized"] is False
    launcher._write_receipt(receipt, state="CLOSED")
    with pytest.raises(launcher.ControlledPaperError, match="FRESH_SINGLE_USE"):
        launcher._claim_fresh_root(root)
    assert json.loads(receipt.read_text())["state"] == "CLOSED"


def test_nonempty_folder_rejected_without_touching_historical_ledger(tmp_path, monkeypatch):
    root = tmp_path / (launcher.PREFIX + "old")
    root.mkdir()
    root = root.resolve()
    ledger = root / "paper-execution.sqlite3"
    ledger.write_bytes(b"old ledger")
    monkeypatch.chdir(root)
    with pytest.raises(launcher.ControlledPaperError):
        launcher._claim_fresh_root(root)
    assert ledger.read_bytes() == b"old ledger"
    assert not (root / "test-session.json").exists()


def test_actual_desktop_default_factory_is_readonly_for_paper(monkeypatch):
    from app.composition import desktop_broker_runtime as runtime
    from app.configuration import TradingEnvironment

    calls = []

    def broker(config, **kwargs):
        calls.append((config, kwargs))
        return "broker"

    monkeypatch.setattr(runtime, "build_webull_broker", broker)
    factory = signature(runtime.create_configured_desktop_broker_driver).parameters[
        "webull_broker_factory"
    ].default
    paper = SimpleNamespace(environment=TradingEnvironment.PAPER)
    assert factory(paper) == "broker"
    assert calls == [(paper, {"pr163_read_only_recovery": True})]
    # This does not modify the explicitly separate (still gated) LIVE factory.
    other = SimpleNamespace(environment=TradingEnvironment.TEST)
    assert factory(other) == "broker"
    assert calls[-1] == (other, {})

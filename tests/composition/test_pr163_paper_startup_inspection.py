"""Fail-closed desktop-entrypoint startup inspection contract.

All tests use a newly created disposable PAPER SQLite path, never a Webull
client, operational capture, or the operator's persisted account inventory.
"""
from pathlib import Path

import pytest

import app.composition.desktop as desktop
from app.configuration.loader import load_configuration
from app.composition.paper_startup_inspection import PaperStartupInspectionComplete


def _deny(*_args, **_kwargs):
    raise AssertionError("OPERATIONAL_DESKTOP_CONSTRUCTION_REACHED")


def _isolated_root(tmp_path):
    root = tmp_path / "atlas-pr163-inspection-test"
    root.mkdir()
    return root


def _make_config(overrides=None):
    flags = {
        "WEBULL_TRADING_ENVIRONMENT": "PAPER",
        "LIVE_TRADING_ENABLED": "false",
        "WARRIOR_FORWARD_PAPER_ENABLED": "false",
        "QUICK_SCALPER_ENABLED": "false",
        "ATLAS_GROK_PAPER_ENTRIES_ENABLED": "false",
    }
    flags.update(overrides or {})
    return load_configuration(flags)


def test_inspection_constructs_real_local_gateway_then_aborts_desktop(tmp_path, monkeypatch):
    root = _isolated_root(tmp_path)
    database = root / "inspection.sqlite3"
    monkeypatch.setattr(desktop, "load_configuration", lambda: _make_config())
    monkeypatch.setattr(desktop, "create_desktop_intelligence_composition", _deny)
    monkeypatch.setattr(desktop, "create_desktop_market_services", _deny)
    monkeypatch.setattr(desktop, "create_paper_trading_command_composition", _deny)
    with pytest.raises(PaperStartupInspectionComplete) as caught:
        desktop.create_desktop_composition(
            startup_inspection_only=True,
            paper_persistence_path=database,
        )
    report = caught.value.report
    assert report["paper_gateway_constructed"] is True
    assert report["desktop_composition_constructed"] is False
    assert report["orders_seen"] == 0
    assert report["operational_start_authorized"] is False
    assert report["paper_entries_authorized"] is False
    assert report["broker_connected"] is False
    assert report["authoritative_account_inventory_verified"] is False
    assert report["order_mutations_attempted"] is False
    assert database.is_file()


@pytest.mark.parametrize("flags", [
    {"WARRIOR_FORWARD_PAPER_ENABLED": "true"},
    {"QUICK_SCALPER_ENABLED": "true"},
    {"LIVE_TRADING_ENABLED": "true"},
    {"WEBULL_TRADING_ENVIRONMENT": "LIVE"},
])
def test_inspection_refuses_enabled_trading_configuration(tmp_path, monkeypatch, flags):
    root = _isolated_root(tmp_path)
    database = root / "inspection.sqlite3"
    monkeypatch.setattr(desktop, "load_configuration", lambda: _make_config(flags))
    with pytest.raises(ValueError):
        desktop.create_desktop_composition(
            startup_inspection_only=True,
            paper_persistence_path=database,
        )
    assert not database.exists()


@pytest.mark.parametrize("bad_path", [
    None,
    "inspection.sqlite3",
    Path("/tmp/production.sqlite3"),
])
def test_inspection_refuses_unverified_database_paths(monkeypatch, bad_path):
    monkeypatch.setattr(desktop, "load_configuration", lambda: _make_config())
    with pytest.raises(ValueError):
        desktop.create_desktop_composition(
            startup_inspection_only=True,
            paper_persistence_path=bad_path,
        )


def test_inspection_refuses_any_injected_broker_driver(tmp_path, monkeypatch):
    root = _isolated_root(tmp_path)
    database = root / "inspection.sqlite3"
    monkeypatch.setattr(desktop, "load_configuration", lambda: _make_config())
    with pytest.raises(ValueError):
        desktop.create_desktop_composition(
            startup_inspection_only=True,
            paper_persistence_path=database,
            driver_factory=_deny,
        )
    assert not database.exists()


def test_inspection_never_reuses_existing_disposable_database(tmp_path, monkeypatch):
    root = _isolated_root(tmp_path)
    database = root / "inspection.sqlite3"
    database.write_bytes(b"DO_NOT_READ_OR_OVERWRITE")
    monkeypatch.setattr(desktop, "load_configuration", lambda: _make_config())
    with pytest.raises(ValueError):
        desktop.create_desktop_composition(
            startup_inspection_only=True,
            paper_persistence_path=database,
        )
    assert database.read_bytes() == b"DO_NOT_READ_OR_OVERWRITE"

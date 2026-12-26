"""Real desktop entrypoint probes restored disposable PAPER orders and aborts.

No Webull, default launcher, operational database, or order mutation is used.
"""
import pytest

import app.composition.desktop as desktop
from app.composition.paper_startup_inspection import PaperStartupInspectionComplete
from app.configuration.loader import load_configuration
from app.services.order_command_factory import OrderEntryCommand
from tests.test_support.session_clock import create_session_paper_composition
from decimal import Decimal


def _configuration(overrides=None):
    flags = {
        "WEBULL_TRADING_ENVIRONMENT": "PAPER",
        "LIVE_TRADING_ENABLED": "false",
        "WARRIOR_FORWARD_PAPER_ENABLED": "false",
        "QUICK_SCALPER_ENABLED": "false",
        "ATLAS_GROK_PAPER_ENTRIES_ENABLED": "false",
    }
    flags.update(overrides or {})
    return load_configuration(flags)


def _deny(*_args, **_kwargs):
    raise AssertionError("OPERATIONAL_DESKTOP_CONSTRUCTION_REACHED")


def _seed_existing_order(database):
    seed = create_session_paper_composition(persistence_path=database)
    try:
        request = seed.order_command_factory.create_placement_request(
            OrderEntryCommand(
                symbol="PMI", side="BUY", quantity=Decimal("25"),
                order_type="LIMIT", limit_price=Decimal("10"), stop_price=None,
                time_in_force="DAY",
                strategy_lifecycle_id="WARRIOR_MOMENTUM|PMI|recovery-probe",
                metadata={"source": "synthetic-probe"},
            )
        )
        assert seed.trading_service.place_order(request).success
        before = seed.order_book.history()
        assert len(before) == 1
    finally:
        seed.close()
    return before


def test_existing_synthetic_orders_inspected_without_operational_desktop(
    tmp_path, monkeypatch,
):
    root = tmp_path / "atlas-pr163-recovery-orders"
    root.mkdir()
    database = root / "recovery.sqlite3"
    before = _seed_existing_order(database)
    monkeypatch.setattr(desktop, "load_configuration", _configuration)
    monkeypatch.setattr(desktop, "create_desktop_intelligence_composition", _deny)
    monkeypatch.setattr(desktop, "create_desktop_market_services", _deny)
    with pytest.raises(PaperStartupInspectionComplete) as caught:
        desktop.create_desktop_composition(
            startup_recovery_probe_only=True, paper_persistence_path=database,
        )
    report = caught.value.report
    assert report["orders_seen"] == 1
    assert report["working_buy_orders"] == 1
    assert report["desktop_composition_constructed"] is False
    assert report["operational_start_authorized"] is False
    assert report["paper_entries_authorized"] is False
    assert report["broker_connected"] is False
    assert report["order_mutations_attempted"] is False
    assert database.is_file()

    restored = create_session_paper_composition(
        persistence_path=database, order_mutations_enabled=False,
    )
    try:
        assert restored.order_book.history() == before
    finally:
        restored.close()


@pytest.mark.parametrize("flags", [
    {"WARRIOR_FORWARD_PAPER_ENABLED": "true"},
    {"QUICK_SCALPER_ENABLED": "true"},
    {"LIVE_TRADING_ENABLED": "true"},
    {"WEBULL_TRADING_ENVIRONMENT": "LIVE"},
])
def test_recovery_probe_rejects_unsafe_configuration(tmp_path, monkeypatch, flags):
    root = tmp_path / "atlas-pr163-recovery-denied"
    root.mkdir()
    database = root / "recovery.sqlite3"
    _seed_existing_order(database)
    monkeypatch.setattr(desktop, "load_configuration", lambda: _configuration(flags))
    monkeypatch.setattr(desktop, "create_desktop_intelligence_composition", _deny)
    monkeypatch.setattr(desktop, "create_desktop_market_services", _deny)
    # The configuration loader itself refuses LIVE without mandatory LIVE
    # settings. That earlier rejection is the correct fail-closed boundary;
    # do not supply LIVE credentials merely to reach the probe's own guard.
    expected = (
        "missing required live settings"
        if flags.get("WEBULL_TRADING_ENVIRONMENT") == "LIVE"
        else "RECOVERY_PROBE_SAFE_PAPER_CONFIGURATION_REQUIRED"
    )
    original_bytes = database.read_bytes()
    with pytest.raises(ValueError, match=expected):
        desktop.create_desktop_composition(
            startup_recovery_probe_only=True, paper_persistence_path=database,
        )
    assert database.read_bytes() == original_bytes


def test_recovery_probe_rejects_injected_broker(tmp_path, monkeypatch):
    root = tmp_path / "atlas-pr163-recovery-broker"
    root.mkdir()
    database = root / "recovery.sqlite3"
    _seed_existing_order(database)
    monkeypatch.setattr(desktop, "load_configuration", _configuration)
    with pytest.raises(ValueError, match="RECOVERY_PROBE_SAFE_PAPER_CONFIGURATION_REQUIRED"):
        desktop.create_desktop_composition(
            startup_recovery_probe_only=True,
            paper_persistence_path=database,
            driver_factory=_deny,
        )


def test_recovery_probe_rejects_non_disposable_database(tmp_path, monkeypatch):
    database = tmp_path / "production.sqlite3"
    _seed_existing_order(database)
    monkeypatch.setattr(desktop, "load_configuration", _configuration)
    with pytest.raises(ValueError, match="RECOVERY_PROBE_EXISTING_DISPOSABLE_DATABASE_REQUIRED"):
        desktop.create_desktop_composition(
            startup_recovery_probe_only=True, paper_persistence_path=database,
        )


def test_recovery_probe_rejects_simultaneous_inspection_modes(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop, "load_configuration", _configuration)
    with pytest.raises(ValueError, match="ONLY_ONE_STARTUP_PROBE_ALLOWED"):
        desktop.create_desktop_composition(
            startup_recovery_probe_only=True, startup_inspection_only=True,
        )

"""PR163 operational GUI startup refuses before broker/gateway construction.

This is a negative safety test only, never an operator authorization mechanism.
"""
from pathlib import Path

import pytest


def test_operational_launcher_refuses_before_driver_and_store(tmp_path, monkeypatch):
    from app.composition import desktop
    original = tmp_path / "untouched.sqlite3"
    calls = []
    def forbidden_driver():
        calls.append("driver")
        raise AssertionError("broker driver must not be constructed")
    def forbidden_paper_composition(*args, **kwargs):
        calls.append("paper")
        raise AssertionError("PAPER gateway must not be constructed")
    def forbidden_load(*args, **kwargs):
        calls.append("configuration")
        raise AssertionError("configuration must not be loaded after hard gate")
    monkeypatch.setattr(desktop, "create_paper_trading_command_composition",
                        forbidden_paper_composition)
    monkeypatch.setattr(desktop, "load_configuration", forbidden_load)
    monkeypatch.setattr(desktop, "OperationsBus",
                        lambda: (_ for _ in ()).throw(AssertionError("bus allocated")))
    monkeypatch.setattr(desktop.performance_diagnostics, "start_run",
                        lambda: (_ for _ in ()).throw(AssertionError("diagnostics started")))
    with pytest.raises(RuntimeError, match="OPERATIONAL_ATLAS_START_NOT_AUTHORIZED"):
        desktop.create_desktop_composition(
            driver_factory=forbidden_driver,
            paper_persistence_path=original,
            operational_launcher=True,
        )
    assert calls == []
    assert not original.exists()


def test_operational_launcher_does_not_consume_preflight_as_lease(tmp_path):
    from app.composition.desktop import create_desktop_composition
    from app.paper_gateway.pr163_simulator_recovery_preflight import (
        inspect_simulator_recovery_preflight,
    )
    report = inspect_simulator_recovery_preflight(
        database_path=tmp_path / "missing.sqlite3",
    )
    assert report["operational_start_authorized"] is False
    with pytest.raises(RuntimeError, match="OPERATIONAL_ATLAS_START_NOT_AUTHORIZED"):
        create_desktop_composition(
            paper_persistence_path=tmp_path / "missing.sqlite3",
            operational_launcher=True,
        )
    assert not (tmp_path / "missing.sqlite3").exists()


def test_operational_entrypoint_never_bypasses_hard_gate():
    source = Path("app/gui/app.py").read_text(encoding="utf-8")
    assert "operational_launcher=True" in source
    desktop = Path("app/composition/desktop.py").read_text(encoding="utf-8")
    assert 'if operational_launcher:' in desktop
    assert "OPERATIONAL_ATLAS_START_NOT_AUTHORIZED" in desktop

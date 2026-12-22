"""PR163: configured GUI startup must abort before PAPER order side effects.

This is a deliberate operational-start denial, not a permit or broker test.
The real default GUI passes operational_launcher=True. An explicit future
reviewed lease design is required before this guard can be changed.
"""
from pathlib import Path

import pytest

import app.composition.desktop as desktop
import app.gui.app as gui_app


@pytest.mark.parametrize("options", [
    {},
    {"startup_inspection_only": True},
    {"startup_recovery_probe_only": True},
    {"paper_persistence_path": Path("not-an-operational-database.sqlite3")},
])
def test_operational_start_fails_before_configuration_gateway_or_broker(
    monkeypatch, options,
):
    def forbid(*_args, **_kwargs):
        raise AssertionError("OPERATIONAL_START_SIDE_EFFECT_REACHED")

    monkeypatch.setattr(desktop, "load_configuration", forbid)
    monkeypatch.setattr(desktop, "create_desktop_intelligence_composition", forbid)
    monkeypatch.setattr(desktop, "create_desktop_market_services", forbid)
    monkeypatch.setattr(desktop, "create_paper_trading_command_composition", forbid)
    with pytest.raises(RuntimeError, match="OPERATIONAL_ATLAS_START_NOT_AUTHORIZED"):
        desktop.create_desktop_composition(
            operational_launcher=True, **options,
        )


def test_gui_launcher_explicitly_requests_operational_guard():
    import inspect
    source = inspect.getsource(gui_app.main)
    assert "operational_launcher=True" in source
    assert "create_desktop_composition(" in source


def test_default_synthetic_constructor_does_not_request_operational_lease():
    import inspect
    signature = inspect.signature(desktop.create_desktop_composition)
    assert signature.parameters["operational_launcher"].default is False

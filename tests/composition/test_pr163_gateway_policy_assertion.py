"""Inspection must verify its actual gateway dispatch policy, not trust arguments.

No operational composition or broker is created. A synthetic factory deliberately
returns a mutation-enabled gateway to prove the hard abort before order reads.
"""
from types import SimpleNamespace

import pytest

import app.composition.desktop as desktop
import app.paper_trading.command_composition as commands_module
from app.configuration.loader import load_configuration


def test_startup_inspection_rejects_mutation_enabled_gateway(tmp_path, monkeypatch):
    root = tmp_path / "atlas-pr163-inspection-deny-gateway"
    root.mkdir()
    database = root / "inspection.sqlite3"
    flags = {
        "WEBULL_TRADING_ENVIRONMENT": "PAPER",
        "LIVE_TRADING_ENABLED": "false",
        "WARRIOR_FORWARD_PAPER_ENABLED": "false",
        "QUICK_SCALPER_ENABLED": "false",
        "ATLAS_GROK_PAPER_ENTRIES_ENABLED": "false",
    }
    monkeypatch.setattr(desktop, "load_configuration", lambda: load_configuration(flags))
    closed = []
    received = []

    def fake_factory(**kwargs):
        received.append(kwargs)
        return SimpleNamespace(
            gateway=SimpleNamespace(order_mutations_enabled=True),
            close=lambda: closed.append(True),
        )

    def forbidden_read(*_args, **_kwargs):
        raise AssertionError("INSPECTION_READ_BEFORE_GATEWAY_FIREWALL_VERIFIED")

    monkeypatch.setattr(commands_module, "create_paper_trading_command_composition", fake_factory)
    import tools.atlas_pr163_readonly_reconciliation as read_model
    monkeypatch.setattr(read_model, "inspect_paper_order_book", forbidden_read)
    with pytest.raises(RuntimeError, match="INSPECTION_GATEWAY_MUTATION_FIREWALL_NOT_ACTIVE"):
        desktop.create_desktop_composition(
            startup_inspection_only=True, paper_persistence_path=database,
        )
    assert len(received) == 1
    assert received[0]["order_mutations_enabled"] is False
    assert closed == [True]
    assert not database.exists()

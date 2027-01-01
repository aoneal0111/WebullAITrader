"""Behavioral startup quarantine gate tests with no broker or order database."""
import pytest

from app.composition.paper_startup_quarantine_gate import (
    reconcile_protection_after_confirmed_quarantine,
)


@pytest.mark.parametrize("uncertain", [False, None, 0])
def test_uncertain_quarantine_closes_before_any_stop_mutation(uncertain):
    calls = []

    def close():
        calls.append("close")

    def forbidden_reconcile():
        calls.append("reconcile")
        raise AssertionError("STOP_MUTATION_AFTER_FAILED_BUY_QUARANTINE")

    with pytest.raises(RuntimeError, match="working BUY cancellation is unconfirmed"):
        reconcile_protection_after_confirmed_quarantine(
            quarantine_ok=uncertain,
            close_commands=close,
            reconcile_protection=forbidden_reconcile,
        )
    assert calls == ["close"]


def test_confirmed_quarantine_allows_exactly_one_protection_reconcile():
    calls = []
    result = reconcile_protection_after_confirmed_quarantine(
        quarantine_ok=True,
        close_commands=lambda: calls.append("close"),
        reconcile_protection=lambda: calls.append("reconcile") or ("PMI",),
    )
    assert result == ("PMI",)
    assert calls == ["reconcile"]


def test_reconciliation_error_closes_before_propagation():
    calls = []

    def failed_reconcile():
        calls.append("reconcile")
        raise RuntimeError("STOP_RECONCILIATION_FAILED")

    with pytest.raises(RuntimeError, match="STOP_RECONCILIATION_FAILED"):
        reconcile_protection_after_confirmed_quarantine(
            quarantine_ok=True,
            close_commands=lambda: calls.append("close"),
            reconcile_protection=failed_reconcile,
        )
    assert calls == ["reconcile", "close"]


def test_operational_desktop_uses_the_guard_before_protection():
    # Source-level wiring assertion supplements the behavioral tests above.
    import inspect
    from app.composition.desktop import create_desktop_composition

    source = inspect.getsource(create_desktop_composition)
    assert "reconcile_protection_after_confirmed_quarantine(" in source
    assert "reconcile_protection=autonomous_paper_bridge.reconcile_protection" in source
    assert "quarantine_ok=quarantine_ok" in source

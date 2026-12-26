"""PR163 operational recovery cannot construct a mutating command graph.

The simulator test path remains independent; real operation requires a future
external, account-bound mutation lease protocol that does not exist yet.
"""
import pytest

from app.paper_trading.command_composition import (
    create_paper_trading_command_composition,
)


@pytest.mark.parametrize("mutations,read_only", [
    (True, False),
    (False, False),
    (False, True),
    (True, True),
])
def test_operational_recovery_rejected_before_store_construction(
    tmp_path, mutations, read_only, monkeypatch,
):
    import app.paper_trading.command_composition as composition

    def impossible_store(*args, **kwargs):
        raise AssertionError("durable store constructed before approval")

    monkeypatch.setattr(composition, "DurablePaperExecutionStore", impossible_store)
    path = tmp_path / "untouched.sqlite3"
    with pytest.raises(RuntimeError, match="PR163_OPERATIONAL_PAPER_MUTATION_LEASE_NOT_AUTHORIZED"):
        create_paper_trading_command_composition(
            persistence_path=str(path),
            operational_recovery=True,
            order_mutations_enabled=mutations,
            store_read_only=read_only,
        )
    assert not path.exists()


def test_operational_recovery_does_not_accept_diagnostic_evidence_as_lease(tmp_path):
    from app.paper_gateway.pr163_recovery_protocol import (
        evaluate_recovery_protocol,
    )
    report = evaluate_recovery_protocol(release={}, journal={})
    assert report["mutation_lease_issued"] is False
    with pytest.raises(RuntimeError, match="PR163_OPERATIONAL_PAPER_MUTATION_LEASE_NOT_AUTHORIZED"):
        create_paper_trading_command_composition(
            operational_recovery=True,
            persistence_path=str(tmp_path / "missing.sqlite3"),
        )
    assert not (tmp_path / "missing.sqlite3").exists()


def test_gui_operational_entrypoint_remains_blocked_before_command_creation(tmp_path):
    from app.composition.desktop import create_desktop_composition
    with pytest.raises(RuntimeError, match="OPERATIONAL_ATLAS_START_NOT_AUTHORIZED"):
        create_desktop_composition(
            operational_launcher=True,
            paper_persistence_path=tmp_path / "missing.sqlite3",
        )
    assert not (tmp_path / "missing.sqlite3").exists()


@pytest.mark.parametrize("claimed", [True, 1, "true", None, (), 0, ""])
def test_ambiguous_operational_recovery_values_fail_before_all_side_effects(
    tmp_path, monkeypatch, claimed,
):
    import app.paper_trading.command_composition as composition

    def forbidden_store(*args, **kwargs):
        raise AssertionError("Store constructed for untrusted recovery claim")

    monkeypatch.setattr(
        composition, "DurablePaperExecutionStore", forbidden_store,
    )
    target = tmp_path / "never-created.sqlite3"
    with pytest.raises(
        RuntimeError,
        match="PR163_OPERATIONAL_PAPER_MUTATION_LEASE_NOT_AUTHORIZED",
    ):
        create_paper_trading_command_composition(
            operational_recovery=claimed, persistence_path=str(target),
        )
    assert not target.exists()

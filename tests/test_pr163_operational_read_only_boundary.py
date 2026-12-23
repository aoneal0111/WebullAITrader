"""PR163 operational diagnostics never dispatch or replay order mutations."""
from types import SimpleNamespace

import pytest

from app import operational_main
from test_operational_main import install_fakes


@pytest.mark.parametrize("entry", ("check", "observation"))
def test_pending_mutation_blocks_before_connection(monkeypatch, tmp_path, entry):
    broker, _ = install_fakes(
        monkeypatch, tmp_path,
        pending=(SimpleNamespace(state="AUTHORIZED"),),
    )
    def forbidden(*args, **kwargs):
        raise AssertionError("diagnostic must not invoke recovery")
    monkeypatch.setattr(operational_main, "reconcile_startup", forbidden, raising=False)
    if entry == "check":
        assert operational_main.check_startup() == 2
    else:
        with pytest.raises(RuntimeError, match="pending"):
            operational_main.run_observation(max_cycles=1)
    assert broker.connected is False
    assert broker.submit_calls == broker.cancel_calls == broker.replace_calls == 0


@pytest.mark.parametrize("entry", ("check", "observation"))
def test_clean_diagnostic_never_calls_recovery(monkeypatch, tmp_path, entry):
    broker, _ = install_fakes(monkeypatch, tmp_path)
    def forbidden(*args, **kwargs):
        raise AssertionError("diagnostic must not invoke recovery")
    monkeypatch.setattr(operational_main, "reconcile_startup", forbidden, raising=False)
    if entry == "check":
        assert operational_main.check_startup() == 0
    else:
        assert operational_main.run_observation(max_cycles=1) == 0
    assert broker.connected is True
    assert broker.submit_calls == broker.cancel_calls == broker.replace_calls == 0


def test_operational_module_does_not_reference_recovery_dispatch():
    from pathlib import Path
    code = Path("app/operational_main.py").read_text(encoding="utf-8")
    assert "reconcile_startup(" not in code
    assert "from app.live_execution.recovery import reconcile_startup" not in code
    assert "broker.submit_order(" not in code
    assert "broker.cancel_order(" not in code
    assert "broker.replace_order(" not in code


@pytest.mark.parametrize("entry", ("check", "observation"))
def test_pending_state_appearing_during_account_read_fails_closed(
    monkeypatch, tmp_path, entry,
):
    broker, _ = install_fakes(monkeypatch, tmp_path)
    runtime = operational_main.build_operational_runtime(
        operational_main.load_configuration(),
    )
    real_poll = operational_main.poll_broker_account

    def poll_then_pending(*args, **kwargs):
        snapshot = real_poll(*args, **kwargs)
        runtime.execution_journal.pending = (SimpleNamespace(state="PREPARED"),)
        return snapshot

    monkeypatch.setattr(operational_main, "poll_broker_account", poll_then_pending)
    if entry == "check":
        assert operational_main.check_startup() == 2
    else:
        with pytest.raises(RuntimeError, match="mutation"):
            operational_main.run_observation(max_cycles=1)
    assert broker.submit_calls == broker.cancel_calls == broker.replace_calls == 0

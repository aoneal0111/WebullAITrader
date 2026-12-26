"""Recovery dispatch is opt-in; ambiguous or duplicate inventories fail closed."""
import pytest

from app.authorization import AuthorizationRegistry, consume
from app.live_execution.order_translation import translate_order
from app.live_execution.recovery import (
    DurableExecutionJournal, MutationState, reconcile_startup,
)
from test_live_execution import NOW, MockBroker, authorize, broker_order


def _authorized_recovery(tmp_path):
    validated, registry = authorize(
        registry=AuthorizationRegistry(tmp_path / "auth.sqlite3"),
    )
    request = translate_order(validated, NOW)
    journal = DurableExecutionJournal(tmp_path / "exec.sqlite3")
    journal.prepare(
        "SUBMIT:req-1", "SUBMIT", "req-1",
        validated.authorization.authorization_id, request, NOW,
    )
    consume(registry, validated.intent, validated.authorization, NOW)
    return journal, registry, request


def test_missing_broker_order_cannot_replay_by_default(tmp_path):
    journal, registry, _ = _authorized_recovery(tmp_path)
    broker = MockBroker()
    results = reconcile_startup(journal, broker, registry, NOW)
    assert len(results) == 1
    assert results[0].state is MutationState.AUTHORIZED
    assert journal.get("SUBMIT:req-1").state is MutationState.AUTHORIZED
    assert broker.submissions == []
    assert reconcile_startup(journal, broker, registry, NOW)[0].state is MutationState.AUTHORIZED
    assert broker.submissions == []


def test_matching_broker_order_can_acknowledge_without_replaying(tmp_path):
    journal, registry, request = _authorized_recovery(tmp_path)
    broker = MockBroker()
    broker.orders = (broker_order(request),)
    result = reconcile_startup(journal, broker, registry, NOW)
    assert result[0].state is MutationState.ACKNOWLEDGED
    assert broker.submissions == []


def test_duplicate_broker_inventory_blocks_before_any_transition(tmp_path):
    journal, registry, request = _authorized_recovery(tmp_path)
    broker = MockBroker()
    order = broker_order(request)
    broker.orders = (order, order)
    with pytest.raises(ValueError, match="duplicate broker order identities"):
        reconcile_startup(journal, broker, registry, NOW, allow_recovery_dispatch=True)
    assert journal.get("SUBMIT:req-1").state is MutationState.PREPARED
    assert broker.submissions == []


@pytest.mark.parametrize("value", [None, 1, "true"])
def test_invalid_dispatch_gate_never_executes(tmp_path, value):
    journal, registry, _ = _authorized_recovery(tmp_path)
    broker = MockBroker()
    with pytest.raises(ValueError, match="explicit"):
        reconcile_startup(
            journal, broker, registry, NOW, allow_recovery_dispatch=value,
        )
    assert journal.get("SUBMIT:req-1").state is MutationState.PREPARED
    assert broker.submissions == []


def test_legacy_explicit_dispatch_remains_test_only(tmp_path):
    journal, registry, _ = _authorized_recovery(tmp_path)
    broker = MockBroker()
    recovered = reconcile_startup(
        journal, broker, registry, NOW, allow_recovery_dispatch=True,
    )
    assert recovered[0].state is MutationState.ACKNOWLEDGED
    assert len(broker.submissions) == 1


def test_operational_check_and_observation_never_call_recovery():
    from pathlib import Path
    source = Path("app/operational_main.py").read_text(encoding="utf-8")
    assert "reconcile_startup(" not in source
    assert "allow_recovery_dispatch=True" not in source

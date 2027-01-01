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


@pytest.mark.parametrize("dispatch", [False, True])
def test_capability_bound_recovery_cannot_acknowledge_or_replay(tmp_path, dispatch):
    from app.live_execution.webull_adapter import WebullAdapter

    class ForbiddenHistory(MockBroker):
        def get_orders(self):
            raise AssertionError("operational recovery read broker inventory")
        def submit_order(self, request):
            raise AssertionError("operational recovery dispatched a command")

    journal, registry, _ = _authorized_recovery(tmp_path)
    adapter = WebullAdapter(ForbiddenHistory())
    adapter.connect()
    with pytest.raises(
        RuntimeError, match="PR163_OPERATIONAL_RECOVERY_REQUIRES_INDEPENDENT_ACK_AND_LEASE",
    ):
        reconcile_startup(journal, adapter, registry, NOW, allow_recovery_dispatch=dispatch)
    record = journal.get("SUBMIT:req-1")
    assert record.state is MutationState.PREPARED
    assert record.broker_order_id is None


@pytest.mark.parametrize("target", [MutationState.DISPATCHING, MutationState.ACKNOWLEDGED, MutationState.UNRESOLVED])
def test_durable_journal_rejects_skipped_state_transitions(tmp_path, target):
    journal, _, _ = _authorized_recovery(tmp_path)
    with pytest.raises(ValueError, match="illegal durable execution mutation transition"):
        journal.transition("SUBMIT:req-1", MutationState.PREPARED, target, NOW,
                           "fabricated" if target is MutationState.ACKNOWLEDGED else None)
    assert journal.get("SUBMIT:req-1").state is MutationState.PREPARED
    assert journal.get("SUBMIT:req-1").broker_order_id is None


@pytest.mark.parametrize("identity", [None, "", " ", " padded ", 123])
def test_durable_journal_ack_requires_explicit_broker_identity(tmp_path, identity):
    journal, _, _ = _authorized_recovery(tmp_path)
    journal.transition("SUBMIT:req-1", MutationState.PREPARED, MutationState.AUTHORIZED, NOW)
    journal.transition("SUBMIT:req-1", MutationState.AUTHORIZED, MutationState.DISPATCHING, NOW)
    with pytest.raises(ValueError, match="durable acknowledgement requires explicit broker order identity"):
        journal.transition("SUBMIT:req-1", MutationState.DISPATCHING,
                           MutationState.ACKNOWLEDGED, NOW, identity)
    assert journal.get("SUBMIT:req-1").state is MutationState.DISPATCHING
    assert journal.get("SUBMIT:req-1").broker_order_id is None


def test_unresolved_durable_mutation_cannot_be_reopened_for_dispatch(tmp_path):
    journal, _, _ = _authorized_recovery(tmp_path)
    journal.transition("SUBMIT:req-1", MutationState.PREPARED, MutationState.AUTHORIZED, NOW)
    journal.transition("SUBMIT:req-1", MutationState.AUTHORIZED, MutationState.DISPATCHING, NOW)
    journal.transition("SUBMIT:req-1", MutationState.DISPATCHING, MutationState.UNRESOLVED, NOW)
    with pytest.raises(ValueError, match="illegal durable execution mutation transition"):
        journal.transition("SUBMIT:req-1", MutationState.UNRESOLVED,
                           MutationState.DISPATCHING, NOW)
    assert journal.get("SUBMIT:req-1").state is MutationState.UNRESOLVED


def test_incorrect_recovery_dispatch_ack_is_not_replayed(tmp_path):
    from dataclasses import replace
    from decimal import Decimal

    class WrongAcknowledgement(MockBroker):
        def submit_order(self, request):
            return replace(super().submit_order(request), quantity=Decimal("9"))

    journal, registry, _ = _authorized_recovery(tmp_path)
    broker = WrongAcknowledgement()
    with pytest.raises(ValueError, match="recovery dispatch acknowledgement mismatch"):
        reconcile_startup(journal, broker, registry, NOW, allow_recovery_dispatch=True)
    assert journal.get("SUBMIT:req-1").state is MutationState.DISPATCHING
    assert journal.get("SUBMIT:req-1").broker_order_id is None
    recovered = reconcile_startup(journal, broker, registry, NOW, allow_recovery_dispatch=True)
    assert recovered[0].state is MutationState.UNRESOLVED
    assert len(broker.submissions) == 1


def test_durable_request_preserves_explicit_trading_session(tmp_path):
    from dataclasses import replace
    from app.broker_protocol.models import TradingSession

    journal, _, request = _authorized_recovery(tmp_path)
    replacement = replace(request, trading_session=TradingSession.CORE)
    journal.prepare("REPLACE:req-1", "REPLACE", "req-1", "replace-auth", replacement, NOW)
    restored = DurableExecutionJournal(journal.database_path).get("REPLACE:req-1")
    assert restored.request == replacement
    assert restored.request.trading_session is TradingSession.CORE



def test_direct_real_transport_cannot_bypass_recovery_lease(tmp_path):
    from app.webull.logging import StructuredLogger
    from app.webull.transport import WebullBrokerTransport
    from test_webull_transport import Sink, config

    class ForbiddenHttp:
        def get(self, *args, **kwargs):
            raise AssertionError("real recovery attempted a broker GET")
        def post(self, *args, **kwargs):
            raise AssertionError("real recovery attempted a broker POST")

    journal, registry, _ = _authorized_recovery(tmp_path)
    transport = WebullBrokerTransport(config(), ForbiddenHttp(), None, StructuredLogger(Sink()))
    with pytest.raises(RuntimeError, match="PR163_OPERATIONAL_RECOVERY_REQUIRES_INDEPENDENT_ACK_AND_LEASE"):
        reconcile_startup(journal, transport, registry, NOW)
    assert journal.get("SUBMIT:req-1").state is MutationState.PREPARED

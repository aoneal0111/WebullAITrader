"""Recovery does not acknowledge wrong orders merely by matching client ID."""
from dataclasses import fields, replace
from decimal import Decimal

import pytest

from app.authorization import AuthorizationRegistry, consume
from app.live_execution.order_translation import translate_order
from app.live_execution.recovery import (
    DurableExecutionJournal, MutationState, reconcile_startup,
)
from test_live_execution import NOW, MockBroker, authorize, broker_order


def _fixture(tmp_path):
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
    broker = MockBroker()
    return journal, registry, request, broker


@pytest.mark.parametrize("difference", [
    {"symbol": "OTHER"},
    {"quantity": Decimal("3")},
    {"limit_price": None},
    {"client_order_id": "different-client"},
])
def test_mismatched_or_untrusted_broker_orders_never_acknowledged(
    tmp_path, difference,
):
    journal, registry, request, broker = _fixture(tmp_path)
    original = broker_order(request)
    tampered = replace(original, **difference)
    broker.orders = (tampered,)
    if difference.get("client_order_id") == "different-client":
        # No matching ID at all: this must remain pending, not dispatch.
        result = reconcile_startup(journal, broker, registry, NOW)
        assert result[0].state is MutationState.AUTHORIZED
    else:
        with pytest.raises(ValueError, match="evidence mismatch"):
            reconcile_startup(journal, broker, registry, NOW)
        assert journal.get("SUBMIT:req-1").state is MutationState.PREPARED
    assert broker.submissions == []


def test_missing_broker_id_never_acknowledged(tmp_path):
    from types import SimpleNamespace
    journal, registry, request, broker = _fixture(tmp_path)
    valid = broker_order(request)
    broker.orders = (SimpleNamespace(
        **{**{field.name: getattr(valid, field.name) for field in fields(valid)},
           "broker_order_id": ""},
    ),)
    with pytest.raises(ValueError, match="evidence mismatch"):
        reconcile_startup(journal, broker, registry, NOW)
    assert journal.get("SUBMIT:req-1").state is MutationState.PREPARED
    assert not broker.submissions


def test_exact_broker_order_still_acks_without_dispatch(tmp_path):
    journal, registry, request, broker = _fixture(tmp_path)
    broker.orders = (broker_order(request),)
    result = reconcile_startup(journal, broker, registry, NOW)
    assert result[0].state is MutationState.ACKNOWLEDGED
    assert not broker.submissions


def test_cancel_record_cannot_ack_based_on_client_id_alone(tmp_path):
    journal, registry, request, broker = _fixture(tmp_path)
    journal = DurableExecutionJournal(tmp_path / "cancel.sqlite3")
    journal.prepare(
        "CANCEL:req-1", "CANCEL", "req-1", "auth-cancel", None, NOW,
    )
    broker.orders = (broker_order(request),)
    with pytest.raises(ValueError, match="evidence mismatch"):
        reconcile_startup(journal, broker, registry, NOW)
    assert journal.get("CANCEL:req-1").state is MutationState.PREPARED
    assert not broker.cancellations

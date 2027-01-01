"""Regression tests for actual Webull transport and durable journal acknowledgement."""
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.broker_protocol.models import (
    BrokerOrderRequest, BrokerOrderStatus, BrokerOrderType, BrokerSide, TimeInForce,
)
from app.live_execution.events import ExecutionEventLog
from app.live_execution.models import LocalPortfolioState, ReplacementRequest
from app.live_execution.order_manager import cancel, replace_order, submit
from app.live_execution.recovery import DurableExecutionJournal, MutationState
from app.live_execution.webull_adapter import WebullAdapter
from app.webull.errors import SerializationError, ValidationError
from app.webull.logging import StructuredLogger
from app.webull.transport import WebullBrokerTransport
from test_live_execution import NOW, MockBroker, authorize
from test_webull_transport import Sink, config

D = Decimal
# Preserve the authorization fixtures' original NOW for journal tests. The
# transport uses a separate regular-session weekday to exercise AUTO without
# disabling or bypassing the production market calendar.
TRANSPORT_NOW = datetime(2026, 7, 20, 15, tzinfo=UTC)


def _request():
    return BrokerOrderRequest(
        "r1", "XYZ", BrokerSide.BUY, BrokerOrderType.LIMIT, D("2"), D("10"),
        None, TimeInForce.DAY,
    )


def _ack(**fields):
    result = {
        "order_id": "broker-1",
        "client_order_id": "r1",
        "status": "ACKNOWLEDGED",
        "updated_timestamp": TRANSPORT_NOW.isoformat(),
    }
    result.update(fields)
    return result


class AckHttp:
    def __init__(self, responses=(), orders=()):
        self.responses = list(responses)
        self.orders = list(orders)
        self.posts = []

    def get(self, path, query=None):
        if path.endswith("/list"):
            return [{"account_id": "account-secret"}]
        if path.endswith("/open"):
            return self.orders
        raise AssertionError("unexpected GET")

    def post(self, path, payload=None):
        self.posts.append((path, payload))
        return self.responses.pop(0)


def _connected(responses=(), orders=()):
    http = AckHttp(responses, orders)
    transport = WebullBrokerTransport(
        config(), http, None, StructuredLogger(Sink()), lambda: TRANSPORT_NOW,
    )
    adapter = WebullAdapter(transport)
    adapter.connect()
    return adapter, transport, http


@pytest.mark.parametrize("response", [
    {},
    {"updated_timestamp": TRANSPORT_NOW.isoformat()},
    {key: value for key, value in _ack().items() if key != "status"},
    {key: value for key, value in _ack().items() if key != "order_id"},
    {key: value for key, value in _ack().items() if key != "client_order_id"},
    _ack(client_order_id="other"),
    _ack(clientOrderId="other"),
    _ack(broker_order_id="other"),
    _ack(order_status="REJECTED"),
    _ack(account_id="other-account"),
    _ack(quantity="3"),
    [_ack(), _ack()],
    {"data": [_ack()], "success": False},
    {"data": [_ack()], "result": [_ack()]},
])
def test_submit_response_cannot_fabricate_acknowledgement_or_update_cache(response):
    adapter, transport, http = _connected([response])
    with pytest.raises(SerializationError) as failure:
        adapter.submit_order(_request())
    assert failure.value.retryable is False
    assert transport._known == {}
    # The POST already happened. Do not mistake a missing ACK for rejection.
    assert len(http.posts) == 1


def test_correlated_single_row_acknowledgement_preserves_compatibility():
    adapter, transport, http = _connected([{"data": [_ack()]}])
    order = adapter.submit_order(_request())
    assert order.broker_order_id == "broker-1"
    assert order.status is BrokerOrderStatus.ACKNOWLEDGED
    assert transport._known == {"r1": order}
    assert len(http.posts) == 1


@pytest.mark.parametrize("response", [
    {},
    _ack(status="ACKNOWLEDGED"),
    _ack(status="CANCELLED", client_order_id="other"),
    _ack(status="CANCELLED", order_id="other"),
    {"status": "CANCELLED"},
])
def test_cancel_requires_explicit_correlated_terminal_response(response):
    adapter, transport, http = _connected([_ack(), response])
    before = adapter.submit_order(_request())
    with pytest.raises(SerializationError):
        adapter.cancel_order("r1")
    assert transport._known == {"r1": before}
    assert len(http.posts) == 2


def test_cancel_unknown_order_is_blocked_before_post():
    adapter, transport, http = _connected()
    with pytest.raises(ValidationError, match="known broker order identity"):
        adapter.cancel_order("unknown")
    assert http.posts == []
    assert transport._known == {}


def test_cancel_confirms_only_explicit_matching_terminal_status():
    adapter, transport, http = _connected([_ack(), _ack(status="CANCELED")])
    before = adapter.submit_order(_request())
    cancelled = adapter.cancel_order("r1")
    assert cancelled == replace(before, status=BrokerOrderStatus.CANCELLED)
    assert transport._known["r1"] == cancelled
    assert len(http.posts) == 2


def test_replace_mismatched_request_identity_blocked_before_post():
    adapter, transport, http = _connected()
    with pytest.raises(ValidationError, match="replacement client order identity mismatch"):
        adapter.replace_order("other", _request())
    assert http.posts == []
    assert transport._known == {}


def test_replace_invalid_ack_does_not_overwrite_existing_order():
    adapter, transport, http = _connected([_ack(), {"updated_timestamp": TRANSPORT_NOW.isoformat()}])
    before = adapter.submit_order(_request())
    with pytest.raises(SerializationError):
        adapter.replace_order("r1", replace(_request(), quantity=D("3")))
    assert transport._known == {"r1": before}
    assert len(http.posts) == 2


@pytest.mark.parametrize("missing", ["client_order_id", "order_id", "status"])
def test_open_order_observation_cannot_synthesize_identity_or_status(missing):
    order = _ack(symbol="XYZ", side="BUY", order_type="LIMIT", quantity="2",
                 limit_price="10", time_in_force="DAY")
    del order[missing]
    adapter, transport, http = _connected(orders=[order])
    with pytest.raises(ValidationError, match="PR163_OPEN_ORDER_IDENTITY_OR_STATUS_UNVERIFIED"):
        adapter.get_orders()
    assert transport._known == {}
    assert http.posts == []


@pytest.mark.parametrize("mismatch", ["client", "geometry", "status"])
def test_durable_submit_stays_pending_if_response_validation_fails(tmp_path, mismatch):
    class InvalidAckBroker(MockBroker):
        def submit_order(self, request):
            response = super().submit_order(request)
            if mismatch == "client":
                return replace(response, client_order_id="different")
            if mismatch == "geometry":
                return replace(response, quantity=D("3"))
            return replace(response, status=BrokerOrderStatus.NEW)

    validated, registry = authorize()
    journal = DurableExecutionJournal(tmp_path / "execution.sqlite3")
    broker = InvalidAckBroker()
    with pytest.raises(ValueError):
        submit(validated, broker, LocalPortfolioState(), ExecutionEventLog(), NOW, registry, journal)
    assert journal.get("SUBMIT:req-1").state is MutationState.DISPATCHING
    assert journal.get("SUBMIT:req-1").broker_order_id is None
    assert len(journal.pending) == 1
    assert len(broker.submissions) == 1


@pytest.mark.parametrize("mismatch", ["status", "broker_identity"])
def test_durable_cancel_stays_pending_if_confirmation_is_invalid(tmp_path, mismatch):
    class InvalidCancelBroker(MockBroker):
        def cancel_order(self, client_order_id):
            result = super().cancel_order(client_order_id)
            if mismatch == "status":
                return replace(result, status=BrokerOrderStatus.ACKNOWLEDGED)
            return replace(result, broker_order_id="different")

    validated, registry = authorize()
    journal = DurableExecutionJournal(tmp_path / "execution.sqlite3")
    broker = InvalidCancelBroker()
    state, log = submit(validated, broker, LocalPortfolioState(), ExecutionEventLog(), NOW, registry, journal)
    cancel_intent, registry = authorize(state.orders[0].intent, registry, "cancel-auth")
    with pytest.raises(ValueError):
        cancel("req-1", cancel_intent, broker, state, log, NOW, registry, journal)
    assert journal.get("CANCEL:req-1").state is MutationState.DISPATCHING
    assert journal.get("CANCEL:req-1").broker_order_id is None
    assert journal.get("SUBMIT:req-1").state is MutationState.ACKNOWLEDGED
    assert broker.cancellations == ["req-1"]


def test_durable_replace_stays_pending_if_geometry_conflicts(tmp_path):
    class InvalidReplaceBroker(MockBroker):
        def replace_order(self, client_order_id, request):
            response = super().replace_order(client_order_id, request)
            return replace(response, limit_price=D("12"))

    validated, registry = authorize()
    journal = DurableExecutionJournal(tmp_path / "execution.sqlite3")
    broker = InvalidReplaceBroker()
    state, log = submit(validated, broker, LocalPortfolioState(), ExecutionEventLog(), NOW, registry, journal)
    replacement_intent = replace(state.orders[0].intent, quantity=D("3"), limit_price=D("11"))
    validated_replace, registry = authorize(replacement_intent, registry, "replace-auth")
    replacement = ReplacementRequest("req-1", D("3"), D("11"), None, validated_replace)
    with pytest.raises(ValueError, match="geometry mismatch"):
        replace_order(replacement, broker, state, log, NOW, registry, journal)
    assert journal.get("REPLACE:req-1").state is MutationState.DISPATCHING
    assert journal.get("REPLACE:req-1").broker_order_id is None
    assert len(broker.replacements) == 1

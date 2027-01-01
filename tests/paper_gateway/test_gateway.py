from app.order_cancellation import OrderCancellationRequest
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from app.order_placement import NormalizedOrderStatus
from app.market_data.models import MarketEvent, MarketEventType, QuotePayload
from app.services import OrderCommandFactory, OrderEntryCommand
from app.paper_gateway import PaperOrderGateway
from app.paper_trading.order_book import PaperOrderBook
from app.paper_trading.order_models import OrderStatus
from app.services.order_command_factory import OrderEntryCommand

from decimal import Decimal

import pytest


NOW = datetime(2026, 8, 31, 11, 30, tzinfo=UTC)


def placement_request():
    factory = OrderCommandFactory(
        session_id_provider=lambda: "session-1",
        account_id_provider=lambda: "paper-account",
        request_id_factory=lambda: "request-1",
        client_order_id_factory=lambda: "client-1",
    )

    return factory.create_placement_request(
        OrderEntryCommand(
            symbol="AAPL",
            side="BUY",
            quantity=Decimal("10"),
            order_type="MARKET",
            limit_price=None,
            stop_price=None,
            time_in_force="DAY",
        )
    )


def test_places_order_into_shared_book() -> None:
    book = PaperOrderBook()
    gateway = PaperOrderGateway(book, clock=lambda: NOW)

    acknowledgement = gateway.place_order(
        placement_request()
    )

    assert acknowledgement.accepted is True
    assert (
        acknowledgement.status
        is NormalizedOrderStatus.SUBMITTED
    )
    assert acknowledgement.client_order_id == "client-1"

    stored = book.get(
        acknowledgement.broker_order_id
    )

    assert stored.status is OrderStatus.ACCEPTED
    assert stored.symbol == "AAPL"
    assert stored.request.client_order_id == "client-1"


@pytest.mark.parametrize("lifecycle, strategy, reasoning", [
    ("QUICK_SCALPER|AAPL|g1", "QUICK_SCALPER", "Quick Scalper autonomous PAPER authorization."),
    ("WARRIOR_MOMENTUM_V1|AAPL|g1", "WARRIOR_MOMENTUM_V1", "Warrior Momentum autonomous PAPER authorization."),
    (None, "operator-order-entry", "Operator submitted a validated paper order."),
])
def test_accepted_decision_preserves_strategy_identity(lifecycle, strategy, reasoning):
    events = []
    gateway = PaperOrderGateway(PaperOrderBook(), clock=lambda: NOW, event_sink=events.append)
    request = placement_request()
    request = replace(request, order=replace(request.order, strategy_lifecycle_id=lifecycle))
    acknowledgement = gateway.place_order(request)
    assert acknowledgement.accepted
    decision = next(event.decision for event in events if event.decision is not None)
    assert decision.strategy_id == strategy
    assert decision.reasoning_summary == reasoning


def test_cancels_order_from_shared_book() -> None:
    book = PaperOrderBook()
    gateway = PaperOrderGateway(book, clock=lambda: NOW)

    placement = gateway.place_order(
        placement_request()
    )

    cancellation = gateway.cancel_order(
        OrderCancellationRequest(
            request_id="cancel-1",
            session_id="session-1",
            account_id="paper-account",
            broker_order_id=placement.broker_order_id,
            client_order_id="client-1",
        )
    )

    assert cancellation is not None
    assert cancellation.accepted is True
    assert (
        book.get(placement.broker_order_id).status
        is OrderStatus.CANCELLED
    )


def test_missing_order_returns_none() -> None:
    gateway = PaperOrderGateway(PaperOrderBook(), clock=lambda: NOW)

    result = gateway.cancel_order(
        OrderCancellationRequest(
            request_id="cancel-1",
            session_id="session-1",
            account_id="paper-account",
            broker_order_id="PAPER-MISSING",
            client_order_id="client-1",
        )
    )

    assert result is None


def test_client_order_id_mismatch_is_rejected() -> None:
    book = PaperOrderBook()
    gateway = PaperOrderGateway(book, clock=lambda: NOW)

    placement = gateway.place_order(
        placement_request()
    )

    cancellation = gateway.cancel_order(
        OrderCancellationRequest(
            request_id="cancel-1",
            session_id="session-1",
            account_id="paper-account",
            broker_order_id=placement.broker_order_id,
            client_order_id="wrong-client",
        )
    )

    assert cancellation is not None
    assert cancellation.accepted is False
    assert (
        book.get(placement.broker_order_id).status
        is OrderStatus.ACCEPTED
    )


def test_delayed_queued_quote_cannot_fill_working_paper_order() -> None:
    book = PaperOrderBook()
    gateway = PaperOrderGateway(book, clock=lambda: NOW)
    placement = gateway.place_order(placement_request())
    delayed = MarketEvent(
        1,
        NOW - timedelta(minutes=10),
        "AAPL",
        "webull",
        MarketEventType.QUOTE,
        QuotePayload(
            Decimal("99"), Decimal("100"), Decimal("100"), Decimal("100")
        ),
        received_timestamp=NOW - timedelta(seconds=5, milliseconds=1),
    )

    assert gateway.process_market_event(delayed) == ()
    assert book.get(placement.broker_order_id).status is OrderStatus.ACCEPTED

    fresh = replace(
        delayed,
        sequence=2,
        timestamp=NOW,
        received_timestamp=NOW - timedelta(milliseconds=100),
    )
    reports = gateway.process_market_event(fresh)
    assert reports and reports[0].fills
    assert book.get(placement.broker_order_id).status is OrderStatus.FILLED




def test_cancellation_rereads_fill_that_arrived_while_waiting_for_lock():
    from app.paper_trading.orders import apply_fill
    book = PaperOrderBook()
    gateway = PaperOrderGateway(book, clock=lambda: NOW)
    ack = gateway.place_order(placement_request())
    original_lock = gateway._lock
    class FillBeforeLock:
        def __enter__(self):
            current = book.get(ack.broker_order_id)
            book.update(apply_fill(current, Decimal("3"), Decimal("100"), at=NOW))
            original_lock.acquire()
        def __exit__(self, *args):
            original_lock.release()
    gateway._lock = FillBeforeLock()
    result = gateway.cancel_order(OrderCancellationRequest(
        request_id="cancel-race", session_id="session-1", account_id="paper-account",
        broker_order_id=ack.broker_order_id, client_order_id="client-1"))
    assert result.accepted
    order = book.get(ack.broker_order_id)
    assert order.status is OrderStatus.CANCELLED
    assert order.filled_quantity == 3
    assert order.remaining_quantity == 7
    assert len(order.fills) == 1


def test_gateway_buy_fill_uses_ask_size_even_when_bid_size_is_small():
    book = PaperOrderBook()
    gateway = PaperOrderGateway(book, clock=lambda: NOW)
    placement = gateway.place_order(placement_request())
    event = MarketEvent(
        1, NOW, "AAPL", "webull", MarketEventType.QUOTE,
        QuotePayload(bid=Decimal("99"), ask=Decimal("100"),
                     bid_size=Decimal("1"), ask_size=Decimal("10")),
        received_timestamp=NOW,
    )
    reports = gateway.process_market_event(event)
    assert reports and reports[0].fills
    order = book.get(placement.broker_order_id)
    assert order.status is OrderStatus.FILLED
    assert order.filled_quantity == Decimal("10")
    assert order.average_fill_price == Decimal("100")


def _bounded_gateway_request(identity, symbol, *, side="BUY", quantity="10", stop="9.80"):
    factory = OrderCommandFactory(
        session_id_provider=lambda: "session-1",
        account_id_provider=lambda: "paper-account",
        request_id_factory=lambda: "request-" + identity,
        client_order_id_factory=lambda: "client-" + identity,
    )
    return factory.create_placement_request(OrderEntryCommand(
        symbol=symbol, side=side, quantity=Decimal(quantity),
        order_type="LIMIT" if side == "BUY" else "MARKET",
        limit_price=Decimal("10") if side == "BUY" else None,
        stop_price=None, time_in_force="DAY",
        metadata={"structural_stop": stop} if side == "BUY" else {},
    ))


def _bounded_gateway(book, **kwargs):
    from app.paper_trading.entry_exposure import PaperEntryExposureLimits
    return PaperOrderGateway(book, clock=lambda: NOW,
        entry_exposure_limits=PaperEntryExposureLimits(1, Decimal("1000"),
            Decimal("10000"), Decimal("20")), **kwargs)


def _bounded_quote(sequence, size):
    return MarketEvent(sequence, NOW, "AAPL", "webull", MarketEventType.QUOTE,
        QuotePayload(Decimal("9.99"), Decimal("10"), Decimal("100"), Decimal(size)),
        received_timestamp=NOW)


def test_bounded_gateway_reserves_entry_slot_until_actual_flat_exit():
    book = PaperOrderBook()
    events = []
    gateway = _bounded_gateway(book, event_sink=events.append)
    a = _bounded_gateway_request("a", "AAPL")
    first = gateway.place_order(a)
    assert first.accepted
    b = _bounded_gateway_request("b", "MSFT")
    assert gateway.precheck_entry_exposure(b) == "PAPER_ENTRY_POSITION_LIMIT"
    rejected = gateway.place_order(b)
    assert not rejected.accepted and rejected.message == "PAPER_ENTRY_POSITION_LIMIT"
    assert len(book.history()) == 1
    gateway.process_market_event(_bounded_quote(1, "4"))
    assert book.get(first.broker_order_id).filled_quantity == Decimal("4")
    cancellation = gateway.cancel_order(OrderCancellationRequest(
        request_id="cancel-a", session_id="session-1", account_id="paper-account",
        broker_order_id=first.broker_order_id, client_order_id=first.client_order_id))
    assert cancellation.accepted
    assert not gateway.place_order(b).accepted
    sell = gateway.place_order(_bounded_gateway_request("exit", "AAPL", side="SELL", quantity="4"))
    assert sell.accepted
    assert not gateway.place_order(b).accepted
    gateway.process_market_event(_bounded_quote(2, "100"))
    assert book.get(sell.broker_order_id).status is OrderStatus.FILLED
    assert gateway.place_order(b).accepted


def test_bounded_gateway_checks_risk_across_competing_same_symbol_orders():
    book = PaperOrderBook()
    gateway = _bounded_gateway(book)
    assert gateway.place_order(_bounded_gateway_request("a", "AAPL", quantity="60")).accepted
    rejected = gateway.place_order(_bounded_gateway_request("b", "AAPL", quantity="41"))
    assert not rejected.accepted
    assert rejected.message == "PAPER_ENTRY_AGGREGATE_MODELED_RISK_LIMIT"
    assert len(book.history()) == 1


def test_bounded_gateway_simultaneous_symbols_cannot_both_reserve_only_slot():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    book = PaperOrderBook()
    gateway = _bounded_gateway(book)
    barrier = Barrier(2)
    def submit(symbol):
        request = _bounded_gateway_request(symbol, symbol)
        barrier.wait(timeout=5)
        return gateway.place_order(request)
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(submit, ("AAPL", "MSFT")))
    assert sum(result.accepted for result in results) == 1
    assert len(book.history()) == 1
    assert next(result for result in results if not result.accepted).message == "PAPER_ENTRY_POSITION_LIMIT"


def test_bounded_gateway_restores_partial_inventory_and_pending_reservation(tmp_path):
    from app.paper_gateway.durable_store import DurablePaperExecutionStore
    path = tmp_path / "paper.sqlite3"
    store = DurablePaperExecutionStore(path, account_id="paper-account")
    try:
        gateway = _bounded_gateway(PaperOrderBook(), durable_store=store)
        first = gateway.place_order(_bounded_gateway_request("a", "AAPL"))
        assert first.accepted
        gateway.process_market_event(_bounded_quote(1, "4"))
        assert gateway.order_book.get(first.broker_order_id).filled_quantity == Decimal("4")
        gateway.revoke_dispatch()
    finally:
        store.close()
    reopened = DurablePaperExecutionStore(path, account_id="paper-account")
    try:
        restored = _bounded_gateway(PaperOrderBook(), durable_store=reopened)
        assert restored.order_book.get(first.broker_order_id).filled_quantity == Decimal("4")
        rejected = restored.place_order(_bounded_gateway_request("b", "MSFT"))
        assert not rejected.accepted and rejected.message == "PAPER_ENTRY_POSITION_LIMIT"
    finally:
        reopened.close()

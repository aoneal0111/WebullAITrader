"""Regression for a queued PAPER entry crossing its own protective bid boundary."""

from datetime import timedelta
from decimal import Decimal

import pytest

from app.market_data.models import MarketEvent, MarketEventType, QuotePayload
from app.paper_gateway import PaperOrderGateway
from app.paper_trading.order_book import PaperOrderBook
from app.paper_trading.order_models import OrderStatus, OrderTerminalReason
from app.services.order_command_factory import OrderCommandFactory, OrderEntryCommand
from tests.test_support.session_clock import FixedClock, REGULAR_SESSION_UTC


def _working_scalp(*, structural_stop=True):
    clock = FixedClock(REGULAR_SESSION_UTC)
    book = PaperOrderBook()
    events = []
    gateway = PaperOrderGateway(book, clock=clock, event_sink=events.append)
    factory = OrderCommandFactory(
        session_id_provider=lambda: "session",
        account_id_provider=lambda: "paper",
    )
    metadata = {
        "reason": "ENTRY",
        "strategy_owner": "QUICK_SCALPER",
        "scalp_execution_bid": "3.09",
        "scalp_execution_cost": "0.04",
        "scalp_support_source": "CONFIRMED_MICRO_PULLBACK",
    } if structural_stop else {}
    if structural_stop:
        metadata["structural_stop"] = "3.050"
    ack = gateway.place_order(factory.create_placement_request(OrderEntryCommand(
        symbol="SPPL", side="BUY", quantity=Decimal("10"),
        order_type="LIMIT", limit_price=Decimal("3.11"),
        stop_price=None, time_in_force="DAY",
        strategy_lifecycle_id="QUICK_SCALPER|SPPL|queued-bid-regression" if structural_stop else None,
        metadata=metadata,
    )))
    assert ack.accepted
    return clock, book, gateway, ack.broker_order_id, events


def _quote(clock, gateway, bid, ask, *, sequence=1, offset_ms=1000):
    at = REGULAR_SESSION_UTC + timedelta(milliseconds=offset_ms)
    clock.value = max(REGULAR_SESSION_UTC, at + timedelta(milliseconds=200))
    return gateway.process_market_event(MarketEvent(
        sequence, at, "SPPL", "test", MarketEventType.QUOTE,
        QuotePayload(Decimal(bid), Decimal(ask), Decimal("100"), Decimal("100")),
        received_timestamp=clock.value,
    ))


@pytest.mark.parametrize("bid,ask", [
    ("3.050", "3.110"),  # Original SPPL fill quote: bid already at STOP.
    ("3.040", "3.110"),  # Gap through STOP with fillable ask.
    ("3.040", "3.050"),  # Both sides at/below STOP.
    ("3.050", "3.120"),  # Invalidate even if the ask is not yet fillable.
])
def test_working_scalp_cancels_before_matching_breached_support(bid, ask):
    clock, book, gateway, order_id, events = _working_scalp()
    assert _quote(clock, gateway, bid, ask) == ()
    order = book.get(order_id)
    assert order.status is OrderStatus.CANCELLED
    assert order.terminal_reason is OrderTerminalReason.STRUCTURAL_STOP_INVALIDATED
    assert order.filled_quantity == 0
    assert order.fills == ()
    assert events[-1].event_type == "ORDER_CANCELLED"
    assert "protective bid" in events[-1].message
    # A later recovery must never resurrect a cancelled order.
    assert _quote(clock, gateway, "3.09", "3.11", sequence=2, offset_ms=2000) == ()
    assert book.get(order_id).filled_quantity == 0


def test_working_scalp_can_fill_with_bid_strictly_above_support():
    clock, book, gateway, order_id, _ = _working_scalp()
    reports = _quote(clock, gateway, "3.060", "3.110")
    assert reports and reports[0].fills
    assert book.get(order_id).status is OrderStatus.FILLED
    assert book.get(order_id).average_fill_price == Decimal("3.110")


def test_pre_order_quote_cannot_invalidate_working_scalp():
    clock, book, gateway, order_id, _ = _working_scalp()
    assert _quote(clock, gateway, "3.050", "3.110", offset_ms=-100) == ()
    assert book.get(order_id).status is OrderStatus.ACCEPTED
    reports = _quote(clock, gateway, "3.09", "3.11", sequence=2)
    assert reports and reports[0].fills
    assert book.get(order_id).status is OrderStatus.FILLED


def test_operator_buy_without_structural_stop_keeps_existing_matching():
    clock, book, gateway, order_id, _ = _working_scalp(structural_stop=False)
    reports = _quote(clock, gateway, "3.050", "3.110")
    assert reports and reports[0].fills
    assert book.get(order_id).status is OrderStatus.FILLED

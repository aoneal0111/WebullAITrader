"""Regression for the Dec 28 controlled native PAPER regular-close losses."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from dataclasses import replace

import pytest

from app.market.calendar import EASTERN
from app.paper_gateway import PaperOrderGateway
from app.paper_gateway.order_validity import regular_close_entry_window, temporal_terminal_reason
from app.paper_trading.entry_exposure import PaperEntryExposureLimits
from app.paper_trading.order_book import PaperOrderBook
from app.paper_trading.order_models import OrderStatus, OrderTerminalReason
from tests.paper_gateway.test_gateway import _bounded_gateway_request, _bounded_quote

CLOSE = datetime(2026, 12, 28, 21, tzinfo=UTC)
BUFFER = 300
CUTOFF = CLOSE - timedelta(seconds=BUFFER)
DENIED = "PAPER_ENTRY_REGULAR_CLOSE_BUFFER"


def gateway(clock, **kwargs):
    limits = PaperEntryExposureLimits(1, D("1000"), D("10000"), D("20"), BUFFER)
    return PaperOrderGateway(PaperOrderBook(), clock=clock, entry_exposure_limits=limits, **kwargs)


def quote(at, size="100", sequence=1):
    return replace(_bounded_quote(sequence, size), timestamp=at, received_timestamp=at)


def test_calendar_buffer_inclusive_start_exclusive_end_and_early_close():
    assert regular_close_entry_window(CUTOFF - timedelta(microseconds=1), BUFFER) == (None, CUTOFF)
    for at in (CUTOFF, CLOSE-timedelta(seconds=113), CLOSE-timedelta(seconds=35), CLOSE,
               CLOSE+timedelta(seconds=299)):
        assert regular_close_entry_window(at, BUFFER)[0] == DENIED
    assert regular_close_entry_window(CLOSE+timedelta(seconds=300), BUFFER) == (None, None)
    early = datetime(2026, 11, 27, 13, tzinfo=EASTERN)
    assert regular_close_entry_window(early-timedelta(minutes=5), BUFFER)[0] == DENIED
    assert regular_close_entry_window(early-timedelta(minutes=6), BUFFER) == (None, early-timedelta(minutes=5))


def test_calendar_unavailable_fails_closed_without_legacy_scope_change(monkeypatch):
    import app.paper_gateway.order_validity as validity
    def unavailable(_):
        raise RuntimeError("calendar failed")
    monkeypatch.setattr(validity, "trading_day_schedule", unavailable)
    assert regular_close_entry_window(CUTOFF, BUFFER)[0] == "PAPER_ENTRY_CLOSE_CALENDAR_UNAVAILABLE"
    assert regular_close_entry_window(CUTOFF, 0) == (None, None)


def test_only_controlled_native_limits_enable_close_guard():
    spec = dict(maximum_quantity="1000", maximum_position_dollars="10000", maximum_initial_risk="20")
    assert PaperEntryExposureLimits.from_bounded_experiment(spec, 1).regular_close_entry_buffer_seconds == 0
    assert PaperEntryExposureLimits.from_bounded_experiment(
        spec, 1, controlled_native_sizing=True).regular_close_entry_buffer_seconds == BUFFER
    with pytest.raises(ValueError, match="CLOSE_BUFFER"):
        PaperEntryExposureLimits(1, D("1000"), D("10000"), D("20"), True)


def test_actual_gateway_rejects_both_reported_entry_times_and_keeps_no_reservation():
    now = [CLOSE-timedelta(seconds=113)]
    g = gateway(lambda:now[0])
    for i, seconds in enumerate((113,35,0,-299)):
        now[0] = CLOSE-timedelta(seconds=seconds)
        request = _bounded_gateway_request(str(i), "AAPL")
        assert g.precheck_entry_exposure(request) == DENIED
        ack = g.place_order(request)
        assert not ack.accepted and ack.message == DENIED
        assert not g.order_book.history()
    # The close guard does not grant or prohibit later extended-hours authority
    # by itself; existing independent admission remains intact.
    now[0] = CLOSE+timedelta(seconds=300)
    assert g.place_order(_bounded_gateway_request("later", "AAPL")).accepted


def test_expire_partial_buy_before_matching_preserve_and_fill_sell():
    now = [CUTOFF-timedelta(seconds=1)]
    g = gateway(lambda:now[0])
    ack = g.place_order(_bounded_gateway_request("partial", "AAPL"))
    assert ack.accepted
    order = g.order_book.get(ack.broker_order_id)
    assert order.request.entry_valid_until == CUTOFF
    assert datetime.fromisoformat(order.request.metadata["controlled_regular_close_deadline"]) == CUTOFF
    g.process_market_event(quote(now[0],"4"))
    assert g.order_book.get(ack.broker_order_id).filled_quantity == D("4")
    now[0] = CUTOFF
    sell = g.place_order(_bounded_gateway_request("exit", "AAPL", side="SELL", quantity="4"))
    assert sell.accepted
    g.process_market_event(quote(now[0],sequence=2))
    remaining = g.order_book.get(ack.broker_order_id)
    assert remaining.status is OrderStatus.EXPIRED
    assert remaining.terminal_reason is OrderTerminalReason.ENTRY_STALE
    assert remaining.filled_quantity == D("4")
    assert g.order_book.get(sell.broker_order_id).status is OrderStatus.FILLED


def test_gateway_rechecks_clock_after_waiting_for_mutation_lock():
    now = [CUTOFF-timedelta(milliseconds=20)]
    g = gateway(lambda:now[0])
    ack = g.place_order(_bounded_gateway_request("queued", "AAPL"))
    original_lock = g._lock
    class BoundaryLock:
        def __enter__(self):
            original_lock.acquire()
            now[0] = CUTOFF
        def __exit__(self, *args):
            original_lock.release()
    g._lock = BoundaryLock()
    g.process_market_event(quote(CUTOFF-timedelta(milliseconds=20)))
    order = g.order_book.get(ack.broker_order_id)
    assert order.status is OrderStatus.EXPIRED
    assert order.filled_quantity == 0


def test_guarded_source_quote_cannot_cross_deadline_before_local_clock():
    at = CUTOFF-timedelta(milliseconds=20)
    g = gateway(lambda:at)
    ack = g.place_order(_bounded_gateway_request("source", "AAPL"))
    g.process_market_event(quote(CUTOFF))
    assert g.order_book.get(ack.broker_order_id).status is OrderStatus.EXPIRED


def test_legacy_unclamped_working_buy_expires_even_after_close_buffer():
    at = CUTOFF-timedelta(seconds=1)
    g = gateway(lambda:at)
    ack = g.place_order(_bounded_gateway_request("restored", "AAPL"))
    order = g.order_book.get(ack.broker_order_id)
    stale = replace(order, request=replace(order.request, entry_valid_until=None))
    assert temporal_terminal_reason(stale, evaluated_at=CLOSE+timedelta(minutes=10),
        long_position_quantity=D(0), regular_close_entry_buffer_seconds=BUFFER) is OrderTerminalReason.ENTRY_STALE


def test_existing_stop_remains_working_at_cutoff_then_liquidates_on_bid():
    now = [CUTOFF-timedelta(seconds=1)]
    g = gateway(lambda:now[0])
    buy = g.place_order(_bounded_gateway_request("buy", "AAPL"))
    g.process_market_event(quote(now[0],"4"))
    sell_request = _bounded_gateway_request("stop", "AAPL", side="SELL", quantity="4")
    sell_request = replace(sell_request, order=replace(sell_request.order,
        order_type=type(sell_request.order.order_type)("STOP"), stop_price=D("9.80")))
    stop = g.place_order(sell_request)
    assert stop.accepted
    now[0] = CUTOFF
    g.process_market_event(quote(now[0],sequence=2))
    assert g.order_book.get(buy.broker_order_id).status is OrderStatus.EXPIRED
    assert g.order_book.get(stop.broker_order_id).status is OrderStatus.ACCEPTED
    now[0] = CUTOFF+timedelta(seconds=1)
    event = quote(now[0],sequence=3)
    event = replace(event,payload=replace(event.payload,bid=D("9.70"),ask=D("9.71")))
    g.process_market_event(event)
    assert g.order_book.get(stop.broker_order_id).status is OrderStatus.FILLED

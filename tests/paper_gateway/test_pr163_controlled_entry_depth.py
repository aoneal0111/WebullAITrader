"""Real gateway controlled-local BUY depth guard; never constrain SELLs."""
from datetime import UTC, datetime, timedelta
from dataclasses import replace
from decimal import Decimal as D

from app.paper_gateway import PaperOrderGateway
from app.paper_trading.entry_exposure import PaperEntryExposureLimits
from app.paper_trading.order_book import PaperOrderBook
from app.paper_trading.order_models import OrderStatus
from tests.paper_gateway.test_gateway import _bounded_gateway_request, _bounded_quote

NOW = datetime(2026, 12, 28, 20, 0, tzinfo=UTC)


def gateway(clock):
    return PaperOrderGateway(PaperOrderBook(), clock=clock,
        entry_exposure_limits=PaperEntryExposureLimits(
            2, D("1000"), D("10000"), D("1000"),
            displayed_depth_participation_fraction=D(".25")))


def quote(at, ask="189", bid="1156", sequence=1):
    q = _bounded_quote(sequence, ask)
    return replace(q, timestamp=at, received_timestamp=at,
                   payload=replace(q.payload, bid_size=D(bid)))


def test_controlled_depth_limits_bind_only_native_profile():
    spec = dict(maximum_quantity="1000", maximum_position_dollars="10000", maximum_initial_risk="100")
    assert PaperEntryExposureLimits.from_bounded_experiment(spec, 2).displayed_depth_participation_fraction is None
    assert PaperEntryExposureLimits.from_bounded_experiment(
        spec, 2, controlled_native_sizing=True).displayed_depth_participation_fraction == D(".25")


def test_gateway_caps_combined_inventory_and_working_buys_without_mutating_request():
    now = [NOW]
    g = gateway(lambda: now[0])
    request = _bounded_gateway_request("oversized", "AAPL", quantity="713")
    assert g.entry_quantity_cap("AAPL") == 0
    assert not g.place_order(request).accepted
    g.process_market_event(quote(NOW))
    assert g.entry_quantity_cap("AAPL") == 47
    assert g.precheck_entry_exposure(request) == "PAPER_ENTRY_DEPTH_QUANTITY_LIMIT"
    assert not g.place_order(request).accepted
    assert not g.order_book.history()
    sized = _bounded_gateway_request("sized", "AAPL", quantity="47")
    accepted = g.place_order(sized)
    assert accepted.accepted
    order = g.order_book.get(accepted.broker_order_id)
    assert order.request.quantity == D(47)
    assert order.request.metadata["controlled_depth_cap"] == "47"
    assert g.entry_quantity_cap("AAPL") == 0
    assert not g.place_order(_bounded_gateway_request("repeat", "AAPL", quantity="1")).accepted


def test_final_dispatch_rechecks_changed_depth_after_preview():
    now = [NOW]
    g = gateway(lambda: now[0])
    g.process_market_event(quote(NOW))
    request = _bounded_gateway_request("race", "AAPL", quantity="47")
    assert g.precheck_entry_exposure(request) is None
    now[0] += timedelta(milliseconds=100)
    g.process_market_event(quote(now[0], ask="40", sequence=2))
    result = g.place_order(request)
    assert not result.accepted and result.message == "PAPER_ENTRY_DEPTH_QUANTITY_LIMIT"
    assert not g.order_book.history()


def test_stale_or_conflicting_book_never_blocks_already_held_protective_sell():
    now = [NOW]
    g = gateway(lambda: now[0])
    g.process_market_event(quote(NOW))
    buy = g.place_order(_bounded_gateway_request("entry", "AAPL", quantity="47"))
    assert buy.accepted
    now[0] += timedelta(milliseconds=100)
    g.process_market_event(quote(now[0], sequence=2))
    assert g.order_book.get(buy.broker_order_id).status is OrderStatus.FILLED
    g.process_market_event(quote(now[0], ask="40", sequence=3))
    assert g.entry_quantity_cap("AAPL") == 0
    now[0] += timedelta(seconds=3)
    request = _bounded_gateway_request("protection", "AAPL", side="SELL", quantity="47")
    request = replace(request, order=replace(request.order,
        order_type=type(request.order.order_type)("STOP"), stop_price=D("9.995")))
    sell = g.place_order(request)
    assert sell.accepted
    g.process_market_event(quote(now[0], ask="2", bid="100", sequence=4))
    assert g.order_book.get(sell.broker_order_id).status is OrderStatus.FILLED

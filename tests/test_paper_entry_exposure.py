from datetime import UTC, datetime, timedelta
from decimal import Decimal
from dataclasses import replace

from app.momentum_scanner import AssetClass
from app.paper_trading.entry_exposure import PaperEntryExposureLimits
from app.paper_trading.order_models import OrderRequest, OrderSide, OrderType
from app.paper_trading.orders import accept_order, apply_fill, cancel_order, create_order

D = Decimal
NOW = datetime(2026, 12, 28, 15, 0, tzinfo=UTC)
LIMITS = PaperEntryExposureLimits(1, D("10000"), D("25000"), D("100"))


def request(symbol="AAA", qty="600", price="4.25", stop="4.10"):
    return OrderRequest(symbol, AssetClass.STOCK, OrderSide.BUY, OrderType.LIMIT,
                        D(qty), limit_price=D(price), structural_stop_price=D(stop))


def accepted(r, identity="buy", at=NOW):
    return accept_order(create_order(r, order_id_factory=lambda: identity, clock=lambda: at), at=at)


def fill(order, quantity, price, seconds=1):
    return apply_fill(order, D(quantity), D(price), at=NOW+timedelta(seconds=seconds))


def sell(quantity, *, identity="sell", seconds=2):
    r = OrderRequest("AAA", AssetClass.STOCK, OrderSide.SELL, OrderType.MARKET, D(quantity))
    return fill(accepted(r, identity), quantity, "4.00", seconds)


def test_pending_buy_reserves_only_slot_and_cancellation_releases_it():
    a = accepted(request())
    b = request("BBB")
    assert LIMITS.rejection_reason(b, (a,)) == "PAPER_ENTRY_POSITION_LIMIT"
    canceled = cancel_order(a, at=NOW+timedelta(seconds=1))
    assert LIMITS.rejection_reason(b, (canceled,)) is None


def test_partial_fill_cancel_and_pending_exit_do_not_release_slot():
    a = cancel_order(fill(accepted(request()), "100", "4.25"), at=NOW+timedelta(seconds=2))
    b = request("BBB")
    s = accepted(OrderRequest("AAA", AssetClass.STOCK, OrderSide.SELL, OrderType.MARKET, D("100")), "sell")
    assert LIMITS.rejection_reason(b, (a, s)) == "PAPER_ENTRY_POSITION_LIMIT"
    assert LIMITS.rejection_reason(s.request, (a, s)) is None
    assert LIMITS.rejection_reason(b, (a, fill(s, "40", "4.00", 3))) == "PAPER_ENTRY_POSITION_LIMIT"
    assert LIMITS.rejection_reason(b, (a, fill(s, "100", "4.00", 3))) is None


def test_same_symbol_orders_share_risk_budget_including_partial_fill():
    a = accepted(request())
    # 600 * 0.15 = 90 risk; 67 * 0.15 = 10.05 more.
    assert LIMITS.rejection_reason(request(qty="67"), (a,)) == "PAPER_ENTRY_AGGREGATE_MODELED_RISK_LIMIT"
    assert LIMITS.rejection_reason(request(qty="66"), (a,)) is None
    partial = fill(a, "100", "4.20")
    assert LIMITS.rejection_reason(request(qty="67"), (partial,)) == "PAPER_ENTRY_AGGREGATE_MODELED_RISK_LIMIT"
    canceled = cancel_order(partial, at=NOW+timedelta(seconds=2))
    assert LIMITS.rejection_reason(request(qty="500"), (canceled,)) is None


def test_quantity_and_position_notional_limits_are_aggregate():
    limits = PaperEntryExposureLimits(1, D("10"), D("100"), D("100"))
    a = accepted(request(qty="6", price="10", stop="9.5"))
    assert limits.rejection_reason(request(qty="5", price="10", stop="9.5"), (a,)) == "PAPER_ENTRY_AGGREGATE_QUANTITY_LIMIT"
    assert limits.rejection_reason(request(qty="4", price="11", stop="10.5"), (a,)) == "PAPER_ENTRY_AGGREGATE_NOTIONAL_LIMIT"
    assert limits.rejection_reason(request(qty="4", price="10", stop="9.5"), (a,)) is None


def test_reduction_conservatively_keeps_highest_risk_lots_and_flat_resets():
    a = fill(accepted(request(qty="100", price="5", stop="4.8")), "100", "5", 1)
    b = fill(accepted(request(qty="100", price="5", stop="4.2"), "b"), "100", "5", 2)
    partial = sell("100", seconds=3)
    # Remaining 100 shares could all have 0.80 modeled risk, not 0.20.
    assert LIMITS.rejection_reason(request(qty="150"), (a, b, partial)) == "PAPER_ENTRY_AGGREGATE_MODELED_RISK_LIMIT"
    final = sell("100", identity="sell2", seconds=4)
    assert LIMITS.rejection_reason(request(qty="600"), (a, b, partial, final)) is None


def test_missing_active_geometry_fails_closed_but_legacy_flat_does_not_block():
    a = fill(accepted(replace(request(qty="10"), structural_stop_price=None)), "10", "4.25")
    assert LIMITS.rejection_reason(request(qty="1"), (a,)) == "PAPER_ENTRY_EXPOSURE_UNVERIFIED"
    assert LIMITS.rejection_reason(request(), (a, sell("10"))) is None
    assert LIMITS.rejection_reason(replace(request(qty="1"), structural_stop_price=None), ()) == "PAPER_ENTRY_EXPOSURE_UNVERIFIED"


def test_restart_inconsistent_short_inventory_blocks_new_buy_but_not_sell():
    assert LIMITS.rejection_reason(request("BBB"), (sell("1"),)) == "PAPER_ENTRY_EXPOSURE_UNVERIFIED"
    assert LIMITS.rejection_reason(sell("1").request, (sell("1"),)) is None

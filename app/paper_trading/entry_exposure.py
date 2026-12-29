"""Bounded local PAPER entry exposure derived from the active campaign book.

Evaluate under the gateway mutation lock; accepted BUYs reserve capacity.
Modeled initial risk is not a guarantee of stop execution proceeds.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, DecimalException

from app.paper_trading.entry_depth import CONTROLLED_DEPTH_PARTICIPATION
from app.paper_trading.order_models import OrderRequest, OrderSide, OrderType, PaperOrder

ZERO = Decimal("0")
# Controlled native simulator only; a provisional transition buffer, not a loss guarantee.
CONTROLLED_REGULAR_CLOSE_ENTRY_BUFFER_SECONDS = 300


@dataclass(frozen=True, slots=True)
class PaperEntryExposureLimits:
    maximum_open_positions: int
    maximum_quantity: Decimal
    maximum_position_dollars: Decimal
    maximum_initial_risk: Decimal
    regular_close_entry_buffer_seconds: int = 0
    displayed_depth_participation_fraction: Decimal | None = None

    def __post_init__(self) -> None:
        if type(self.maximum_open_positions) is not int or self.maximum_open_positions < 1:
            raise ValueError("PAPER_ENTRY_POSITION_LIMIT_INVALID")
        if (type(self.regular_close_entry_buffer_seconds) is not int
                or not 0 <= self.regular_close_entry_buffer_seconds <= 3600):
            raise ValueError("PAPER_ENTRY_CLOSE_BUFFER_INVALID")
        fraction = self.displayed_depth_participation_fraction
        if fraction is not None and (not isinstance(fraction, Decimal)
                or not fraction.is_finite() or not ZERO < fraction <= 1):
            raise ValueError("PAPER_ENTRY_DEPTH_FRACTION_INVALID")
        if any(not isinstance(value, Decimal) or not value.is_finite() or value <= ZERO
               for value in (self.maximum_quantity, self.maximum_position_dollars,
                             self.maximum_initial_risk)):
            raise ValueError("PAPER_ENTRY_EXPOSURE_LIMIT_INVALID")

    @classmethod
    def from_bounded_experiment(cls, limits: dict, maximum_open_positions: int, *,
                                controlled_native_sizing: bool = False):
        if type(controlled_native_sizing) is not bool:
            raise ValueError("PAPER_ENTRY_CLOSE_BUFFER_SCOPE_INVALID")
        return cls(maximum_open_positions, Decimal(limits["maximum_quantity"]),
                   Decimal(limits["maximum_position_dollars"]),
                   Decimal(limits["maximum_initial_risk"]),
                   CONTROLLED_REGULAR_CLOSE_ENTRY_BUFFER_SECONDS if controlled_native_sizing else 0,
                   CONTROLLED_DEPTH_PARTICIPATION if controlled_native_sizing else None)

    def rejection_reason(self, candidate: OrderRequest, history: tuple[PaperOrder, ...]) -> str | None:
        """Reserve slots for working BUYs and residual inventory.

        Retained lots are conservatively valued at their entry limit (or
        higher actual fill price) and original structural stop. When exits
        reduce inventory, use the most expensive retained quantities
        independently for notional and modeled risk rather than assuming
        favorable tax-lot attribution. A flat episode releases its lots.
        Pending SELLs never count as completed exits.
        """
        if candidate.side is not OrderSide.BUY:
            return None
        try:
            net = defaultdict(lambda: ZERO)
            pending = []
            for order in history:
                if not order.filled_quantity.is_finite():
                    raise ValueError("invalid filled quantity")
                sign = 1 if order.side is OrderSide.BUY else -1
                net[order.symbol] += sign * order.filled_quantity
                if (order.side is OrderSide.BUY and not order.is_terminal
                        and order.remaining_quantity > ZERO):
                    pending.append(order)
            if any(quantity < ZERO for quantity in net.values()):
                return "PAPER_ENTRY_EXPOSURE_UNVERIFIED"
            reserved = {symbol for symbol, quantity in net.items() if quantity > ZERO}
            reserved.update(order.symbol for order in pending)
            reserved.add(candidate.symbol)
            if len(reserved) > self.maximum_open_positions:
                return "PAPER_ENTRY_POSITION_LIMIT"

            price, risk = _geometry(candidate)
            quantity = candidate.quantity
            if not quantity.is_finite() or quantity <= ZERO:
                raise ValueError("invalid candidate quantity")
            notional = quantity * price
            modeled_risk = quantity * risk
            for order in pending:
                if order.symbol != candidate.symbol:
                    continue
                price, risk = _geometry(order.request)
                remaining = order.remaining_quantity
                quantity += remaining
                notional += remaining * price
                modeled_risk += remaining * risk

            if net[candidate.symbol] > ZERO:
                lots = _active_episode_lots(history, candidate.symbol, net[candidate.symbol])
                quantity += net[candidate.symbol]
                notional += _upper_bound(lots, net[candidate.symbol], 1)
                modeled_risk += _upper_bound(lots, net[candidate.symbol], 2)
            if quantity > self.maximum_quantity:
                return "PAPER_ENTRY_AGGREGATE_QUANTITY_LIMIT"
            if notional > self.maximum_position_dollars:
                return "PAPER_ENTRY_AGGREGATE_NOTIONAL_LIMIT"
            if modeled_risk > self.maximum_initial_risk:
                return "PAPER_ENTRY_AGGREGATE_MODELED_RISK_LIMIT"
            return None
        except (ValueError, TypeError, DecimalException):
            return "PAPER_ENTRY_EXPOSURE_UNVERIFIED"


def _geometry(request: OrderRequest, fill_price: Decimal | None = None) -> tuple[Decimal, Decimal]:
    price = request.limit_price
    stop = request.structural_stop_price
    if (request.order_type is not OrderType.LIMIT or price is None or stop is None
            or not price.is_finite() or not stop.is_finite() or not ZERO < stop < price):
        raise ValueError("unverified entry geometry")
    if fill_price is not None:
        if not fill_price.is_finite() or fill_price <= ZERO:
            raise ValueError("unverified fill price")
        price = max(price, fill_price)
    return price, price - stop


def _active_episode_lots(history: tuple[PaperOrder, ...], symbol: str, expected: Decimal):
    events = []
    for order in history:
        if order.symbol != symbol or order.filled_quantity == ZERO:
            continue
        if sum((fill.quantity for fill in order.fills), ZERO) != order.filled_quantity:
            raise ValueError("missing fill evidence")
        for fill in order.fills:
            events.append((fill.timestamp, 0 if order.side is OrderSide.BUY else 1,
                           order.request, fill))
    # Same-timestamp ordering is ambiguous. Buys first conservatively retain
    # old lots when an exit and a reentry share the same timestamp.
    events.sort(key=lambda event: event[:2])
    inventory = ZERO
    lots = []
    for _, side, request, fill in events:
        if not fill.quantity.is_finite() or fill.quantity <= ZERO:
            raise ValueError("invalid fill quantity")
        if side == 0:
            inventory += fill.quantity
            lots.append((fill.quantity, request, fill.price))
        else:
            inventory -= fill.quantity
            if inventory < ZERO:
                raise ValueError("negative inventory")
        if inventory == ZERO:
            lots.clear()
    if inventory != expected:
        raise ValueError("inventory mismatch")
    return [(quantity, *_geometry(request, price)) for quantity, request, price in lots]


def _upper_bound(lots, quantity: Decimal, index: int) -> Decimal:
    total = ZERO
    remaining = quantity
    for lot in sorted(lots, key=lambda lot: lot[index], reverse=True):
        used = min(remaining, lot[0])
        total += used * lot[index]
        remaining -= used
        if remaining == ZERO:
            return total
    raise ValueError("insufficient lot evidence")

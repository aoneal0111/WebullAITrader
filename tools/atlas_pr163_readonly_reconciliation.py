"""Read-only startup inventory gate for an isolated PAPER gateway.

This is a conservative *preflight*, not authorization to start the operational
desktop. Neither the account nor durable order ownership is verified here.
Never call reconcile_protection or quarantine_working_buys from this module:
both are allowed to mutate orders in the normal startup path.
"""
from __future__ import annotations

from decimal import Decimal


_TERMINAL = frozenset({"FILLED", "CANCELLED", "REJECTED", "EXPIRED"})


def inspect_paper_order_book(
    order_book, *, position_quantity_source, inventory_symbols=(),
) -> dict[str, object]:
    """Return category/count evidence; never call execution or mutation ports.

    A nonzero position remains blocked even if a STOP appears in the local
    order book: broker-side correlation, quantity and ownership are unverified.
    The supplied position source must be a closed, offline/synthetic read model.
    """
    orders = tuple(order_book.history())
    # A local order book cannot enumerate untracked account positions.
    # Combine explicit synthetic inventory symbols with local order symbols.
    symbols = sorted(
        {str(order.symbol) for order in orders}
        | {str(symbol) for symbol in inventory_symbols}
    )
    outstanding_buys = 0
    working_stops = 0
    working_targets = 0
    active_positions = 0
    for symbol in symbols:
        quantity = Decimal(position_quantity_source(symbol))
        if quantity != 0:
            active_positions += 1
        for order in orders:
            if str(order.symbol) != symbol:
                continue
            status = getattr(order.status, "value", str(order.status))
            if status in _TERMINAL:
                continue
            remaining = Decimal(order.request.quantity) - Decimal(order.filled_quantity)
            if remaining <= 0:
                continue
            side = getattr(order.request.side, "value", str(order.request.side))
            reason = str(getattr(order.request, "execution_reason", ""))
            if side == "BUY":
                outstanding_buys += 1
            elif side == "SELL" and reason == "STOP":
                working_stops += 1
            elif side == "SELL" and reason == "FIRST_TARGET":
                working_targets += 1
    return {
        "mode": "DISPOSABLE_PAPER_ORDERBOOK_READ_ONLY_PREFLIGHT",
        "orders_seen": len(orders),
        "symbols_seen": len(symbols),
        "active_position_symbols": active_positions,
        "working_buy_orders": outstanding_buys,
        "working_stop_orders": working_stops,
        "working_first_target_orders": working_targets,
        "inventory_scope": "LOCAL_ORDERS_PLUS_EXPLICIT_SYNTHETIC_SYMBOLS",
        "authoritative_account_inventory_verified": False,
        "broker_connected": False,
        "order_mutations_attempted": False,
        "order_ownership_verified": False,
        "exact_protection_reconciled": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "next_gate": (
            "ACTIVE_POSITION_REQUIRES_AUTHORITATIVE_PROTECTION_AUDIT"
            if active_positions
            else "WORKING_BUYS_REQUIRE_QUARANTINE_REVIEW"
            if outstanding_buys
            else "CONTROLLED_NONMUTATING_DESKTOP_STARTUP_STILL_REQUIRED"
        ),
    }

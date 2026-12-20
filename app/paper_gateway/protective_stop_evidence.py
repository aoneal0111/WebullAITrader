"""Conservative, read-only evidence classification for durable PAPER STOP claims.

This module cannot settle a dispatch, authorize another order, or establish
external broker truth. The local PAPER order ledger can only corroborate a
matching working STOP; absence or a terminal row is never proof that an
earlier uncertain gateway attempt was safely rejected.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from decimal import Decimal

from app.paper_trading.order_models import OrderSide, OrderType


def classify_protective_stop_intents(
    claims: Iterable[Mapping[str, str]],
    orders: Iterable[object],
) -> tuple[dict[str, object], ...]:
    """Return diagnostic snapshots without mutating claims or orders.

    A claim lacks a dispatch ID; consequently even one locally working STOP
    cannot identify or settle the specific claimed submission.
    """
    all_orders = tuple(orders)
    rows: list[dict[str, object]] = []
    for claim in claims:
        lifecycle = claim["lifecycle_id"]
        symbol = claim["symbol"]
        matches = tuple(
            order for order in all_orders
            if order.symbol == symbol
            and order.request.strategy_lifecycle_id == lifecycle
            and order.request.side is OrderSide.SELL
            and order.request.order_type is OrderType.STOP
        )
        working = tuple(order for order in matches if not order.is_terminal)
        if len(working) > 1:
            classification = "MULTIPLE_WORKING_STOPS_UNRESOLVED"
        elif len(working) == 1:
            classification = "LOCAL_WORKING_STOP_OBSERVED_UNSETTLED"
        elif matches:
            classification = "LOCAL_TERMINAL_STOP_ONLY_UNRESOLVED"
        else:
            classification = "NO_MATCHING_LOCAL_STOP_UNRESOLVED"
        rows.append({
            "campaign_id": claim["campaign_id"],
            "lifecycle_id": lifecycle,
            "symbol": symbol,
            "role": claim["role"],
            "claimed_at": claim["claimed_at"],
            "evidence_state": classification,
            "matching_local_stop_count": len(matches),
            "working_local_stop_count": len(working),
            "working_local_stop_order_ids": tuple(
                order.order_id for order in working
            ),
            "working_local_stop_quantities": tuple(
                str(Decimal(order.remaining_quantity)) for order in working
            ),
            # Explicitly never infer broker acceptance or dispatch settlement.
            "dispatch_settled": False,
            "safe_to_release_claim": False,
            "safe_to_retry": False,
        })
    return tuple(rows)

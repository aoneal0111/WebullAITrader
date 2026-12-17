"""PR161 PAPER account inventory: read-only broker calls, no Atlas startup.

Requires explicitly selected PAPER trading environment, LIVE disabled and
--inspect-paper-account. Does not open SQLite, start the GUI, or reconcile
orders. No order creation/cancellation/replacement method is invoked.
The exported summary deliberately omits account identifiers and order IDs.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
import json
import os

from app.configuration.models import TradingEnvironment


def verify_paper_only(environment: dict[str, str], configuration: object) -> None:
    if environment.get("WEBULL_TRADING_ENVIRONMENT", "").strip().upper() != "PAPER":
        raise RuntimeError("EXPLICIT_PAPER_ENVIRONMENT_REQUIRED")
    if environment.get("LIVE_TRADING_ENABLED", "").strip().lower() not in {
        "", "false", "0", "no", "off",
    }:
        raise RuntimeError("LIVE_TRADING_MUST_BE_DISABLED")
    if environment.get("BROKER_INTEGRATION_MODE", "").strip().upper() not in {
        "", "PAPER",
    }:
        raise RuntimeError("PAPER_BROKER_INTEGRATION_REQUIRED")
    if getattr(configuration, "environment", None) is not TradingEnvironment.PAPER:
        raise RuntimeError("CONFIGURATION_NOT_PAPER")
    if bool(getattr(configuration, "live_trading_enabled", True)):
        raise RuntimeError("CONFIGURATION_LIVE_ENABLED")
    scoped = getattr(configuration, "trading", None)
    if scoped is not None and scoped.environment is not TradingEnvironment.PAPER:
        raise RuntimeError("TRADING_CONNECTION_NOT_PAPER")
    if str(getattr(configuration, "broker_provider", "")).lower() != "webull":
        raise RuntimeError("EXPECTED_WEBULL_PROVIDER")


def summarize_paper_inventory(positions: tuple, orders: tuple) -> dict:
    """Aggregate immutable, read-only broker data; never infer order ownership."""
    holdings = defaultdict(Decimal)
    for position in positions:
        if position.quantity != 0:
            holdings[position.symbol] += Decimal(position.quantity)
    working = defaultdict(list)
    for order in orders:
        status = getattr(order.status, "value", str(order.status))
        if status in {"FILLED", "CANCELLED", "REJECTED", "EXPIRED"}:
            continue
        remaining = max(Decimal(0), Decimal(order.quantity) - Decimal(order.filled_quantity))
        if remaining <= 0:
            continue
        working[order.symbol].append(order)
    symbols = sorted(set(holdings) | set(working))
    results = []
    for symbol in symbols:
        position_quantity = holdings[symbol]
        orders_for_symbol = working[symbol]
        stops = [
            item for item in orders_for_symbol
            if item.side.value == "SELL" and item.order_type.value in {"STOP", "STOP_LIMIT"}
        ]
        stop_coverage = sum(
            (Decimal(item.quantity) - Decimal(item.filled_quantity) for item in stops),
            Decimal(0),
        )
        targets = [
            item for item in orders_for_symbol
            if item.side.value == "SELL" and item.order_type.value == "LIMIT"
        ]
        flags = []
        if position_quantity > 0 and not stops:
            flags.append("NO_WORKING_SELL_STOP")
        if position_quantity > 0 and stop_coverage < position_quantity:
            flags.append("SELL_STOP_QUANTITY_INSUFFICIENT")
        if len(stops) > 1:
            flags.append("MULTIPLE_SELL_STOPS_REVIEW")
        if position_quantity == 0 and orders_for_symbol:
            flags.append("WORKING_ORDERS_WITHOUT_POSITION_REVIEW")
        if position_quantity < 0:
            flags.append("SHORT_POSITION_REQUIRES_MANUAL_REVIEW")
        results.append({
            "symbol": symbol,
            "position_quantity": str(position_quantity),
            "working_orders": len(orders_for_symbol),
            "sell_stop_orders": len(stops),
            "sell_stop_quantity": str(stop_coverage),
            "sell_limit_orders": len(targets),
            "flags": flags,
        })
    return {
        "mode": "WEBULL_PAPER_READ_ONLY_INVENTORY",
        "symbols": results,
        "symbols_with_flags": sum(bool(item["flags"]) for item in results),
        "position_count": sum(p.quantity != 0 for p in positions),
        "working_order_count": sum(len(x) for x in working.values()),
        "broker_mutations_attempted": False,
        "exact_protection_reconciled": False,
        "order_ownership_verified": False,
        "read_only_account_snapshot": True,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inspect-paper-account", action="store_true")
    args = parser.parse_args()
    if not args.inspect_paper_account:
        parser.error("EXPLICIT_READ_ONLY_PAPER_ACKNOWLEDGEMENT_REQUIRED")

    from app.configuration.loader import load_configuration
    from app.live_execution.broker_factory import build_webull_broker

    configuration = load_configuration()
    verify_paper_only(dict(os.environ), configuration)
    # Unlike operational_main, this does not open local stores or invoke
    # reconcile_startup. Broker adapter connect/get/disconnect are GET only.
    broker = build_webull_broker(configuration)
    try:
        broker.connect()
        positions = broker.get_positions()
        orders = broker.get_orders()
        summary = summarize_paper_inventory(positions, orders)
    finally:
        broker.disconnect()
    summary["observed_at_utc"] = datetime.now(timezone.utc).isoformat()
    print(json.dumps(summary, sort_keys=True, indent=2), flush=True)
    return 0 if summary["symbols_with_flags"] == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())

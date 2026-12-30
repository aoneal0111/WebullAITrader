"""Read-only timing audit of a closed Atlas controlled local PAPER session."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal, DecimalException
from pathlib import Path
import json
import sqlite3

PREFIX = "atlas-pr163-controlled-paper-"
MAX_ORDERS = 2000
MAX_REJECTION_EVENTS = 10000


def _stamp(value):
    at = datetime.fromisoformat(value)
    if at.utcoffset() is None:
        raise ValueError("NAIVE_LEDGER_TIMESTAMP")
    return at


def _rejection_events(db):
    """Read direct durable gateway messages, separately from capture gates."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone() is None:
        return dict(status="EVENT_TABLE_UNAVAILABLE", count=None, by_message={}, by_symbol={}, samples=[])
    counts, symbols = Counter(), Counter()
    samples = []
    invalid = 0
    for i, (sequence, raw) in enumerate(db.execute(
            "SELECT sequence,payload FROM events WHERE event_type='ORDER_REJECTED' ORDER BY sequence LIMIT ?",
            (MAX_REJECTION_EVENTS+1,))):
        if i >= MAX_REJECTION_EVENTS:
            return dict(status="REJECTION_EVENT_BOUND_EXCEEDED", count=None, by_message={}, by_symbol={}, samples=[])
        try:
            event = json.loads(raw)
            order = event["order"]
            message, symbol = event["message"], event["symbol"]
            if (event["sequence"] != sequence or event["event_type"] != "ORDER_REJECTED"
                    or event.get("fill") is not None or order["status"] != "REJECTED"
                    or order["symbol"] != symbol or order["side"] not in {"BUY","SELL"}
                    or Decimal(order["filled_quantity"]) != 0
                    or not isinstance(message,str) or not 0 < len(message) <= 1024
                    or not isinstance(symbol,str) or not 0 < len(symbol) <= 128
                    or not isinstance(order["order_id"],str) or not order["order_id"]):
                raise ValueError("invalid rejection event")
            at = _stamp(event["timestamp"])
            qty = Decimal(order["quantity"])
            if not qty.is_finite() or qty <= 0:
                raise ValueError("invalid rejected quantity")
        except (KeyError,ValueError,TypeError,ArithmeticError,AttributeError):
            invalid += 1
            continue
        counts[message] += 1
        symbols[symbol] += 1
        if len(samples) < 128:
            samples.append(dict(sequence=sequence,timestamp=at.isoformat(),symbol=symbol,
                                side=order["side"],quantity=str(qty),client_order_id=order["order_id"],
                                lifecycle_id=order.get("lifecycle_id"),gateway_message=message))
    return dict(status="PARTIAL_INVALID_EVENT_EVIDENCE" if invalid else "RECORDED_DURABLE_EVENTS",
                count=sum(counts.values()), invalid_events=invalid, by_message=dict(counts),
                by_symbol=dict(symbols), samples=samples, omitted_examples=sum(counts.values())-len(samples),
                note="Event sequences count durable rejection events, not independent setups or necessarily distinct orders. Gate observations require explicit correlation; symbol/time alone is not proof.")

def audit(root: Path) -> dict:
    root = root.resolve(strict=True)
    if not root.is_dir() or not root.name.startswith(PREFIX):
        raise ValueError("CONTROLLED_ROOT_REQUIRED")
    def read_small(name):
        path = root / name
        if path.is_symlink() or path.stat().st_size > 1024**2:
            raise ValueError("CONTROLLED_EVIDENCE_BOUND")
        return json.loads(path.read_text(encoding="utf-8"))
    receipt = read_small("test-session.json")
    summary = read_small("controlled-session-summary.json")
    if (receipt.get("scope") != "FRESH_LOCAL_SIMULATOR_ONLY"
            or receipt.get("state") != "CLOSED"
            or summary.get("scope") != "CONTROLLED_LOCAL_PAPER_END_EVIDENCE_V1"
            or summary.get("process_close") != "CLEAN"
            or receipt.get("broker_order_mutations_authorized") is not False
            or summary.get("broker_order_mutations_authorized") is not False):
        raise ValueError("CLEAN_CONTROLLED_SIMULATOR_CLOSE_REQUIRED")
    path = root / "db" / "paper-execution.sqlite3"
    if path.resolve(strict=True) != path or not path.is_file() or path.stat().st_size > 128*1024**2:
        raise ValueError("CONTROLLED_LEDGER_BOUND")
    connection = sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=.25)
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        if connection.execute("SELECT value FROM metadata WHERE key='environment'").fetchone() != ("PAPER",):
            raise ValueError("PAPER_LEDGER_REQUIRED")
        payloads = connection.execute("SELECT payload FROM orders LIMIT ?", (MAX_ORDERS+1,)).fetchall()
        if len(payloads) > MAX_ORDERS:
            raise ValueError("CONTROLLED_ORDER_COUNT_BOUND")
        rejections = _rejection_events(connection)
    finally:
        connection.close()
    groups = defaultdict(list)
    for (payload,) in payloads:
        order = json.loads(payload)
        req = order["request"]
        meta = req.get("metadata") or {}
        lifecycle = req.get("strategy_lifecycle_id")
        if not lifecycle:
            lifecycle = "UNATTRIBUTED:" + order["order_id"]
        at = _stamp(order["created_at"])
        updated = _stamp(order["updated_at"])
        fills = []
        for fill in order["fills"]:
            fill_at = _stamp(fill["timestamp"])
            fills.append(dict(time=fill_at.isoformat(), quantity=fill["quantity"],
                              price=fill["price"], commission=fill.get("commission"),
                              slippage=fill.get("slippage"),
                              create_to_fill_ms=round((fill_at-at).total_seconds()*1000, 3)))
        groups[lifecycle].append(dict(order_id=order["order_id"], symbol=req["symbol"],
            strategy=meta.get("strategy_owner") or str(lifecycle).split("|")[0],
            strategy_family=meta.get("strategy_family"),
            side=req["side"], status=order["status"], reason=req.get("execution_reason") or meta.get("reason"),
            quantity=req["quantity"], filled_quantity=order["filled_quantity"],
            order_type=req.get("order_type"), limit_price=req.get("limit_price"),
            stop_price=req.get("stop_price"), structural_stop_price=req.get("structural_stop_price"),
            recorded_risk_dollars=meta.get("risk_dollars"), stop_triggered=meta.get("stop_triggered"),
            controlled_depth_at_dispatch={key: meta[key] for key in (
                "controlled_depth_cap", "controlled_depth_source_at", "controlled_depth_receipt_at",
                "controlled_depth_bid", "controlled_depth_ask", "controlled_depth_bid_size",
                "controlled_depth_ask_size", "controlled_depth_reserved_quantity",
                "controlled_depth_participation_fraction",
            ) if key in meta} or None,
            created_at=at.isoformat(), updated_at=updated.isoformat(),
            average_fill_price=order.get("average_fill_price"), fills=fills))
    lifecycles = []
    for identity, orders in sorted(groups.items()):
        orders.sort(key=lambda item: _stamp(item["created_at"]))
        buys = [_stamp(fill["time"]) for item in orders if item["side"] == "BUY" for fill in item["fills"]]
        sells = [_stamp(fill["time"]) for item in orders if item["side"] == "SELL" for fill in item["fills"]]
        first_buy, first_sell = min(buys, default=None), min(sells, default=None)
        elapsed = round((first_sell-first_buy).total_seconds()*1000,3) if first_buy and first_sell else None
        stop_fills = sorted(
            (fill for item in orders if item["side"] == "SELL"
             and (item["order_type"] == "STOP" or item["reason"] == "STOP")
             for fill in item["fills"]),
            key=lambda fill: _stamp(fill["time"]),
        )
        first_stop = _stamp(stop_fills[0]["time"]) if stop_fills else None
        last_stop = _stamp(stop_fills[-1]["time"]) if stop_fills else None
        # Quantity is actual net inventory within this lifecycle, not order size.
        # Aggregate all fills at the same timestamp rather than inventing ordering.
        remaining_after_first_stop = None
        if first_stop is not None and not identity.startswith("UNATTRIBUTED:"):
            remaining_after_first_stop = sum(
                (Decimal(fill["quantity"]) * (1 if item["side"] == "BUY" else -1)
                 for item in orders for fill in item["fills"]
                 if _stamp(fill["time"]) <= first_stop), Decimal("0"))
        stop_slippage = (
            sum((Decimal(fill["slippage"]) * Decimal(fill["quantity"]) for fill in stop_fills),
                Decimal("0"))
            if stop_fills and all(fill["slippage"] is not None for fill in stop_fills)
            else None
        )
        lifecycles.append(dict(lifecycle_id=identity, symbol=orders[0]["symbol"], strategy=orders[0]["strategy"],
            first_buy_fill=first_buy.isoformat() if first_buy else None,
            first_sell_fill=first_sell.isoformat() if first_sell else None,
            first_buy_to_first_sell_ms=elapsed,
            stop_fill_count=len(stop_fills),
            first_stop_fill=first_stop.isoformat() if first_stop else None,
            last_stop_fill=last_stop.isoformat() if last_stop else None,
            first_stop_fill_to_last_stop_fill_ms=round((last_stop-first_stop).total_seconds()*1000,3) if first_stop and last_stop else None,
            recorded_net_quantity_after_first_stop_timestamp=str(remaining_after_first_stop) if remaining_after_first_stop is not None else None,
            recorded_stop_slippage_usd=str(stop_slippage) if stop_slippage is not None else None,
            chronology="NEGATIVE_INTERVAL" if elapsed is not None and elapsed < 0 else
                "EXACT_SAME_LEDGER_TIME" if elapsed == 0 else "DISTINCT_LEDGER_TIMES" if elapsed is not None else "INCOMPLETE_PAIR",
            orders=orders))
    return dict(scope="CONTROLLED_LOCAL_PAPER_FILL_TIMING_V1", orders=len(payloads),
        lifecycle_count=len(lifecycles), timelines=lifecycles, durable_gateway_rejections=rejections,
        note="Recorded simulator fills; stop slippage is signed recorded per-share slippage times fill quantity, not a reconstruction from the final order request. Net quantity at first STOP timestamp includes all simultaneous fills. No assertion of real market execution or decision timing.",
        broker_order_mutations_authorized=False, operational_start_authorized=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(audit(args.root), indent=2))
        return 0
    except (OSError, ValueError, TypeError, KeyError, DecimalException, sqlite3.Error) as exc:
        print("CONTROLLED_FILL_AUDIT_UNVERIFIED=" + type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

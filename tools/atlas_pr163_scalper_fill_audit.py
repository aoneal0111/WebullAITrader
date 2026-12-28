"""Read-only timing audit of a closed Atlas controlled local PAPER session."""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime
from pathlib import Path
import json
import sqlite3

PREFIX = "atlas-pr163-controlled-paper-"
MAX_ORDERS = 2000


def _stamp(value):
    at = datetime.fromisoformat(value)
    if at.utcoffset() is None:
        raise ValueError("NAIVE_LEDGER_TIMESTAMP")
    return at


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
                              create_to_fill_ms=round((fill_at-at).total_seconds()*1000, 3)))
        groups[lifecycle].append(dict(order_id=order["order_id"], symbol=req["symbol"],
            strategy=meta.get("strategy_owner") or str(lifecycle).split("|")[0],
            strategy_family=meta.get("strategy_family"),
            side=req["side"], status=order["status"], reason=req.get("execution_reason") or meta.get("reason"),
            quantity=req["quantity"], filled_quantity=order["filled_quantity"],
            created_at=at.isoformat(), updated_at=updated.isoformat(),
            average_fill_price=order.get("average_fill_price"), fills=fills))
    lifecycles = []
    for identity, orders in sorted(groups.items()):
        orders.sort(key=lambda item: _stamp(item["created_at"]))
        buys = [_stamp(fill["time"]) for item in orders if item["side"] == "BUY" for fill in item["fills"]]
        sells = [_stamp(fill["time"]) for item in orders if item["side"] == "SELL" for fill in item["fills"]]
        first_buy, first_sell = min(buys, default=None), min(sells, default=None)
        elapsed = round((first_sell-first_buy).total_seconds()*1000,3) if first_buy and first_sell else None
        lifecycles.append(dict(lifecycle_id=identity, symbol=orders[0]["symbol"], strategy=orders[0]["strategy"],
            first_buy_fill=first_buy.isoformat() if first_buy else None,
            first_sell_fill=first_sell.isoformat() if first_sell else None,
            first_buy_to_first_sell_ms=elapsed,
            chronology="NEGATIVE_INTERVAL" if elapsed is not None and elapsed < 0 else
                "EXACT_SAME_LEDGER_TIME" if elapsed == 0 else "DISTINCT_LEDGER_TIMES" if elapsed is not None else "INCOMPLETE_PAIR",
            orders=orders))
    return dict(scope="CONTROLLED_LOCAL_PAPER_FILL_TIMING_V1", orders=len(payloads),
        lifecycle_count=len(lifecycles), timelines=lifecycles,
        note="Recorded simulator fill times; no assertion of real market execution or decision timing.",
        broker_order_mutations_authorized=False, operational_start_authorized=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(audit(args.root), indent=2))
        return 0
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
        print("CONTROLLED_FILL_AUDIT_UNVERIFIED=" + type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

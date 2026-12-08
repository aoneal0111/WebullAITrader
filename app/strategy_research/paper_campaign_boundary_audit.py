"""Bounded, read-only campaign boundary audit of a stopped Atlas PAPER ledger.

Counts stale-looking accepted orders *by campaign*, without changing order
state or promoting ledger evidence to broker position/protection proof.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path

from app.read_only_sqlite import bounded_rows, read_database

MAX_ORDERS = 5000
MAX_BYTES = 32_000_000


def audit(path: Path) -> dict:
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 2_000_000_000:
        raise ValueError("EXISTING_BOUNDED_LEDGER_REQUIRED")
    with read_database(path) as db:
        if db.execute("SELECT value FROM metadata WHERE key='environment'").fetchone() != ("PAPER",):
            raise ValueError("PAPER_ENVIRONMENT_REQUIRED")
        active = db.execute(
            "SELECT value FROM metadata WHERE key='active_campaign_id'"
        ).fetchone()
        if not active or not isinstance(active[0], str) or not active[0]:
            raise ValueError("ACTIVE_CAMPAIGN_ID_REQUIRED")
        campaigns = bounded_rows(db,
            "SELECT campaign_id,status,started_at,ended_at,reason FROM paper_campaigns ORDER BY campaign_id",
            (), 20, 100_000)
        count = db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        if count > MAX_ORDERS:
            raise ValueError("ORDER_COUNT_BOUND")
        orders = bounded_rows(db, "SELECT payload FROM orders ORDER BY order_id",
                              (), MAX_ORDERS, MAX_BYTES)
    active_id = active[0]
    if len({c[0] for c in campaigns}) != len(campaigns):
        raise ValueError("DUPLICATE_CAMPAIGN_ID")
    if not any(c[0] == active_id and c[1] == "ACTIVE" for c in campaigns):
        raise ValueError("INCONSISTENT_ACTIVE_CAMPAIGN_METADATA")
    records = {str(c[0]): {"status": str(c[1]), "started_at": str(c[2]),
                            "ended_at_present": c[3] is not None,
                            "orders": 0, "accepted_orders": 0,
                            "accepted_stops": 0, "accepted_limits": 0,
                            "filled_orders": 0, "orders_with_fills": 0}
               for c in campaigns}
    legacy_count = 0
    for (raw,) in orders:
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("INVALID_ORDER_PAYLOAD")
        campaign = value.get("paper_campaign_id", "legacy-paper-campaign")
        if not isinstance(campaign, str) or not campaign:
            raise ValueError("INVALID_ORDER_CAMPAIGN")
        status = value.get("status")
        request = value.get("request")
        fills = value.get("fills")
        if (not isinstance(request, dict) or not isinstance(fills, list)
                or len(fills) > 1000 or not isinstance(status, str)):
            raise ValueError("INVALID_ORDER_SHAPE")
        if campaign not in records:
            if campaign != "legacy-paper-campaign":
                raise ValueError("UNKNOWN_ORDER_CAMPAIGN")
            legacy_count += 1
            continue
        row = records[campaign]
        row["orders"] += 1
        row["accepted_orders"] += int(status == "ACCEPTED")
        row["accepted_stops"] += int(status == "ACCEPTED"
                                     and request.get("side") == "SELL"
                                     and request.get("order_type") == "STOP")
        row["accepted_limits"] += int(status == "ACCEPTED"
                                      and request.get("order_type") == "LIMIT")
        row["filled_orders"] += int(status == "FILLED")
        row["orders_with_fills"] += int(bool(fills))
    summaries = []
    for cid, row in records.items():
        summaries.append({"role": "ACTIVE" if cid == active_id else "HISTORICAL",
                          **row})
    summaries.sort(key=lambda x: (x["role"] != "ACTIVE", x["status"]))
    return {
        "scope": "ATLAS_PAPER_CAMPAIGN_BOUNDARY_AUDIT_V1",
        "source_orders": len(orders),
        "campaign_summaries": summaries,
        "legacy_unassigned_order_count": legacy_count,
        "active_campaign_consistent": True,
        "orders_submitted": 0, "network_requests": 0,
        "runtime_modified": False,
        "historical_accepted_orders_are_active_proof": False,
        "protective_exits_verified": False,
        "limitations": [
            "Campaign role is metadata, not proof of broker positions or stop coverage",
            "Historical ACCEPTED orders are retained evidence, not proof of active order routing",
            "Events, broker reconciliation, and individual stop states remain unverified",
            "No order, campaign or ledger mutation was performed",
        ],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.output.exists():
        parser.error("OUTPUT_MUST_NOT_EXIST")
    result = audit(args.ledger)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, indent=2)
    print("SOURCE_ORDERS=" + str(result["source_orders"]))
    for c in result["campaign_summaries"]:
        print("CAMPAIGN_ROLE=" + c["role"] + " STATUS=" + c["status"] +
              " ORDERS=" + str(c["orders"]) +
              " ACCEPTED=" + str(c["accepted_orders"]) +
              " ACCEPTED_STOPS=" + str(c["accepted_stops"]))
    print("REPORT=" + str(args.output))


if __name__ == "__main__":
    main()

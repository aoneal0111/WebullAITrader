"""Read-only rejection lineage for a cleanly closed local PAPER simulator.

Group recorded negative acknowledgments by explicit lifecycle identity, never
infer a rejection reason from a neighboring order or timestamp. No runtime,
broker, credentials, strategy configuration, or worker changes.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from time import monotonic

from tools.atlas_pr163_scalper_fill_audit import audit, _stamp

MAX_CAPTURE_BYTES = 2 * 1024**3
MAX_CAPTURE_ROWS = 1_000_000
MAX_PAYLOAD_BYTES = 2 * 1024**2
MAX_EXAMPLES = 64


def _identity(symbol, lifecycle):
    if (isinstance(symbol, str) and 0 < len(symbol) <= 128
            and isinstance(lifecycle, str) and 0 < len(lifecycle) <= 1024
            and not lifecycle.startswith("UNATTRIBUTED:")):
        return symbol, lifecycle
    return None


def _boundary(p):
    fields = ("authority", "result", "order_constructed", "submission_attempted", "placement_decision")
    if any(key not in p for key in fields):
        return "BOUNDARY_FIELDS_UNRECORDED"
    if (p["authority"] == "OBSERVATION_ONLY" and p["result"] == "REFUSED"
            and p["order_constructed"] is True and p["submission_attempted"] is True
            and p["placement_decision"] == "ORDER_REJECTED"):
        return "NEGATIVE_ACKNOWLEDGMENT_RECORDED"
    return "BOUNDARY_FIELDS_INCONSISTENT"


def review(root: Path):
    root = Path(root).resolve(strict=True)
    ledger_path = root / "db" / "paper-execution.sqlite3"
    for name in (ledger_path, Path(str(ledger_path) + "-wal"),
                 Path(str(ledger_path) + "-shm")):
        if name.resolve() != name:
            raise ValueError("LINKED_LEDGER_PATH")
    ledger = audit(root)  # Requires closed, clean, isolated PAPER evidence.
    path = root / "db" / "forward-capture.sqlite3"
    if not path.is_file():
        return dict(scope="CLOSED_LOCAL_PAPER_REJECTION_LINEAGE_V1",
                    status="CAPTURE_UNAVAILABLE", execution_authorized=False,
                    policy_changes_applied=False)
    for name in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        if name.resolve() != name:
            raise ValueError("LINKED_CAPTURE_PATH")
    if path.stat().st_size > MAX_CAPTURE_BYTES:
        raise ValueError("CAPTURE_SIZE_BOUND")
    durable = ledger["durable_gateway_rejections"]
    # Only complete, valid event evidence permits a negative identity lookup.
    complete = (durable["status"] == "RECORDED_DURABLE_EVENTS"
                and durable["count"] == len(durable["samples"]))
    durable_keys = defaultdict(set)
    for row in durable["samples"]:
        key = _identity(row["symbol"], row.get("lifecycle_id"))
        if key and row["side"] == "BUY":
            durable_keys[key].add(row["client_order_id"])
    orders = defaultdict(list)
    for cycle in ledger["timelines"]:
        for order in cycle["orders"]:
            key = _identity(order["symbol"], cycle["lifecycle_id"])
            if key and order["side"] == "BUY":
                orders[key].append(order)

    reasons, boundary, symbols = Counter(), Counter(), Counter()
    groups = {}
    invalid = missing_identity = total = scanned = 0
    started = monotonic()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.25)) as db:
        db.set_progress_handler(lambda: int(monotonic() - started > 30), 1000)
        db.execute("PRAGMA query_only=ON")
        for symbol, timestamp, raw in db.execute(
                "SELECT symbol,timestamp,payload_json FROM capture_records "
                "WHERE record_type='EXECUTION_GATE_DECISION'"):
            scanned += 1
            if scanned > MAX_CAPTURE_ROWS or monotonic() - started > 30:
                raise ValueError("CAPTURE_SCAN_BOUND")
            try:
                if not isinstance(raw, str) or len(raw) > MAX_PAYLOAD_BYTES:
                    raise ValueError("CAPTURE_PAYLOAD_BOUND")
                p = json.loads(raw)
                if not isinstance(p, dict):
                    raise ValueError("CAPTURE_PAYLOAD_INVALID")
            except (ValueError, TypeError):
                invalid += 1
                continue
            if p.get("final_reason") != "ORDER_REJECTED":
                continue
            total += 1
            status = _boundary(p)
            boundary[status] += 1
            key = _identity(symbol, p.get("lifecycle"))
            try:
                at = _stamp(timestamp)
            except (ValueError, TypeError):
                invalid += 1
                continue
            if key is None:
                missing_identity += 1
                continue
            symbols[symbol] += 1
            if key not in groups:
                groups[key] = dict(first=at, last=at, count=0, boundary=Counter())
            item = groups[key]
            item["first"] = min(item["first"], at)
            item["last"] = max(item["last"], at)
            item["count"] += 1
            item["boundary"][status] += 1

    examples = []
    for key, item in sorted(groups.items()):
        matched = durable_keys.get(key, set())
        if matched:
            status = "SAME_LIFECYCLE_DURABLE_REJECTION_RECORDED"
        elif complete:
            status = "NO_SAME_LIFECYCLE_DURABLE_REJECTION_RECORDED"
        else:
            status = "DURABLE_REJECTION_EVIDENCE_INCOMPLETE"
        reasons[status] += 1
        if len(examples) < MAX_EXAMPLES:
            examples.append(dict(symbol=key[0], lifecycle_id=key[1],
                observation_count=item["count"], first=item["first"].isoformat(),
                last=item["last"].isoformat(), boundary=dict(item["boundary"]),
                matching_durable_rejection_order_ids=len(matched),
                durable_buy_order_count=len(orders.get(key, ())),
                durable_buy_order_statuses=dict(Counter(
                    o["status"] for o in orders.get(key, ()))),
                status=status))
    return dict(scope="CLOSED_LOCAL_PAPER_REJECTION_LINEAGE_V1",
                status="PARTIAL_CAPTURE_INVALID" if invalid else "RECORDED_CAPTURE",
                capture_rows_scanned=scanned, invalid_capture_rows=invalid,
                rejection_observations=total, boundary_statuses=dict(boundary),
                observations_missing_identity=missing_identity,
                distinct_recorded_lifecycles=len(groups),
                observations_by_valid_symbol=dict(symbols),
                lifecycle_evidence_statuses=dict(reasons),
                durable_gateway_event_count=durable["count"],
                durable_gateway_evidence_complete=complete,
                lifecycle_examples=examples, omitted_lifecycles=len(groups)-len(examples),
                execution_authorized=False, policy_changes_applied=False,
                note="A lifecycle can contain several attempts. Exact lifecycle identity is context "
                     "only, not a client-order ID or proof of a particular rejection cause. "
                     "Absent events or incomplete records do not establish a lost order or permission to retry.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(review(args.root), indent=2))
        return 0
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError, sqlite3.Error):
        print("REJECTION_LINEAGE_UNVERIFIED")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

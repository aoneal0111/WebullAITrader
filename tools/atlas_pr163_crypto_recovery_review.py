"""Reconcile saved crypto PAPER order and trade rows without contacting workers.

This is storage evidence only: no current marks, active protection, recovery
authority, parameter selection, broker requests, or worker lifecycle changes.
"""
from collections import defaultdict
from decimal import Decimal as D
from pathlib import Path
import argparse
import json

from tools.atlas_pr163_crypto_review import _load, _wallets, _trades
from tools.atlas_pr163_replay_readiness import _number, _timestamp

ZERO = D(0)
TERMINAL = {"closed", "canceled", "cancelled", "expired", "rejected"}


class _EvidenceError(ValueError):
    """Fixed non-sensitive status code."""


def _wallet(engine):
    result = dict(label=engine.get("label"), status="UNVERIFIED",
                  stored_inventory_reconciled=False, complete_order_coverage=False,
                  open_positions=[], recovery_authorized=False)
    if (engine.get("live_trading_enabled") is not False or engine.get("read_error")
            or engine.get("ledger_present") is not True):
        result["status"] = "PAPER_LEDGER_UNVERIFIED"
        return result
    if (engine.get("container_running") is not False
            or engine.get("process_liveness_verified") is not True):
        result["status"] = "STOPPED_WORKER_NOT_CONFIRMED"
        return result
    try:
        closed = _trades(engine)
        holdings, recent, working = (engine[k] for k in ("holdings", "recent_orders", "orders"))
        if (closed is None or not all(isinstance(v, list) for v in (holdings,recent,working))
                or max(len(holdings),len(recent),len(working)) > 10000
                or type(engine.get("open_positions")) is not int
                or len(holdings) != engine["open_positions"]):
            raise _EvidenceError("TRADE_HISTORY_INCOMPLETE")
        if type(engine.get("working_orders")) is not int or len(working) != engine["working_orders"]:
            raise _EvidenceError("WORKING_ORDER_HISTORY_UNVERIFIED")
        if working:
            raise _EvidenceError("WORKING_ORDERS_REQUIRE_SEPARATE_RECONCILIATION")
        total = engine.get("terminal_orders")
        coverage = engine.get("recent_orders_complete")
        if total is not None:
            if (type(total) is not int or total < 0 or total != len(recent)
                    or coverage is not True):
                raise _EvidenceError("TERMINAL_ORDER_HISTORY_INCOMPLETE")
            if (type(engine.get("native_order_rows")) is not int
                    or engine["native_order_rows"] != total + len(working)
                    or type(engine.get("native_trade_rows")) is not int
                    or engine["native_trade_rows"] != len(holdings) + len(closed)):
                raise _EvidenceError("UNCLASSIFIED_OR_INCOMPLETE_NATIVE_ROWS")
        elif coverage is not None:
            raise _EvidenceError("TERMINAL_ORDER_COUNT_UNVERIFIED")
        result["complete_order_coverage"] = total is not None
        trades = {}
        for is_open, group in ((False, (row for row,_ in closed.values())), (True, holdings)):
            for row in group:
                identity = row["id"]
                if type(identity) is not int or identity in trades or not isinstance(row["pair"], str):
                    raise _EvidenceError("TRADE_IDENTITY_CONFLICT")
                reported = _number(row["amount"])
                if reported <= ZERO:
                    raise _EvidenceError("INVALID_TRADE_QUANTITY")
                trades[identity] = (row,is_open,reported if is_open else ZERO)
        fills = defaultdict(list)
        associated = set()
        order_ids = set()
        for row in recent:
            oid,tid = row["order_id"],row["ft_trade_id"]
            if not isinstance(oid,str) or not oid or oid in order_ids:
                raise _EvidenceError("ORDER_IDENTITY_CONFLICT")
            order_ids.add(oid)
            if type(tid) is not int or tid not in trades:
                raise _EvidenceError("ORDER_TRADE_IDENTITY_MISSING")
            if row["symbol"] != trades[tid][0]["pair"] or row["ft_order_side"] not in {"buy","sell"}:
                raise _EvidenceError("ORDER_TRADE_SYMBOL_OR_SIDE_CONFLICT")
            status = row["status"]
            if status not in TERMINAL:
                raise _EvidenceError("TERMINAL_ORDER_STATUS_UNVERIFIED")
            qty, filled, remaining = (_number(row[k]) for k in ("amount","filled","remaining"))
            if qty <= ZERO or min(filled,remaining) < ZERO or filled+remaining != qty:
                raise _EvidenceError("ORDER_QUANTITY_MISMATCH")
            associated.add(tid)
            if filled > ZERO:
                at = _timestamp(row["order_filled_date"])
                fills[tid].append((at,row["ft_order_side"],filled))
        if associated != set(trades):
            raise _EvidenceError("TRADE_ORDER_HISTORY_MISSING")
        for tid,(trade,is_open,expected) in trades.items():
            if not fills[tid]:
                raise _EvidenceError("TRADE_WITHOUT_RECORDED_FILL")
            times = defaultdict(list)
            for at,side,qty in fills[tid]:
                times[at].append((side,qty))
            if len({at.tzinfo is None for at in times}) > 1:
                raise _EvidenceError("INCOMPATIBLE_FILL_CLOCKS")
            balance = ZERO
            for at,group in sorted(times.items()):
                sides = {side for side,_ in group}
                if len(sides) != 1:
                    raise _EvidenceError("AMBIGUOUS_MIXED_SIDE_FILL_TIME")
                sign = 1 if next(iter(sides)) == "buy" else -1
                balance += sign * sum((qty for _,qty in group),ZERO)
                if balance < ZERO:
                    raise _EvidenceError("NEGATIVE_RECORDED_INVENTORY")
            if balance != expected:
                raise _EvidenceError("RECORDED_INVENTORY_MISMATCH")
            if is_open:
                result["open_positions"].append(dict(pair=trade["pair"],
                    recorded_quantity=str(expected), reconciled_fill_quantity=str(balance),
                    active_exit_management_verified=False))
        result.update(status=("STORED_INVENTORY_RECONCILED" if total is not None
                              else "VISIBLE_HISTORY_MATCH_TOTAL_ORDER_COVERAGE_UNVERIFIED"),
                      stored_inventory_reconciled=total is not None,
                      visible_rows_reconciled=True, closed_lifecycles=len(closed),
                      open_lifecycles=len(holdings), terminal_orders_seen=len(recent),
                      working_orders_seen=0)
    except (KeyError,TypeError,AttributeError,ValueError,ArithmeticError) as exc:
        # Fixed diagnostic names only, never raw ledger values or locations.
        reason = str(exc) if isinstance(exc, _EvidenceError) else "LEDGER_EVIDENCE_INVALID"
        result.update(status=reason, stored_inventory_reconciled=False, open_positions=[])
    return result


def review(snapshot):
    wallets = _wallets(snapshot)
    if len(wallets) > 32:
        raise ValueError("WALLET_BOUND")
    return dict(scope="OFFLINE_CRYPTO_STORED_INVENTORY_RECONCILIATION_V1",
                wallets=[_wallet(engine) for engine in wallets.values()],
                execution_authorized=False, worker_changes_authorized=False,
                recovery_authorized=False,
                note="Exact recorded quantities, not fee-adjusted hypothetical fills. "
                     "A successful stored inventory join does not establish current marks, "
                     "working exits, effective filesystem permissions or safe restart.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--current",required=True,type=Path)
    args=parser.parse_args()
    try:
        print(json.dumps(review(_load(args.current)),indent=2))
        return 0
    except (OSError,KeyError,TypeError,ValueError,ArithmeticError):
        print("CRYPTO_RECOVERY_REVIEW_UNVERIFIED")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

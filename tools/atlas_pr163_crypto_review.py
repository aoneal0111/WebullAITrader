"""Review saved read-only crypto PAPER monitor snapshots without contacting workers."""
from collections import Counter, defaultdict
from decimal import Decimal as D
from pathlib import Path
import argparse
import json
from tools.atlas_pr163_scalper_fill_audit import _stamp

MAX_BYTES = 32 * 1024**2


def _load(path):
    path = Path(path)
    if not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise ValueError("CRYPTO_REPORT_BOUND")
    return json.loads(path.read_text(encoding="utf-8-sig"), parse_float=D)


def _wallets(report):
    if (report["scope"] != "READ_ONLY_CRYPTO_MONITOR_V1"
            or report["independent_wallets"] is not True
            or report["orders_sent"] != 0 or report["provider_requests"] != 0):
        raise ValueError("READ_ONLY_REPORT_REQUIRED")
    _stamp(report["checked_at"])
    result = {}
    for engine in report["engines"]:
        if engine["id"] in result:
            raise ValueError("DUPLICATE_WALLET")
        result[engine["id"]] = engine
    return result


def _recent_trades(engine):
    """Validate bounded rows independently from completeness of the ledger."""
    if engine.get("live_trading_enabled") is not False:
        return None
    closed = engine.get("closed")
    total_count = engine.get("closed_trades")
    if not isinstance(closed,list) or type(total_count) is not int or total_count < len(closed):
        return None
    result = {}
    for trade in closed:
        try:
            value = D(str(trade["close_profit_abs"]))
            identity = trade["id"]
            if (type(identity) not in (int,str) or not value.is_finite() or identity in result
                    or not trade.get("close_date") or not trade.get("pair")):
                return None
            result[identity] = (trade,value)
        except (KeyError,TypeError,ValueError,ArithmeticError):
            return None
    return result


def _trades(engine):
    result = _recent_trades(engine)
    if result is None or len(result) != engine.get("closed_trades"):
        return None
    total = sum((entry[1] for entry in result.values()),D(0))
    try:
        ledger_total = D(str(engine["closed_lifecycle_net_usd"]))
        if not ledger_total.is_finite() or abs(total-ledger_total)>D(".000001"):
            return None
    except (KeyError,TypeError,ValueError,ArithmeticError):
        return None
    return result


def _identity(trade):
    row, value = trade
    return row["pair"], row["close_date"], row.get("exit_reason"), value


def _recent_overlap(current, previous):
    new, old = _recent_trades(current), _recent_trades(previous)
    if new is None or old is None:
        return None
    overlapping = new.keys() & old.keys()
    conflicts = sum(_identity(new[k]) != _identity(old[k]) for k in overlapping)
    return dict(scope="BOUNDED_VISIBLE_HISTORY_NOT_FULL_LEDGER_DELTA",
                current_visible_count=len(new), previous_visible_count=len(old),
                shared_ids=len(overlapping), conflicting_shared_ids=conflicts,
                only_in_current_visible_window=len(new.keys()-old.keys()),
                only_in_previous_visible_window=len(old.keys()-new.keys()),
                note="Window membership alone does not prove that a trade is newly closed or removed.")


def _aggregate(engine):
    """The monitor emits bounded recent trades plus full-ledger reason totals."""
    if engine.get("live_trading_enabled") is not False:
        return None
    try:
        count = engine["closed_trades"]
        net = D(str(engine["closed_lifecycle_net_usd"]))
        if type(count) is not int or count < 0 or not net.is_finite():
            return None
        reasons = {}
        for row in engine["closed_exit_reasons"]:
            n, pnl = row["count"], D(str(row["net_usd"]))
            if type(n) is not int or n < 0 or not pnl.is_finite() or row["reason"] in reasons:
                return None
            reasons[row["reason"]] = (n,pnl)
        if sum(v[0] for v in reasons.values()) != count or abs(
                sum((v[1] for v in reasons.values()),D(0))-net)>D(".000001"):
            return None
        return count,net,reasons
    except (KeyError,ValueError,TypeError,ArithmeticError):
        return None


def review(current, previous=None):
    wallets = _wallets(current)
    prior = _wallets(previous) if previous is not None else {}
    if previous is not None and not _stamp(previous["checked_at"])<_stamp(current["checked_at"]):
        raise ValueError("SNAPSHOTS_NOT_CHRONOLOGICAL")
    reports = []
    statuses = Counter()
    for identity, e in wallets.items():
        if e.get("live_trading_enabled") is not False:
            status = "PAPER_SCOPE_UNVERIFIED"
        elif e.get("process_liveness_verified") is not True:
            status = "PROCESS_UNVERIFIED"
        elif e.get("container_running") is False:
            status = "STOPPED_WITH_CAPTURE_ERROR" if e.get("capture_error") else "STOPPED"
        elif e.get("container_running") is True:
            status = "RUNNING_RECENT_CHECKPOINT" if e.get("health")=="RECENT_CHECKPOINT" else "RUNNING_CHECKPOINT_UNVERIFIED"
        else:
            status = "PROCESS_UNVERIFIED"
        statuses[status] += 1
        closed = _trades(e)
        recent = _recent_trades(e)
        overlap = None
        reasons = defaultdict(list)
        if closed is not None:
            for trade,value in closed.values():
                reasons[str(trade.get("exit_reason"))].append(value)
        breakdown = {k:dict(closed=len(v),wins=sum(x>0 for x in v),losses=sum(x<0 for x in v),
            net_usd=str(sum(v,D(0))),gross_wins_usd=str(sum((x for x in v if x>0),D(0))),
            gross_losses_usd=str(-sum((x for x in v if x<0),D(0))))
            for k,v in sorted(reasons.items())}
        aggregate = _aggregate(e)
        delta = None
        aggregate_delta = None
        old = prior.get(identity)
        if old is not None and old.get("strategy")==e.get("strategy"):
            overlap = _recent_overlap(e, old)
            old_aggregate = _aggregate(old)
            if aggregate is not None and old_aggregate is not None and aggregate[0]>=old_aggregate[0]:
                aggregate_delta = dict(scope="REPORTED_AGGREGATE_DIFFERENCE_NOT_ID_RECONCILIATION",
                    closed_count_difference=aggregate[0]-old_aggregate[0],
                    net_usd_difference=str(aggregate[1]-old_aggregate[1]))
            old_trades = _trades(old)
            if closed is not None and old_trades is not None and old_trades.keys()<=closed.keys():
                # Stable historical IDs must retain the same trade identity and net.
                if all(_identity(closed[k]) == _identity(v) for k,v in old_trades.items()):
                    added=[(t,p) for k,(t,p) in closed.items() if k not in old_trades]
                    delta=dict(newly_observed_closed_trades=len(added),
                        net_usd=str(sum((p for _,p in added),D(0))),
                        trades=[dict(pair=t["pair"],close_date=t["close_date"],net_usd=str(p),
                                     exit_reason=t.get("exit_reason")) for t,p in added])
        reports.append(dict(label=e.get("label"),strategy=e.get("strategy"),status=status,
            capture_error=e.get("capture_error"),checkpoint_age_seconds=e.get("checkpoint_age_seconds"),
            worker_evidence=dict(ledger_present=e.get("ledger_present"), writer_alive=e.get("writer_alive"),
                evidence_complete=e.get("evidence_complete"),capacity_reached=e.get("capacity_reached"),
                container_state=e.get("container_state")),
            visible_history=dict(visible_count=None if recent is None else len(recent),
                reported_count=e.get("closed_trades"),missing_count=None if recent is None else e["closed_trades"]-len(recent),
                overlap=overlap),
            pause_new_entries=e.get("pause_new_entries"),fresh_ready_pairs=e.get("fresh_ready_pairs"),
            source_states=e.get("source_states"),open_positions=e.get("open_positions"),
            closed_trade_evidence="RECONCILED_RECORDED_NET" if closed is not None else "UNVERIFIED_OR_INCOMPLETE",
            exit_reason_breakdown=breakdown if closed is not None else None,
            reported_closed_aggregate=None if aggregate is None else dict(closed=aggregate[0],
                net_usd=str(aggregate[1]), exit_reasons={k:dict(count=v[0],net_usd=str(v[1]))
                    for k,v in sorted(aggregate[2].items())}),
            reported_aggregate_delta=aggregate_delta, snapshot_delta=delta))
    return dict(scope="OFFLINE_CRYPTO_MONITOR_COMPARISON_V1",checked_at=current["checked_at"],
        previous_checked_at=previous["checked_at"] if previous else None,
        worker_statuses=dict(statuses),wallets=reports,execution_authorized=False,policy_changes_applied=False,
        note="Snapshot health is not strategy performance. Historical capture errors do not prove a present permission defect. "
             "Missing/truncated history is not zero P/L; snapshots are independent wallets and exclude unrealized P/L. "
             "No worker or provider request was made.")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--current",required=True,type=Path)
    parser.add_argument("--previous",type=Path)
    args=parser.parse_args()
    try:
        print(json.dumps(review(_load(args.current),_load(args.previous) if args.previous else None),
                         indent=2,default=str))
        return 0
    except (OSError,ValueError,TypeError,KeyError,ArithmeticError):
        print("CRYPTO_REVIEW_UNVERIFIED")
        return 1


if __name__=="__main__":
    raise SystemExit(main())

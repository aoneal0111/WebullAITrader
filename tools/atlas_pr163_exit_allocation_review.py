"""Recorded fill allocation and runner evidence; never an exit controller."""
from collections import Counter, defaultdict
from decimal import Decimal as D
from tools.atlas_pr163_scalper_fill_audit import _stamp


def review_allocations(timing, rows):
    verified = {r["lifecycle_id"] for r in rows if r["status"] == "CLOSED"
                and r["inventory_replay"]["status"] == "VERIFIED_CLOSED_INVENTORY"}
    result = []
    for cycle in timing["timelines"]:
        if cycle["lifecycle_id"] not in verified:
            continue
        groups = defaultdict(list)
        for order in cycle["orders"]:
            for f in order["fills"]:
                groups[_stamp(f["time"])].append((order["side"], str(order["reason"]),
                                                 D(f["quantity"]), D(f["price"])))
        bought = sum((q for g in groups.values() for side,_,q,_ in g if side=="BUY"),D(0))
        remaining = D(0)
        reasons = defaultdict(lambda: D(0))
        boundaries = []
        for time, group in sorted(groups.items()):
            side = group[0][0]  # verified non-ambiguous inventory replay
            qty = sum((q for _,_,q,_ in group),D(0))
            pre = remaining
            remaining += qty if side=="BUY" else -qty
            if side=="SELL":
                at_reason = Counter()
                for _,reason,q,_ in group:
                    reasons[reason] += q
                    at_reason[reason] += q
                boundaries.append(dict(timestamp=time.isoformat(), before=str(pre),
                    after=str(remaining), allocated_by_reason={k:str(v) for k,v in sorted(at_reason.items())},
                    quantity=str(qty), vwap=str(sum((q*p for _,_,q,p in group),D(0))/qty)))
        stop = next((b for b in boundaries if "STOP" in b["allocated_by_reason"]),None)
        first_target_index = next((i for i,b in enumerate(boundaries)
                                  if "FIRST_TARGET" in b["allocated_by_reason"]), None)
        first_target = None if first_target_index is None else boundaries[first_target_index]
        subsequent_reasons = defaultdict(lambda: D(0))
        if first_target is not None:
            for b in boundaries[first_target_index+1:]:
                for reason, qty in b["allocated_by_reason"].items():
                    subsequent_reasons[reason] += D(qty)
        result.append(dict(symbol=cycle["symbol"],lifecycle_id=cycle["lifecycle_id"],
            bought_quantity=str(bought), allocated_by_reason={k:str(v) for k,v in sorted(reasons.items())},
            target_and_harvest_both_filled=any(k.endswith("TARGET") for k in reasons)
                and any(k.startswith("PROFIT_HARVEST") for k in reasons),
            pre_first_stop_quantity=stop["before"] if stop else None,
            pre_first_stop_fraction_of_total_bought=str(D(stop["before"])/bought) if stop and bought else None,
            final_quantity=str(remaining), sell_boundaries=boundaries,
            first_target_boundary=dict(recorded_remaining=first_target["after"],
                same_timestamp_exit_reasons=first_target["allocated_by_reason"],
                subsequent_sell_quantity_by_reason={k:str(v) for k,v in sorted(subsequent_reasons.items())})
                if first_target is not None else None))
    return dict(scope="ACTUAL_CLOSED_SIMULATOR_EXIT_ALLOCATION_V1",lifecycles=result,
                target_and_harvest_both_filled=sum(r["target_and_harvest_both_filled"] for r in result),
                execution_authorized=False,policy_changes_applied=False,
                note="Actual fill allocations only. Small runner size or concurrent reasons "
                     "do not establish a duplicate exit, desired policy or execution defect.")

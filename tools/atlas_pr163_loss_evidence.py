"""Descriptive loss evidence for verified closed local simulator lifecycles.

Does not infer an executable counterfactual, optimize parameters, authorize
orders, or change a strategy.
"""
from collections import Counter
from decimal import Decimal


def _number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
        return result if result.is_finite() and abs(result.adjusted()) <= 24 else None
    except (ValueError, TypeError, ArithmeticError):
        return None


def _text(value):
    return None if value is None else str(value)


def summarize(rows):
    outcomes = Counter()
    flags = Counter()
    losses = []
    total_loss = Decimal(0)
    positive_slippage = Decimal(0)
    for row in rows:
        inventory = row.get("inventory_replay") or {}
        if row.get("status") != "CLOSED" or inventory.get("status") != "VERIFIED_CLOSED_INVENTORY":
            outcomes["unverified_or_open"] += 1
            continue
        net = _number(row.get("net_pnl"))
        if net is None:
            outcomes["verified_without_net"] += 1
            continue
        if net >= 0:
            outcomes["wins" if net > 0 else "flat"] += 1
            continue
        outcomes["losses"] += 1
        total_loss -= net
        stop = row.get("stop_liquidation") or {}
        count = stop.get("stop_fill_count")
        # Unknown or zero stop-fill counts cannot establish zero slippage.
        slippage = _number(stop.get("recorded_stop_slippage_usd")) if type(count) is int and count > 0 else None
        elapsed = _number(stop.get("first_stop_fill_to_last_stop_fill_ms")) if type(count) is int and count > 0 else None
        remaining = _number(stop.get("recorded_net_quantity_after_first_stop_timestamp"))
        timing = row.get("timing_review") or {}
        above = timing.get("observed_holding_bid_above_entry")
        above = above if type(above) is bool else None
        observed = []
        if slippage is None:
            observed.append("STOP_SLIPPAGE_UNAVAILABLE")
        elif slippage > 0:
            observed.append("ADVERSE_STOP_SLIPPAGE_RECORDED")
            positive_slippage += slippage
        elif slippage == 0:
            observed.append("ZERO_STOP_SLIPPAGE_RECORDED")
        else:
            observed.append("FAVORABLE_STOP_SLIPPAGE_RECORDED")
        if elapsed is not None and elapsed > 0:
            observed.append("STOP_FILLS_SPAN_MULTIPLE_TIMESTAMPS")
        if above is False:
            observed.append("NO_OBSERVED_HOLDING_BID_ABOVE_ENTRY")
        elif above is None:
            observed.append("HOLDING_QUOTE_EVIDENCE_UNAVAILABLE")
        else:
            observed.append("OBSERVED_HOLDING_BID_ABOVE_ENTRY")
        flags.update(observed)
        risks = []
        for item in row.get("entry_risk_evidence") or ():
            # Report the recorded request evidence individually. Replacements
            # can share exposure; summing their risk would overstate risk.
            risks.append(dict(order_id=item.get("order_id"),
                requested_quantity=_text(_number(item.get("quantity"))),
                filled_quantity=_text(_number(item.get("filled_quantity"))),
                structural_stop_price=_text(_number(item.get("structural_stop_price"))),
                recorded_request_risk_dollars=_text(_number(item.get("recorded_risk_dollars")))))
        losses.append(dict(symbol=row.get("symbol"),lifecycle_id=row.get("lifecycle_id"),
            strategy=row.get("strategy"),family=row.get("strategy_family"),
            net_pnl=str(net),recorded_commissions=_text(_number(row.get("recorded_commissions"))),
            observed_holding_bid_above_entry=above,stop_fill_count=count if type(count) is int else None,
            recorded_stop_slippage_usd=_text(slippage),
            stop_first_to_last_fill_ms=_text(elapsed),
            quantity_after_first_stop=_text(remaining),
            recorded_entry_requests=risks,evidence_flags=observed))
    return dict(scope="VERIFIED_CLOSED_LOCAL_SIMULATOR_LOSS_EVIDENCE_V1",
        outcomes={key:outcomes[key] for key in ("wins","losses","flat","unverified_or_open","verified_without_net")},
        recorded_net_losses_usd=str(total_loss),
        positive_recorded_stop_slippage_on_losses_usd=str(positive_slippage),
        flags=dict(flags),losing_lifecycles=losses,execution_authorized=False,policy_changes_applied=False,
        limitations=["Overlapping evidence flags describe recorded observations, not proven causes.",
            "Positive stop slippage is a sum over recorded losing lifecycles, not a recoverable-profit estimate.",
            "Missing stop evidence is not zero stop slippage; absent favorable quotes do not establish what an order could have filled.",
            "Recorded request risk is not an aggregate risk limit; no parameters are selected or changed."])

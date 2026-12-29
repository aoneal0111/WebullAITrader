"""Closed-session research references for loss reduction, not order proposals.

Freeze the earliest eligible sample in each verified inventory interval.
No change to production trailing eligibility or to any stop.
"""
from collections import Counter
from decimal import Decimal as D
from datetime import timedelta
from tools.atlas_pr163_scalper_fill_audit import _stamp

MAX_AGE = timedelta(seconds=2)
POLICY = "DEFENSIVE_PRICE_REFERENCE_REVIEW_V1"


def _price(value):
    if isinstance(value, bool):
        raise ValueError("boolean price")
    price = D(str(value))
    if not price.is_finite() or price <= 0:
        raise ValueError("invalid price")
    return price


def consider(interval, snapshot, at):
    """Caller has verified lifecycle, quantity and moving-average entry."""
    if (snapshot.get("policy") != "POSITION_STRATEGY_OBSERVATION_V1"
            or snapshot.get("authority") != "OBSERVATION_ONLY"
            or snapshot.get("quote_fresh") is not True
            or snapshot.get("original_invalidation_observed") is not False):
        return
    try:
        bid, ask, entry, existing = (_price(snapshot[k]) for k in
            ("bid", "ask", "average_entry", "existing_stop"))
        if not existing < bid <= ask:
            return
        finding = snapshot.get("finding")
        refs = {}
        if finding == "NO_CURRENT_CONTINUATION_EVIDENCE":
            refs["NO_CONTINUATION"] = dict(reference=str(bid), family=None)
        elif finding == "TIGHTER_STRUCTURE_OBSERVED":
            items = snapshot.get("current_structures")
            if not isinstance(items, (list, tuple)) or len(items) > 64:
                return
            for item in items:
                if (item.get("state") not in {"DETECTED", "STRENGTHENING"}
                        or item.get("bid_confirmed") is not True
                        or item.get("tighter_structure_observed") is not True):
                    continue
                stop, trigger = _price(item["structural_stop"]), _price(item["trigger"])
                family = item.get("strategy")
                episode = item.get("episode")
                if (not isinstance(family, str) or not family or not isinstance(episode, str)
                        or not episode or not existing < stop < entry
                        or not stop < trigger <= bid or bid-stop < max(D(".01"), ask-bid)):
                    continue
                # Compare all simultaneous eligible families; no hindsight selection.
                key = "TIGHTER_BELOW_ENTRY:" + family
                ref = dict(reference=str(stop), family=family, episode=episode)
                prior = refs.get(key)
                if prior is None or (stop, episode) > (D(prior["reference"]), prior["episode"]):
                    refs[key] = ref
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
        return
    for key, ref in refs.items():
        ref.update(cutoff=at.isoformat(), observed_bid=str(bid), observed_ask=str(ask),
                   existing_stop=str(existing), average_entry=str(entry))
        replays = interval.setdefault("defensive_reference_replays", {})
        prior = replays.get(key)
        if prior is None or at < _stamp(prior["reference"]["cutoff"]):
            replays[key] = dict(reference=ref, proposal_conflict=False,
                                first_mark=None, first_mark_conflict=False, valid_quotes=0)
        elif at == _stamp(prior["reference"]["cutoff"]) and ref != prior["reference"]:
            prior["proposal_conflict"] = True


def observe(interval, at, bid, ask, receipt):
    try:
        received = _stamp(receipt)
        if not at <= received < _stamp(interval["end"]) or received-at > MAX_AGE:
            return
    except (ValueError, TypeError, ArithmeticError):
        return
    for key, replay in interval.get("defensive_reference_replays", {}).items():
        ref = replay["reference"]
        if replay["proposal_conflict"] or not _stamp(ref["cutoff"]) < at:
            continue
        replay["valid_quotes"] += 1
        mark = replay["first_mark"]
        # For loss-of-continuation review use first subsequent fresh quote;
        # for tighter structure use first subsequent crossing, not a fill.
        crossing = key == "NO_CONTINUATION" or bid <= D(ref["reference"])
        if mark and received == _stamp(mark["received_timestamp"]):
            if (at, bid, ask) != (_stamp(mark["source_timestamp"]), D(mark["bid"]), D(mark["ask"])):
                replay["first_mark_conflict"] = True
        elif crossing and (mark is None or received < _stamp(mark["received_timestamp"])):
            replay["first_mark"] = dict(source_timestamp=at.isoformat(),
                received_timestamp=received.isoformat(), bid=str(bid), ask=str(ask))
            replay["first_mark_conflict"] = False


def finish(interval):
    for replay in interval.get("defensive_reference_replays", {}).values():
        mark = replay["first_mark"]
        status = ("AMBIGUOUS_PROPOSAL" if replay["proposal_conflict"] else
                  "NO_VALID_SUBSEQUENT_QUOTES" if not replay["valid_quotes"] else
                  "NO_OBSERVED_MARK" if mark is None else
                  "AMBIGUOUS_MARK" if replay["first_mark_conflict"] else
                  "NEXT_BOUNDARY_NOT_SELL" if interval["next_fill_side"] != "SELL" else
                  "OBSERVED_MARK_BEFORE_RECORDED_SELL")
        replay["status"] = status
        if status == "OBSERVED_MARK_BEFORE_RECORDED_SELL":
            delta = D(mark["bid"]) - D(interval["next_fill_vwap"])
            replay["bid_mark_minus_next_sell_vwap"] = str(delta)
            replay["seconds_before_next_sell_receipt"] = (
                _stamp(interval["end"])-_stamp(mark["received_timestamp"])).total_seconds()
            replay["comparison"] = "HIGHER_MARK" if delta > 0 else "LOWER_MARK" if delta < 0 else "EQUAL_MARK"


def summarize(rows):
    counts = Counter()
    comparisons = Counter()
    lifecycles = set()
    for row in rows:
        for interval in row["inventory_replay"]["intervals"]:
            for key, replay in interval.get("defensive_reference_replays", {}).items():
                lifecycles.add(row["lifecycle_id"])
                counts[replay["status"]] += 1
                if "comparison" in replay:
                    comparisons[replay["comparison"]] += 1
    return dict(scope=POLICY, statuses=dict(counts), comparisons=dict(comparisons), distinct_lifecycles=len(lifecycles),
                execution_authorized=False, policy_changes_applied=False,
                note="First qualifying mark by receipt, strictly subsequent source and receipt versus next actual sell; "
                     "no assumed execution, liquidity, improved P/L or recommended stop. "
                     "Absence of continuation is not structural invalidation.")

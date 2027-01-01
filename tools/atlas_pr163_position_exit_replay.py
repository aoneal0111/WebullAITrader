"""Compare frozen structural references within verified stable-inventory intervals.

Recorded quote marks and next recorded fill groups only; no simulated fills,
execution authorization, model training, or policy mutation.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from decimal import Decimal as D

from app.strategies.warrior_momentum.position_strategy_review import research_trail_references
from tools.atlas_pr163_scalper_fill_audit import _stamp
from tools import atlas_pr163_defensive_review as defensive

ZERO = D(0)


def build_inventory_replay(cycle):
    """Recover position quantity and moving-average entry strictly from fills.

    Same-side fills at one timestamp are grouped. Opposite-side fills at
    identical ledger resolution cannot establish order: do not invent one.
    Flat gaps are excluded. No later fill changes the cost basis of an earlier
    interval. The next fill group is a retrospective comparison boundary only.
    """
    def unavailable(reason):
        return dict(status=reason, intervals=[])

    groups = defaultdict(list)
    try:
        if cycle["lifecycle_id"].startswith("UNATTRIBUTED:"):
            return unavailable("UNATTRIBUTED_LIFECYCLE")
        for order in cycle["orders"]:
            if order["symbol"] != cycle["symbol"] or order["side"] not in {"BUY", "SELL"}:
                return unavailable("INCONSISTENT_ORDER_IDENTITY")
            total = ZERO
            for fill in order["fills"]:
                quantity, price = D(fill["quantity"]), D(fill["price"])
                if not quantity.is_finite() or not price.is_finite() or min(quantity, price) <= ZERO:
                    return unavailable("INVALID_FILL_GEOMETRY")
                groups[_stamp(fill["time"])].append((order["side"], quantity, price))
                total += quantity
            if total != D(order["filled_quantity"]):
                return unavailable("INCOMPLETE_FILL_EVIDENCE")
        quantity = average = ZERO
        previous = None
        intervals = []
        for at, fills in sorted(groups.items()):
            sides = {side for side, _, _ in fills}
            if len(sides) != 1:
                return unavailable("AMBIGUOUS_MIXED_SIDE_FILL_TIMESTAMP")
            side = next(iter(sides))
            size = sum((qty for _, qty, _ in fills), ZERO)
            value = sum((qty * price for _, qty, price in fills), ZERO)
            if quantity > ZERO:
                intervals.append(dict(start=previous.isoformat(), end=at.isoformat(),
                    quantity=str(quantity), average_entry=str(average),
                    next_fill_side=side, next_fill_quantity=str(size),
                    next_fill_vwap=str(value / size), quote_marks=None))
            if side == "BUY":
                average = (quantity * average + value) / (quantity + size)
                quantity += size
            else:
                quantity -= size
                if quantity < ZERO:
                    return unavailable("NEGATIVE_RECORDED_INVENTORY")
                if quantity == ZERO:
                    average = ZERO
            previous = at
        if quantity != ZERO or not intervals:
            return unavailable("INCOMPLETE_OR_UNVERIFIED_LIFECYCLE")
        return dict(status="VERIFIED_CLOSED_INVENTORY", intervals=intervals)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return unavailable("INVALID_FILL_EVIDENCE")


def _intervals(row):
    if row["status"] != "CLOSED":
        return []
    if "inventory_replay" not in row:
        # Compatibility for callers with a single reconciled entry and exit.
        # Multi-fill totals without the actual chronology remain unsupported.
        single = (row["entry_fill_count"] == row["exit_fill_count"] == 1
                  and D(row["bought_quantity"]) == D(row["sold_quantity"]) > ZERO
                  and _stamp(row["first_buy"]) < _stamp(row["last_sell"]))
        row["inventory_replay"] = dict(status="VERIFIED_SINGLE_FILL_SUMMARY" if single else
            "MISSING_FILL_CHRONOLOGY", intervals=[dict(start=row["first_buy"], end=row["last_sell"],
                quantity=row["bought_quantity"], average_entry=row["volume_weighted_entry"],
                next_fill_side="SELL", next_fill_quantity=row["sold_quantity"],
                next_fill_vwap=row["volume_weighted_exit"], quote_marks=None)] if single else [])
    return row["inventory_replay"]["intervals"]


def _interval_at(row, at):
    intervals = _intervals(row)
    i = bisect_right(intervals, at, key=lambda interval: _stamp(interval["start"])) - 1
    if i >= 0:
        interval = intervals[i]
        if _stamp(interval["start"]) < at < _stamp(interval["end"]):
            return interval
    return None


def _protection_reference_block(snapshot):
    """Classify missing reference evidence, independently of execution policy.

    The canonical reference selector determines eligibility. These are
    explanatory categories only; an unrecognized rejection stays unknown.
    """
    if (snapshot.get("policy") != "POSITION_STRATEGY_OBSERVATION_V1"
            or snapshot.get("authority") != "OBSERVATION_ONLY"):
        return "UNVERIFIED_SNAPSHOT_SCHEMA"
    if snapshot.get("quote_fresh") is not True:
        return "FRESH_QUOTE_NOT_CONFIRMED"
    if snapshot.get("original_invalidation_observed") is True:
        return "ORIGINAL_STRUCTURE_INVALIDATED"
    if snapshot.get("original_invalidation_observed") is not False:
        return "INVALIDATION_STATE_UNVERIFIED"
    finding = snapshot.get("finding")
    if finding in {"BID_AT_OR_BELOW_EXISTING_STOP",
                   "CURRENT_CONTINUATION_EVIDENCE",
                   "NO_CURRENT_CONTINUATION_EVIDENCE",
                   "FRESH_EXECUTABLE_QUOTE_UNAVAILABLE"}:
        return finding
    if finding != "TIGHTER_STRUCTURE_OBSERVED":
        return "UNKNOWN_POSITION_FINDING"
    try:
        entry, existing, bid, ask = (D(str(snapshot[key])) for key in
                                     ("average_entry", "existing_stop", "bid", "ask"))
        if not all(v.is_finite() and v > ZERO for v in (entry, existing, bid, ask)) or bid > ask:
            return "INVALID_REFERENCE_PRICES"
        rows = snapshot.get("current_structures")
        if not isinstance(rows, (list, tuple)) or len(rows) > 64:
            return "INVALID_STRUCTURE_EVIDENCE"
        reasons = set()
        for item in rows:
            if not isinstance(item, dict):
                return "INVALID_STRUCTURE_EVIDENCE"
            if (item.get("state") not in {"DETECTED", "STRENGTHENING"}
                    or item.get("bid_confirmed") is not True
                    or item.get("tighter_structure_observed") is not True):
                continue
            stop, trigger = D(str(item["structural_stop"])), D(str(item["trigger"]))
            if (not stop.is_finite() or not trigger.is_finite()
                    or not existing < stop < trigger <= bid
                    or not isinstance(item.get("strategy"), str) or not item["strategy"]
                    or not isinstance(item.get("episode"), str) or not item["episode"]):
                reasons.add("INVALID_STRUCTURE_GEOMETRY")
            elif stop < entry:
                reasons.add("STRUCTURAL_STOP_BELOW_ENTRY")
            elif bid-stop < max(D("0.01"), ask-bid):
                reasons.add("INSUFFICIENT_BID_BUFFER")
            else:
                reasons.add("REFERENCE_REJECTION_UNEXPLAINED")
        if not reasons:
            return "NO_CONFIRMED_TIGHTER_STRUCTURE"
        return next(iter(reasons)) if len(reasons) == 1 else "MULTIPLE_STRUCTURE_BLOCKS"
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return "INVALID_STRUCTURE_EVIDENCE"


def quantity_mismatch_details(row, snapshot):
    """Retrospective fill boundary context; neither source is declared correct."""
    at = _stamp(snapshot["cutoff"])
    interval = _interval_at(row, at)
    if interval is None:
        return None
    quantity = D(interval["quantity"])
    recorded = D(str(snapshot["confirmed_quantity"]))
    if recorded == quantity:
        return None
    intervals = _intervals(row)
    index = bisect_right(intervals, at, key=lambda item: _stamp(item["start"])) - 1
    previous = intervals[index-1] if index > 0 else None
    previous_quantity = (D(previous["quantity"]) if previous is not None
        and previous["end"] == interval["start"] else ZERO)
    next_quantity = quantity + D(interval["next_fill_quantity"]) * (
        1 if interval["next_fill_side"] == "BUY" else -1)
    matches = []
    if recorded == previous_quantity:
        matches.append("PRIOR_RECORDED_INVENTORY")
    if recorded == next_quantity:
        matches.append("NEXT_RECORDED_INVENTORY")
    return dict(symbol=row["symbol"], lifecycle_id=row["lifecycle_id"],
        cutoff=at.isoformat(), reported_quantity=str(recorded),
        reconstructed_quantity=str(quantity),
        signed_quantity_difference=str(recorded-quantity),
        interval_start=interval["start"], interval_end=interval["end"],
        previous_recorded_quantity=str(previous_quantity),
        next_recorded_quantity=str(next_quantity),
        seconds_after_previous_fill=round((at-_stamp(interval["start"])).total_seconds(),6),
        seconds_before_next_fill=round((_stamp(interval["end"])-at).total_seconds(),6),
        next_fill_side=interval["next_fill_side"], adjacent_quantity_matches=matches,
        scope="RETROSPECTIVE_FILL_TIME_COMPARISON_NOT_RUNTIME_STATE_PROOF")


def consider_position_snapshot(row, snapshot):
    """Freeze the first eligible reference; return offline attribution status."""
    if snapshot.get("lifecycle_id") != row["lifecycle_id"] or snapshot.get("symbol") != row["symbol"]:
        return "LIFECYCLE_OR_SYMBOL_MISMATCH"
    try:
        at = _stamp(snapshot["cutoff"])
        interval = _interval_at(row, at)
        if interval is None:
            return ("NO_STABLE_INVENTORY_INTERVAL" if not _intervals(row)
                    else "OUTSIDE_STRICT_INVENTORY_INTERVAL")
        quantity = D(str(snapshot.get("confirmed_quantity")))
        average = D(str(snapshot.get("average_entry")))
        if not quantity.is_finite() or not average.is_finite() or quantity <= ZERO or average <= ZERO:
            return "INVALID_POSITION_IDENTITY"
        if quantity != D(interval["quantity"]):
            return "RECORDED_QUANTITY_MISMATCH"
        if average != D(interval["average_entry"]):
            return "RECORDED_COST_BASIS_MISMATCH"
        defensive.consider(interval, snapshot, at)
        candidates = research_trail_references(snapshot)
        if not candidates:
            return _protection_reference_block(snapshot)
        proposal = candidates[0]
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
        return "INVALID_POSITION_EVIDENCE"
    # All alternatives are frozen at the same earliest eligible cutoff. For
    # each family retain the tightest reference, not a later hindsight winner.
    by_family = {}
    for item in candidates:
        by_family.setdefault(item["strategy"], item)

    def replay_for(item):
        return dict(proposal=item, proposal_cutoff=at.isoformat(), proposal_conflict=False,
            quantity_at_proposal=interval["quantity"], quote_events_after_proposal=0,
            first_crossing=None, crossing_conflict=False)

    prior = interval.get("exit_reference_replay")
    if prior is None or at < _stamp(prior["proposal_cutoff"]):
        interval["exit_reference_replay"] = replay_for(proposal)
        interval["family_reference_replays"] = {family: replay_for(item)
                                                for family, item in sorted(by_family.items())}
        interval["family_reference_conflict"] = False
    elif at == _stamp(prior["proposal_cutoff"]):
        if proposal != prior["proposal"]:
            prior["proposal_conflict"] = True
        original = {family: item["proposal"]
                    for family, item in interval["family_reference_replays"].items()}
        if by_family != original:
            interval["family_reference_conflict"] = True

    return "ELIGIBLE_REFERENCE_OBSERVATION"



def observe_replay_quote(row, at, bid, ask, receipt=None, *, bid_size=None):
    if not (bid.is_finite() and ask.is_finite() and ZERO < bid <= ask):
        return
    interval = _interval_at(row, at)
    if interval is None:
        return
    defensive.observe(interval, at, bid, ask, receipt, bid_size=bid_size)
    # An observed mark, not a realizable return or liquidation estimate.
    mark = (bid - D(interval["average_entry"])) * D(interval["quantity"])
    stats = interval["quote_marks"]
    if stats is None:
        stats = interval["quote_marks"] = dict(count=0, min_bid=str(bid), max_bid=str(bid),
            worst_open_gross_bid_mark=str(mark), best_open_gross_bid_mark=str(mark))
    stats["count"] += 1
    stats["min_bid"] = str(min(D(stats["min_bid"]), bid))
    stats["max_bid"] = str(max(D(stats["max_bid"]), bid))
    stats["worst_open_gross_bid_mark"] = str(min(D(stats["worst_open_gross_bid_mark"]), mark))
    stats["best_open_gross_bid_mark"] = str(max(D(stats["best_open_gross_bid_mark"]), mark))
    replays = [interval.get("exit_reference_replay")]
    if not interval.get("family_reference_conflict"):
        replays.extend(interval.get("family_reference_replays", {}).values())
    for replay in replays:
        if replay is None or replay["proposal_conflict"] or not _stamp(replay["proposal_cutoff"]) < at:
            continue
        replay["quote_events_after_proposal"] += 1
        if bid > D(replay["proposal"]["reference"]):
            continue
        prior = replay["first_crossing"]
        candidate = dict(source_timestamp=at.isoformat(), bid=str(bid), ask=str(ask))
        if prior is None or at < _stamp(prior["source_timestamp"]):
            replay["first_crossing"] = candidate
            replay["crossing_conflict"] = False
        elif at == _stamp(prior["source_timestamp"]) and (bid != D(prior["bid"]) or ask != D(prior["ask"])):
            replay["crossing_conflict"] = True


def observe_stop_liquidation_quote(row, at, quote, received_timestamp):
    """Observe top-of-book size and provider receipt timing during actual STOP fills.

    Quotes are not summed into volume, since identical displayed liquidity can
    recur. Fill-boundary timestamps are excluded from remaining-quantity
    comparisons. Instead, report both possible quantities around a SELL
    fill group without inferring quote/fill sequence.
    """
    stop = row.get("stop_liquidation")
    if not stop or stop["first_stop_fill"] is None or stop["last_stop_fill"] is None:
        return
    if not _stamp(stop["first_stop_fill"]) <= at <= _stamp(stop["last_stop_fill"]):
        return
    context = stop.setdefault("quote_context", dict(observed_quote_events=0,
        known_bid_size_events=0, missing_or_invalid_bid_size_events=0, zero_bid_size_events=0,
        min_bid_size=None, max_bid_size=None, compared_to_remaining_events=0,
        bid_size_below_remaining_events=0, sell_fill_boundary_size_events=0,
        boundary_bid_size_below_both_events=0, boundary_bid_size_below_pre_only_events=0,
        boundary_bid_size_at_least_pre_events=0, known_source_to_receipt_events=0,
        missing_or_invalid_source_to_receipt_events=0, maximum_source_to_receipt_ms=None,
        scope="OBSERVED_TOP_OF_BOOK_AND_PROVIDER_RECEIPT_NOT_FILL_CAPACITY"))
    context["observed_quote_events"] += 1
    try:
        size = D(str(quote["bid_size"]))
        if not size.is_finite() or size < ZERO:
            raise ValueError("invalid bid size")
    except (KeyError, TypeError, ValueError, ArithmeticError):
        context["missing_or_invalid_bid_size_events"] += 1
    else:
        context["known_bid_size_events"] += 1
        context["zero_bid_size_events"] += int(size == ZERO)
        for key, choose in (("min_bid_size", min), ("max_bid_size", max)):
            old = context[key]
            context[key] = str(size if old is None else choose(D(old), size))
        interval = _interval_at(row, at)
        if interval is not None:
            context["compared_to_remaining_events"] += 1
            context["bid_size_below_remaining_events"] += int(size < D(interval["quantity"]))
        else:
            intervals = _intervals(row)
            # bisect by end, not start: the final (flat) boundary also matters.
            i = bisect_left(intervals, at, key=lambda item: _stamp(item["end"]))
            if i < len(intervals):
                before = intervals[i]
                if _stamp(before["end"]) == at and before["next_fill_side"] == "SELL":
                    pre = D(before["quantity"])
                    post = pre - D(before["next_fill_quantity"])
                    if ZERO <= post < pre:
                        context["sell_fill_boundary_size_events"] += 1
                        key = ("boundary_bid_size_below_both_events" if size < post else
                               "boundary_bid_size_below_pre_only_events" if size < pre else
                               "boundary_bid_size_at_least_pre_events")
                        context[key] += 1
    try:
        received = _stamp(received_timestamp)
        delay = (received - at).total_seconds() * 1000
        if delay < 0:
            raise ValueError("negative receipt delay")
    except (TypeError, ValueError, ArithmeticError):
        context["missing_or_invalid_source_to_receipt_events"] += 1
    else:
        context["known_source_to_receipt_events"] += 1
        prior = context["maximum_source_to_receipt_ms"]
        context["maximum_source_to_receipt_ms"] = round(delay if prior is None else max(prior, delay), 3)


def _finish_reference(interval, replay):
    if replay is None:
        return "NO_QUALIFYING_PROPOSAL"
    for key in ("observed_crossing_bid_minus_recorded_exit", "comparison",
                "seconds_before_recorded_exit", "comparison_scope"):
        replay.pop(key, None)
    replay["scope"] = "SOURCE_TIME_PRICE_MARKS_ONLY_NOT_EXECUTABLE_FILLS"
    if replay["proposal_conflict"]:
        return "AMBIGUOUS_PROPOSAL_AT_CUTOFF"
    if not replay["quote_events_after_proposal"]:
        return "NO_POST_PROPOSAL_QUOTES"
    if replay["first_crossing"] is None:
        return "NO_OBSERVED_CROSSING"
    if replay["crossing_conflict"]:
        return "AMBIGUOUS_FIRST_CROSSING"
    if interval["next_fill_side"] != "SELL":
        return "OBSERVED_CROSSING_BEFORE_BUY_FILL"
    crossing = replay["first_crossing"]
    difference = D(crossing["bid"]) - D(interval["next_fill_vwap"])
    replay.update(observed_crossing_bid_minus_recorded_exit=str(difference),
        comparison=("HIGHER_BID_MARK" if difference > ZERO else
                    "LOWER_BID_MARK" if difference < ZERO else "EQUAL_BID_MARK"),
        seconds_before_recorded_exit=(_stamp(interval["end"]) -
                                    _stamp(crossing["source_timestamp"])).total_seconds(),
        comparison_scope="NEXT_RECORDED_SELL_GROUP_ONLY")
    return "OBSERVED_FIRST_CROSSING"


def finish_replay(row):
    """Classify every interval; retain the earliest proposal as legacy summary."""
    if row["status"] != "CLOSED":
        return
    intervals = _intervals(row)
    row["evidence"].pop("exit_reference_replay", None)
    primary = None
    for interval in intervals:
        defensive.finish(interval)
        interval["exit_reference_replay_status"] = _finish_reference(
            interval, interval.get("exit_reference_replay"))
        family_replays = interval.get("family_reference_replays", {})
        for replay in family_replays.values():
            if interval.get("family_reference_conflict"):
                replay["proposal_conflict"] = True
            replay["status"] = _finish_reference(interval, replay)
        if primary is None and "exit_reference_replay" in interval:
            primary = interval
    if not intervals:
        row["exit_reference_replay_status"] = "UNSUPPORTED_FILL_GEOMETRY"
    elif primary is None:
        row["exit_reference_replay_status"] = "NO_QUALIFYING_PROPOSAL"
    else:
        row["exit_reference_replay_status"] = primary["exit_reference_replay_status"]
        row["evidence"]["exit_reference_replay"] = primary["exit_reference_replay"]


def summarize_replays(rows):
    statuses = Counter()
    proposed = defaultdict(Counter)
    interval_statuses = Counter()
    inventory_statuses = Counter()
    interval_proposed = defaultdict(Counter)
    family_results = defaultdict(Counter)
    competition_intervals = Counter()
    family_lifecycles = defaultdict(set)

    def count(bucket, status, evidence):
        if evidence and not evidence["proposal_conflict"]:
            counts = bucket[evidence["proposal"]["strategy"]]
            counts["PROPOSALS"] += 1
            counts[status] += 1
            if status == "OBSERVED_FIRST_CROSSING":
                counts[evidence["comparison"]] += 1

    for row in rows:
        if "exit_reference_replay_status" not in row:
            continue
        status = row["exit_reference_replay_status"]
        statuses[status] += 1
        count(proposed, status, row["evidence"].get("exit_reference_replay"))
        inventory_statuses[row["inventory_replay"]["status"]] += 1
        for interval in row["inventory_replay"]["intervals"]:
            state = interval["exit_reference_replay_status"]
            interval_statuses[state] += 1
            count(interval_proposed, state, interval.get("exit_reference_replay"))
            alternatives = interval.get("family_reference_replays", {})
            if not alternatives:
                continue
            if interval.get("family_reference_conflict"):
                competition_intervals["AMBIGUOUS_CUTOFF"] += 1
                continue
            competition_intervals["MULTIPLE_FAMILIES" if len(alternatives) > 1 else "SINGLE_FAMILY"] += 1
            selected = interval["exit_reference_replay"]
            for family, replay in alternatives.items():
                family_lifecycles[family].add((row["lifecycle_id"], row["symbol"]))
                count(family_results, replay["status"], replay)
                # A paired mark is available only when both references cross
                # strictly before the same recorded SELL boundary.
                if (replay["status"] == state == "OBSERVED_FIRST_CROSSING"
                        and family != selected["proposal"]["strategy"]):
                    difference = D(replay["first_crossing"]["bid"]) - D(selected["first_crossing"]["bid"])
                    family_results[family]["PAIRED_VS_SELECTED_" + (
                        "HIGHER_MARK" if difference > ZERO else "LOWER_MARK" if difference < ZERO else "EQUAL_MARK")] += 1
    return dict(policy="FIRST_ELIGIBLE_GROSS_PROTECTION_REFERENCE_V1",
        inventory_policy="STRICT_STABLE_INVENTORY_INTERVALS_V1",
        statuses=dict(statuses), by_proposed_family={key:dict(value) for key,value in sorted(proposed.items())},
        inventory_statuses=dict(inventory_statuses), interval_statuses=dict(interval_statuses),
        by_interval_proposed_family={key:dict(value) for key,value in sorted(interval_proposed.items())},
        same_cutoff_family_competition=dict(
            policy="FIRST_ELIGIBLE_SAME_CUTOFF_ONE_REFERENCE_PER_FAMILY_V1",
            intervals=dict(competition_intervals),
            by_family={key:dict(value, distinct_lifecycles=len(family_lifecycles[key]))
                       for key,value in sorted(family_results.items())},
            scope="OBSERVED_BID_MARKS_NOT_STRATEGY_RETURNS_OR_WIN_RATES"),
        execution_authorized=False, policy_changes_applied=False,
        limitations=["First strictly subsequent source-time bid crossing within the same inventory interval is observed, not a fill.",
            "Delivery sequence, latency, queue depth, gaps and slippage are not proven.",
            "No observed crossing is not proof a stop would not have fired.",
            "Comparison uses only the next recorded sell group; later buys and ambiguous mixed-side timestamps are not guessed.",
            "Alternatives are frozen at the same first eligible cutoff; paired comparisons require both crossings before the same next recorded sell.",
            "Interval counts are repeated observations within trades, not independent win-rate samples; no strategy is promoted."])

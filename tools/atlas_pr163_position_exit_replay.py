"""Compare a predeclared structural reference against subsequent recorded bids.

No simulated fill, execution authorization, model training or policy mutation.
Only fully reconciled single-buy/single-sell lifecycles are eligible.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from decimal import Decimal as D

from app.strategies.warrior_momentum.position_strategy_review import select_research_trail_reference
from tools.atlas_pr163_scalper_fill_audit import _stamp


def _single_fill(row):
    return (row["status"] == "CLOSED" and row["entry_fill_count"] == 1
            and row["exit_fill_count"] == 1
            and D(row["bought_quantity"]) == D(row["sold_quantity"]) > 0
            and _stamp(row["first_buy"]) < _stamp(row["last_sell"]))


def consider_position_snapshot(row, snapshot):
    """Freeze the earliest qualifying reference; capture row order is irrelevant."""
    if not _single_fill(row) or snapshot.get("lifecycle_id") != row["lifecycle_id"] or snapshot.get("symbol") != row["symbol"]:
        return
    at = _stamp(snapshot["cutoff"])
    if not _stamp(row["first_buy"]) < at < _stamp(row["last_sell"]):
        return
    proposal = select_research_trail_reference(snapshot)
    if proposal is None:
        return
    if (D(str(snapshot["confirmed_quantity"])) != D(row["bought_quantity"])
            or D(proposal["average_entry"]) != D(row["volume_weighted_entry"])):
        return
    prior = row["evidence"].get("exit_reference_replay")
    if prior is None or at < _stamp(prior["proposal_cutoff"]):
        row["evidence"]["exit_reference_replay"] = dict(
            proposal=proposal, proposal_cutoff=at.isoformat(), proposal_conflict=False,
            quote_events_after_proposal=0, first_crossing=None, crossing_conflict=False)
    elif at == _stamp(prior["proposal_cutoff"]) and proposal != prior["proposal"]:
        # Different references with identical time resolution cannot establish
        # which one would have existed first. Never select retrospectively.
        prior["proposal_conflict"] = True


def observe_replay_quote(row, at, bid, ask):
    replay = row["evidence"].get("exit_reference_replay")
    if replay is None or replay["proposal_conflict"]:
        return
    if not (bid.is_finite() and ask.is_finite() and 0 < bid <= ask):
        return
    if not _stamp(replay["proposal_cutoff"]) < at < _stamp(row["last_sell"]):
        return
    replay["quote_events_after_proposal"] += 1
    if bid > D(replay["proposal"]["reference"]):
        return
    prior = replay["first_crossing"]
    candidate = dict(source_timestamp=at.isoformat(), bid=str(bid), ask=str(ask))
    if prior is None or at < _stamp(prior["source_timestamp"]):
        replay["first_crossing"] = candidate
        replay["crossing_conflict"] = False
    elif at == _stamp(prior["source_timestamp"]) and (bid != D(prior["bid"]) or ask != D(prior["ask"])):
        replay["crossing_conflict"] = True


def finish_replay(row):
    """Classify recorded quote evidence without predicting fills or returns."""
    replay = row["evidence"].get("exit_reference_replay")
    if row["status"] != "CLOSED":
        return
    if replay is not None:
        for key in ("observed_crossing_bid_minus_recorded_exit", "comparison",
                    "seconds_before_recorded_exit"):
            replay.pop(key, None)
    if not _single_fill(row):
        row["exit_reference_replay_status"] = "UNSUPPORTED_FILL_GEOMETRY"
    elif replay is None:
        row["exit_reference_replay_status"] = "NO_QUALIFYING_PROPOSAL"
    elif replay["proposal_conflict"]:
        row["exit_reference_replay_status"] = "AMBIGUOUS_PROPOSAL_AT_CUTOFF"
    elif not replay["quote_events_after_proposal"]:
        row["exit_reference_replay_status"] = "NO_POST_PROPOSAL_QUOTES"
    elif replay["first_crossing"] is None:
        row["exit_reference_replay_status"] = "NO_OBSERVED_CROSSING"
    elif replay["crossing_conflict"]:
        row["exit_reference_replay_status"] = "AMBIGUOUS_FIRST_CROSSING"
    else:
        row["exit_reference_replay_status"] = "OBSERVED_FIRST_CROSSING"
        crossing = replay["first_crossing"]
        difference = D(crossing["bid"]) - D(row["volume_weighted_exit"])
        replay.update(observed_crossing_bid_minus_recorded_exit=str(difference),
            comparison=("HIGHER_BID_MARK" if difference > 0 else
                        "LOWER_BID_MARK" if difference < 0 else "EQUAL_BID_MARK"),
            seconds_before_recorded_exit=(_stamp(row["last_sell"]) -
                                         _stamp(crossing["source_timestamp"])).total_seconds())
    if replay is not None:
        replay["scope"] = "SOURCE_TIME_PRICE_MARKS_ONLY_NOT_EXECUTABLE_FILLS"


def summarize_replays(rows):
    statuses = Counter()
    proposed = defaultdict(Counter)
    for row in rows:
        if "exit_reference_replay_status" not in row:
            continue
        status = row["exit_reference_replay_status"]
        statuses[status] += 1
        evidence = row["evidence"].get("exit_reference_replay")
        if evidence and not evidence["proposal_conflict"]:
            counts = proposed[evidence["proposal"]["strategy"]]
            counts["PROPOSALS"] += 1
            counts[status] += 1
            if status == "OBSERVED_FIRST_CROSSING":
                counts[evidence["comparison"]] += 1
    return dict(policy="FIRST_ELIGIBLE_GROSS_PROTECTION_REFERENCE_V1",
        statuses=dict(statuses), by_proposed_family={key:dict(value) for key,value in sorted(proposed.items())},
        execution_authorized=False, policy_changes_applied=False,
        limitations=["First strictly subsequent source-time bid crossing is observed, not a fill.",
            "Delivery sequence, latency, queue depth, gaps and slippage are not proven.",
            "No observed crossing is not proof a stop would not have fired.",
            "Partial or multi-fill trades are excluded; no strategy is promoted."])

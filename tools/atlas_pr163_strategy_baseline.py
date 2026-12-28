"""Read-only, chronological PAPER strategy baseline, with no policy promotion."""
from __future__ import annotations

import argparse
from collections import defaultdict
from decimal import Decimal as D
import json
from pathlib import Path

from tools.atlas_pr163_scalper_fill_audit import _stamp
from tools.atlas_pr163_strategy_review import review
from tools.atlas_pr163_position_exit_replay import summarize_replays

MAX_SESSIONS = 32


def _metrics(rows):
    known = [row for row in rows if row["net_pnl"] is not None]
    net = [D(row["net_pnl"]) for row in known]
    returns = [D(row["net_pnl"]) / (D(row["volume_weighted_entry"]) *
                   D(row["bought_quantity"])) * D(10000) for row in known]
    return dict(closed_lifecycles=len(rows), known_net_count=len(known),
        unknown_net_count=len(rows)-len(known),
        wins=sum(value > 0 for value in net), losses=sum(value < 0 for value in net),
        breakeven=sum(value == 0 for value in net),
        total_recorded_net=str(sum(net,D(0))) if net else None,
        mean_net_return_bps=str(sum(returns,D(0))/len(returns)) if returns else None,
        mean_holding_seconds=sum(row["holding_seconds"] for row in rows)/len(rows) if rows else None)


def build_baseline(sessions, *, configured_warrior_families):
    """Compare earlier closed sessions with the latest non-overlapping session.

    No policy is fit, selected, or applied. The held-out session is separate
    to prevent reporting retrospective in-sample rankings as validation.
    Each session is already verified by review(); duplicated lifecycles and
    overlapping session trade intervals are rejected rather than counted twice.
    """
    if not 1 <= len(sessions) <= MAX_SESSIONS:
        raise ValueError("BASELINE_SESSION_COUNT_BOUND")
    ordered = []
    names = set()
    identities = set()
    empty = []
    incomplete = 0
    for name, report in sessions:
        if name in names or report.get("execution_authorized") is not False or report.get("policy_changes_applied") is not False:
            raise ValueError("BASELINE_DUPLICATE_OR_UNVERIFIED_SESSION")
        names.add(name)
        all_rows = report["trades"]
        closed = [row for row in all_rows if row["status"]=="CLOSED"]
        incomplete += len(all_rows)-len(closed)
        for row in closed:
            identity = row["lifecycle_id"]
            if identity in identities:
                raise ValueError("BASELINE_DUPLICATE_LIFECYCLE")
            identities.add(identity)
        if not closed:
            empty.append(name)
            continue
        ordered.append((min(_stamp(row["first_buy"]) for row in closed),
                        max(_stamp(row["last_sell"]) for row in closed),name,closed))
    ordered.sort(key=lambda item: item[0])
    for earlier,later in zip(ordered,ordered[1:]):
        if earlier[1] >= later[0]:
            raise ValueError("BASELINE_OVERLAPPING_SESSIONS")
    # If there is only one populated session, keep it as descriptive
    # development evidence; there is no out-of-sample session.
    development = ordered[:-1] if len(ordered)>=2 else ordered
    holdout = ordered[-1:] if len(ordered)>=2 else []
    def group(part):
        groups=defaultdict(list)
        for *_,rows in part:
            for row in rows:
                groups[(row["strategy"],row["strategy_family"])].append(row)
        return groups
    before,after=group(development),group(holdout)
    keys=set(before)|set(after)|{("WARRIOR_MOMENTUM",family) for family in configured_warrior_families}
    return dict(scope="CONTROLLED_PAPER_CHRONOLOGICAL_BASELINE_V1",
        development_sessions=[item[2] for item in development],
        holdout_sessions=[item[2] for item in holdout], empty_sessions=empty,
        incomplete_lifecycles_excluded=incomplete,
        configured_warrior_family_count=len(set(configured_warrior_families)),
        exit_reference_replay_development=summarize_replays(
            row for *_,rows in development for row in rows),
        exit_reference_replay_holdout=summarize_replays(
            row for *_,rows in holdout for row in rows),
        strategies=[dict(strategy=key[0],family=key[1],development=_metrics(before[key]),
                          holdout=_metrics(after[key])) for key in sorted(keys)],
        learning_status="DESCRIPTIVE_BASELINE_ONLY",
        execution_authorized=False,policy_changes_applied=False,
        limitations=["Zero observations means untested, not unprofitable.",
            "Returns are per lifecycle on recorded purchase cost, not account returns.",
            "Missing fees produce unknown net returns. No automatic selection, training or promotion."])


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root",action="append",required=True,type=Path)
    args=parser.parse_args()
    try:
        if len(args.root)>MAX_SESSIONS:
            raise ValueError("BASELINE_SESSION_COUNT_BOUND")
        from app.equity_overhaul.paper_experiment import controlled_warrior_library_families
        roots=[path.resolve(strict=True) for path in args.root]
        if len(set(roots))!=len(roots):
            raise ValueError("BASELINE_DUPLICATE_ROOT")
        sessions=[(str(root),review(root)) for root in roots]
        print(json.dumps(build_baseline(sessions,
            configured_warrior_families=controlled_warrior_library_families()),indent=2))
        return 0
    except (OSError,ValueError,TypeError,KeyError,ArithmeticError) as exc:
        print("STRATEGY_BASELINE_UNVERIFIED="+type(exc).__name__)
        return 1


if __name__=="__main__":
    raise SystemExit(main())

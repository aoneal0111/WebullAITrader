"""Closed simulator baseline; configured families, observations and actual ledger results.

This report is not an admission policy or an estimate of unexecuted returns.
"""
from collections import defaultdict
from tools.atlas_pr163_scalper_fill_audit import _stamp
from tools.atlas_pr163_position_exit_replay import summarize_replays
from decimal import Decimal as D
import json


def _configuration(root):
    path = root / "experiment" / "experiment.json"
    if not path.exists():
        return "UNAVAILABLE", None, {}
    if not path.is_file() or path.resolve() != path or path.stat().st_size > 1024**2:
        return "UNVERIFIED_CONFIG", None, {}
    try:
        spec = json.loads(path.read_text(encoding="utf-8"))
        families = spec["families"]
        if (spec["scope"] not in {f"NATIVE_PAPER_EXPERIMENT_V{i}" for i in range(1, 7)}
                or not isinstance(families, dict) or len(families) > 16):
            raise ValueError("unknown configuration")
        for owner, values in families.items():
            if (not isinstance(owner, str) or not owner or not isinstance(values, list)
                    or not 0 < len(values) <= 64
                    or any(not isinstance(family, str) or not family for family in values)
                    or len(set(values)) != len(values)):
                raise ValueError("invalid family list")
        return "RECORDED_CONFIG_ONLY", spec.get("trial_id"), families
    except (OSError, TypeError, KeyError, ValueError):
        return "UNVERIFIED_CONFIG", None, {}


def build_strategy_baseline(root, rows, diagnostics, replay_summary):
    config_state, trial_id, families = _configuration(root)
    configured = {(owner, family) for owner, values in families.items() for family in values}
    trades = defaultdict(list)
    for row in rows:
        trades[row["strategy"], row["strategy_family"]].append(row)
    entry_competition = diagnostics.get("competition_by_family", {})
    detector_coverage = diagnostics.get("open_position_detector_coverage", {})
    block_reasons = diagnostics.get("competition_block_reasons_by_family", {})
    keys = configured | trades.keys() | {("WARRIOR_MOMENTUM", f) for f in entry_competition}
    records = []
    for owner, family in sorted(keys):
        items = trades[owner, family]
        verified = [row for row in items if row["status"] == "CLOSED"
                    and row["inventory_replay"]["status"] == "VERIFIED_CLOSED_INVENTORY"]
        values = [D(row["net_pnl"]) for row in verified if row["net_pnl"] is not None]
        wins = sum(x > 0 for x in values)
        losses = sum(x < 0 for x in values)
        gross_wins = sum((x for x in values if x > 0), D(0))
        gross_losses = -sum((x for x in values if x < 0), D(0))
        count = len(values)
        records.append(dict(owner=owner, family=family,
            listed_in_recorded_config=(owner, family) in configured if config_state == "RECORDED_CONFIG_ONLY" else None,
            entry_competition=entry_competition.get(family) if owner == "WARRIOR_MOMENTUM" else None,
            entry_competition_block_reasons=block_reasons.get(family) if owner == "WARRIOR_MOMENTUM" else None,
            filled_lifecycles=len(items), verified_closed_lifecycles=len(verified),
            unverified_or_open_lifecycles=len(items)-len(verified),
            closed_without_recorded_net=len(verified)-count, recorded_net_samples=count,
            net_wins=wins, net_losses=losses, net_flat=count-wins-losses,
            recorded_net_pnl=str(sum(values, D(0))) if count else None,
            mean_recorded_net_pnl=str(sum(values, D(0))/count) if count else None,
            realized_win_rate=str(D(wins)/count) if count else None,
            net_profit_factor=str(gross_wins/gross_losses) if gross_losses else None,
            evidence_status=("RECORDED_NET_SAMPLES" if count else
                             "NO_VERIFIED_NET_SAMPLES" if items else "NO_FILLED_LIFECYCLE")))
    return dict(policy="CLOSED_CONTROLLED_SESSION_BASELINE_V1", configuration_status=config_state,
        recorded_trial_id=trial_id, configured_families_by_owner={k:len(v) for k,v in families.items()},
        families=records, cross_owner_position_detector_coverage=detector_coverage,
        cross_owner_exit_reference_competition=replay_summary["same_cutoff_family_competition"],
        execution_authorized=False, policy_changes_applied=False,
        limitations=["Recorded configuration is not proof of admission or execution.",
            "Untraded families have no measured performance; missing commissions are not zero.",
            "Net outcomes are actual closed, verified simulated lifecycles, not alternative strategy returns.",
            "Detector observations and exit reference comparisons are cross-owner evidence, not trades or independent return samples.",
            "One controlled session does not establish out-of-sample performance; no promotion or ranking by expected profit."])


# Retain the independent chronological baseline API alongside the per-session inventory.
MAX_SESSIONS = 32


def _metrics(rows):
    known = [row for row in rows if row["net_pnl"] is not None]
    net = [D(row["net_pnl"]) for row in known]
    costs = [D(row["volume_weighted_entry"]) * D(row["bought_quantity"]) for row in known]
    if any(not pnl.is_finite() for pnl in net) or any(not cost.is_finite() or cost<=0 for cost in costs):
        raise ValueError("BASELINE_INVALID_RECORDED_NET_OR_COST")
    returns = [pnl/cost*D(10000) for pnl,cost in zip(net,costs)]
    return dict(closed_lifecycles=len(rows), known_net_count=len(known),
        unknown_net_count=len(rows)-len(known),
        wins=sum(value > 0 for value in net), losses=sum(value < 0 for value in net),
        breakeven=sum(value == 0 for value in net),
        total_recorded_net=str(sum(net,D(0))) if net else None,
        mean_net_return_bps=str(sum(returns,D(0))/len(returns)) if returns else None,
        mean_holding_seconds=sum(row["holding_seconds"] for row in rows)/len(rows) if rows else None)


def build_baseline(sessions, *, configured_warrior_families=()):
    """Compare earlier closed sessions with the latest non-overlapping session.

    No policy is fit, selected, or applied. The held-out session is separate
    to prevent reporting retrospective in-sample rankings as validation.
    Each session is already verified by review(); duplicated lifecycles and
    overlapping session trade intervals are rejected rather than counted twice.
    Catalog membership is independent of fill evidence. The optional Warrior
    list is retained for callers of the original API.
    """
    if not 1 <= len(sessions) <= MAX_SESSIONS:
        raise ValueError("BASELINE_SESSION_COUNT_BOUND")
    ordered = []
    names = set()
    identities = set()
    empty = []
    incomplete = 0
    unverified_closed = 0
    catalog = {("WARRIOR_MOMENTUM", family) for family in configured_warrior_families}
    recorded_catalog = set()
    for name, report in sessions:
        if name in names or report.get("execution_authorized") is not False or report.get("policy_changes_applied") is not False:
            raise ValueError("BASELINE_DUPLICATE_OR_UNVERIFIED_SESSION")
        names.add(name)
        for family in report.get("strategy_baseline", {}).get("families", []):
            if family["listed_in_recorded_config"] is True:
                recorded_catalog.add((family["owner"], family["family"]))
        all_rows = report["trades"]
        nominally_closed = [row for row in all_rows if row["status"]=="CLOSED"]
        closed = [row for row in nominally_closed if
                  isinstance(row.get("inventory_replay"), dict)
                  and row["inventory_replay"].get("status") == "VERIFIED_CLOSED_INVENTORY"]
        incomplete += len(all_rows)-len(closed)
        unverified_closed += len(nominally_closed)-len(closed)
        for row in nominally_closed:
            identity = row["lifecycle_id"]
            if not identity or _stamp(row["last_sell"]) < _stamp(row["first_buy"]):
                raise ValueError("BASELINE_INVALID_LIFECYCLE")
            if identity in identities:
                raise ValueError("BASELINE_DUPLICATE_LIFECYCLE")
            identities.add(identity)
        if not nominally_closed:
            empty.append(name)
            continue
        # Retain the original chronological boundary even if none of a day's
        # closed fills qualify. Never substitute an earlier day as holdout.
        ordered.append((min(_stamp(row["first_buy"]) for row in nominally_closed),
                        max(_stamp(row["last_sell"]) for row in nominally_closed),name,closed))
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
    catalog.update(recorded_catalog)
    keys=set(before)|set(after)|catalog
    owners = defaultdict(set)
    for owner, family in catalog:
        owners[owner].add(family)
    return dict(scope="CONTROLLED_PAPER_CHRONOLOGICAL_BASELINE_V1",
        development_sessions=[item[2] for item in development],
        holdout_sessions=[item[2] for item in holdout], empty_sessions=empty,
        incomplete_lifecycles_excluded=incomplete,
        unverified_closed_lifecycles_excluded=unverified_closed,
        configured_warrior_family_count=len(owners.get("WARRIOR_MOMENTUM", ())),
        configured_families_by_owner={owner:len(families) for owner,families in sorted(owners.items())},
        exit_reference_replay_development=summarize_replays(
            row for *_,rows in development for row in rows),
        exit_reference_replay_holdout=summarize_replays(
            row for *_,rows in holdout for row in rows),
        strategies=[dict(strategy=key[0],family=key[1],
                          listed_in_baseline_catalog=key in catalog,
                          listed_in_recorded_config=key in recorded_catalog,
                          development=_metrics(before[key]),
                          holdout=_metrics(after[key])) for key in sorted(keys)],
        learning_status="DESCRIPTIVE_BASELINE_ONLY",
        execution_authorized=False,policy_changes_applied=False,
        limitations=["Zero observations means untested, not unprofitable.",
            "Only verified closed inventory contributes to performance; unverified fills are excluded.",
            "Returns are per lifecycle on recorded purchase cost, not account returns.",
            "Catalog membership reflects recorded configurations or the caller-supplied Warrior list, not admission or validation.",
            "Missing fees produce unknown net returns. No automatic selection, training or promotion."])




def main():
    """Build a chronological baseline from saved clean session roots only."""
    import argparse
    from pathlib import Path
    # Lazy import avoids a strategy_review <-> strategy_baseline module cycle.
    from tools.atlas_pr163_strategy_review import review
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", action="append", required=True, type=Path)
    args = parser.parse_args()
    try:
        if len(args.root)>MAX_SESSIONS:
            raise ValueError("BASELINE_SESSION_COUNT_BOUND")
        roots=[path.resolve(strict=True) for path in args.root]
        if len(set(roots))!=len(roots):
            raise ValueError("BASELINE_DUPLICATE_ROOT")
        sessions=[(str(root),review(root)) for root in roots]
        # Families come from recorded configuration, not current dispatch flags.
        print(json.dumps(build_baseline(sessions),indent=2))
        return 0
    except (OSError,ValueError,TypeError,KeyError,ArithmeticError):
        print("STRATEGY_BASELINE_UNVERIFIED")
        return 1


if __name__=="__main__":
    raise SystemExit(main())

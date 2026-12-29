"""Closed simulator baseline; configured families, observations and actual ledger results.

This report is not an admission policy or an estimate of unexecuted returns.
"""
from collections import defaultdict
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

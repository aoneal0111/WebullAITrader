"""Closed-session native strategy evidence: no new orders or policy mutations."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import timedelta
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3

from tools.atlas_pr163_scalper_fill_audit import audit, _stamp
from tools.atlas_pr163_strategy_baseline import build_strategy_baseline
from tools.atlas_pr163_loss_evidence import summarize as summarize_loss_evidence
from tools import atlas_pr163_defensive_review as defensive
from tools.atlas_pr163_exit_allocation_review import review_allocations
from tools.atlas_pr163_trigger_followthrough import TriggerFollowthrough
from tools.atlas_pr163_entry_depth_review import (
    init_entry_depth, observe_entry_depth, finish_entry_depth, summarize_entry_depth,
)
from tools.atlas_pr163_position_exit_replay import (
    build_inventory_replay, consider_position_snapshot, observe_replay_quote, quantity_mismatch_details,
    observe_stop_liquidation_quote, finish_replay, summarize_replays,
)

MAX_CAPTURE_BYTES = 2 * 1024**3
MAX_JOURNAL_BYTES = 4 * 1024**3
MAX_CAPTURE_ROWS = 1_000_000
PRE_ENTRY = timedelta(seconds=60)
POST_EXIT = timedelta(minutes=5)


def _read_capture(root, rows=(), trigger_study=None):
    path = root / "db" / "forward-capture.sqlite3"
    if not path.is_file():
        return {"status": "UNAVAILABLE", "generic_deferrals": None}
    if path.resolve() != path or path.stat().st_size > MAX_CAPTURE_BYTES:
        raise ValueError("WARRIOR_CAPTURE_BOUND")
    generic = []
    shadow = defaultdict(set)
    other = Counter()
    rejected_symbols = Counter()
    rejected_samples = []
    stages = Counter()
    direct_reasons = Counter()
    competitions = Counter()
    competition_readiness = Counter()
    adapted_plan_capture = Counter()
    readiness_by_family = defaultdict(Counter)
    family_competition = defaultdict(Counter)
    family_competition_reasons = defaultdict(Counter)
    position_findings = Counter()
    position_coverage = defaultdict(Counter)
    position_matches = 0
    protection_reference_statuses = Counter()
    position_quantity_mismatch_samples = []
    protection_reference_by_family = defaultdict(Counter)
    position_unmatched = 0
    positions = {(row["lifecycle_id"], row["symbol"]): row for row in rows
                 if row["status"] == "CLOSED"}
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=.25)) as db:
        db.execute("PRAGMA query_only=ON")
        for i, (kind, symbol, timestamp, raw) in enumerate(db.execute(
            "SELECT record_type,symbol,timestamp,payload_json FROM capture_records "
            "WHERE record_type IN ('EXECUTION_GATE_DECISION','SHADOW_EVALUATION','DECISION')"
        )):
            if i >= MAX_CAPTURE_ROWS:
                raise ValueError("WARRIOR_CAPTURE_ROW_BOUND")
            p = json.loads(raw)
            key = (symbol, timestamp)
            if kind == "DECISION":
                position = p.get("position_strategy_observation")
                if position and position.get("authority") == "OBSERVATION_ONLY":
                    at = _stamp(position["cutoff"])
                    finding = str(position["finding"])
                    position_findings[finding] += 1
                    for detector in position.get("detector_coverage", ()):
                        position_coverage[str(detector["strategy"])][str(detector["state"])] += 1
                    row = positions.get((position["lifecycle_id"], symbol))
                    if (row is not None and position["symbol"] == symbol
                            and _stamp(row["first_buy"]) <= at <= _stamp(row["last_sell"])):
                        context = row["evidence"].setdefault("position_strategy_observations",
                            dict(count=0, findings={}, supportive_families={}, tighter_structure_families={}))
                        context["count"] += 1
                        counts = context["findings"]
                        counts[finding] = counts.get(finding, 0) + 1
                        for key in ("supportive_families", "tighter_structure_families"):
                            for family in set(position.get(key, ())):
                                context[key][family] = context[key].get(family, 0) + 1
                        reference_status = consider_position_snapshot(row, position)
                        protection_reference_statuses[reference_status] += 1
                        if (reference_status == "RECORDED_QUANTITY_MISMATCH"
                                and len(position_quantity_mismatch_samples) < 64):
                            mismatch = quantity_mismatch_details(row, position)
                            if mismatch is not None:
                                position_quantity_mismatch_samples.append(mismatch)
                        protection_reference_by_family[row["strategy_family"]][reference_status] += 1
                        reference_counts = context.setdefault("reference_review_statuses", {})
                        reference_counts[reference_status] = reference_counts.get(reference_status, 0) + 1
                        position_matches += 1
                    else:
                        position_unmatched += 1
                competition = p.get("strategy_competition")
                if not competition:
                    continue
                competitions[str(competition.get("result"))] += 1
                eligible_families = set()
                strict_families = set()
                selected_eligible = []
                for proposal in competition.get("candidates", ()):
                    if trigger_study is not None:
                        trigger_study.consider(symbol, p, competition, proposal)
                    family = str(proposal.get("strategy"))
                    bucket = family_competition[family]
                    # A rejected candidate may have multiple simultaneous
                    # reasons. Count each observed code once per proposal.
                    for reason in set(map(str, proposal.get("reasons") or ())):
                        family_competition_reasons[family][reason] += 1
                    bucket["proposals"] += 1
                    if proposal.get("technical_signal") is True:
                        adapted = proposal.get("adapted_plan")
                        status = ("PLAN_EVIDENCE_RECORDED" if isinstance(adapted, dict)
                            and adapted.get("schema") == "ADAPTED_ENTRY_PLAN_OBSERVATION_V1"
                            and adapted.get("authority") == "OBSERVATION_ONLY"
                            and all(adapted.get(key) is not None for key in
                                ("entry_trigger", "comparison_trigger", "adapted_stop", "targets",
                                 "risk_per_share", "signal_timestamp"))
                            else "PLAN_EVIDENCE_UNAVAILABLE")
                        adapted_plan_capture[status] += 1
                    if proposal.get("technical_signal") and not proposal.get("reasons"):
                        bucket["geometry_eligible"] += 1
                        eligible_families.add(family)
                        strict = proposal.get("strict_ready")
                        status = ("STRICT_READY" if strict is True else
                                  "TECHNICAL_ONLY" if strict is False else "READINESS_UNRECORDED")
                        readiness_by_family[family][status] += 1
                        if strict is True:
                            strict_families.add(family)
                        if proposal.get("selected") is True:
                            selected_eligible.append((family, strict))
                    if proposal.get("selected"):
                        bucket["selected"] += 1
                        if competition.get("result") == "GEOMETRY_RANKED":
                            bucket["ranked_wins"] += 1
                if len(eligible_families) >= 2:
                    competition_readiness["MULTIPLE_GEOMETRY_ELIGIBLE_FAMILIES"] += 1
                elif eligible_families:
                    competition_readiness["SINGLE_GEOMETRY_ELIGIBLE_FAMILY"] += 1
                else:
                    competition_readiness["NO_GEOMETRY_ELIGIBLE_FAMILY"] += 1
                if len(strict_families) >= 2:
                    competition_readiness["MULTIPLE_STRICT_READY_FAMILIES"] += 1
                if competition.get("result") == "GEOMETRY_RANKED":
                    if len(selected_eligible) != 1:
                        competition_readiness["RANKED_WINNER_UNVERIFIED"] += 1
                    elif selected_eligible[0][1] is True:
                        competition_readiness["RANKED_WINNER_STRICT_READY"] += 1
                    elif selected_eligible[0][1] is False:
                        competition_readiness["RANKED_WINNER_TECHNICAL_ONLY"] += 1
                    else:
                        competition_readiness["RANKED_WINNER_READINESS_UNRECORDED"] += 1
                continue
            if kind == "SHADOW_EVALUATION":
                shadow[key].update(str(reason) for reason in p.get("reason_codes", ()))
            else:
                for gate in p.get("gates", ()):
                    if gate.get("passed") is False:
                        if gate.get("gate") == "prebridge_stage":
                            stages[str(gate.get("observed"))] += 1
                        elif gate.get("gate") == "prebridge_reason":
                            direct_reasons[str(gate.get("observed"))] += 1
                reason = p.get("final_reason")
                if reason == "AUTHORIZATION_OUTCOME_UNAVAILABLE":
                    generic.append((key, p))
                else:
                    other[str(reason)] += 1
                    if reason == "ORDER_REJECTED":
                        rejected_symbols[symbol] += 1
                        if len(rejected_samples) < 64:
                            rejected_samples.append(dict(symbol=symbol, timestamp=timestamp,
                                setup=p.get("setup"), failed_gates=[
                                    dict(gate=gate.get("gate"), observed=gate.get("observed"))
                                    for gate in p.get("gates", ()) if gate.get("passed") is False]))
    matched = Counter()
    samples = []
    matched_rows = 0
    for key, p in generic:
        reasons = sorted(shadow.get(key, ()))
        if reasons:
            matched_rows += 1
            matched.update(reasons)
        if len(samples) < 16:
            samples.append(dict(symbol=key[0], timestamp=key[1], setup=p.get("setup"),
                entry_trigger=p.get("entry_trigger"), structural_stop=p.get("structural_stop"),
                contemporaneous_shadow_reasons=reasons,
                failed_snapshot_gates=[gate.get("gate") for gate in p.get("gates", ())
                    if gate.get("passed") is False]))
    return dict(status="AVAILABLE", generic_deferrals=len(generic),
        matching_shadow_rows=matched_rows, other_authorizations=dict(other),
        order_rejection_review=dict(scope="RECORDED_REJECTION_OBSERVATIONS_NOT_DISTINCT_ORDERS",
            by_symbol=dict(rejected_symbols), samples=rejected_samples,
            omitted_examples=sum(rejected_symbols.values())-len(rejected_samples)),
        contemporaneous_shadow_reasons=dict(matched.most_common()),
        sample_deferrals=samples,
        direct_prebridge_stages=dict(stages.most_common()),
        direct_prebridge_reasons=dict(direct_reasons.most_common()),
        geometry_competitions=dict(competitions),
        entry_competition_readiness=dict(
            scope="CAPTURED_COMPARISON_ROWS_NOT_INDEPENDENT_SIGNALS_OR_TRADES",
            comparison_counts=dict(competition_readiness),
            eligible_readiness_by_family={family:dict(counts) for family, counts in sorted(readiness_by_family.items())},
            adapted_plan_capture_counts=dict(adapted_plan_capture),
            outcome_replay_status="ADAPTED_PLAN_CAPTURE_ONLY_NOT_REPLAY_VALIDATED",
            note="Strict readiness is not dispatch authority. Structural geometry and reward ratios alone cannot reconstruct the adapted execution plan or prove profitability."),
        open_position_findings=dict(position_findings),
        open_position_detector_coverage={family:dict(counts) for family, counts in sorted(position_coverage.items())},
        position_observations_matched_to_closed_lifecycle=position_matches,
        position_observations_unmatched=position_unmatched,
        protection_reference_diagnostics=dict(
            scope="MATCHED_CLOSED_LIFECYCLE_OBSERVATIONS_NOT_TRADES",
            statuses=dict(protection_reference_statuses),
            quantity_mismatch_examples=position_quantity_mismatch_samples,
            by_entry_family={family:dict(counts) for family, counts in sorted(protection_reference_by_family.items())},
            note="Eligibility is from the existing read-only reference selector; repeated observations are not independent trades. No policy is changed."),
        competition_by_family={family:dict(counts) for family,counts in sorted(family_competition.items())},
        competition_block_reasons_by_family={family:dict(counts.most_common())
            for family,counts in sorted(family_competition_reasons.items())},
        note="Exact symbol/timestamp shadow matches are contextual reasons, not proof of the final authorization cause.")


def _trade_rows(timing):
    rows = []
    for cycle in timing["timelines"]:
        buys = [f for o in cycle["orders"] if o["side"]=="BUY" for f in o["fills"]]
        sells = [f for o in cycle["orders"] if o["side"]=="SELL" for f in o["fills"]]
        bqty = sum((D(f["quantity"]) for f in buys),D(0))
        sqty = sum((D(f["quantity"]) for f in sells),D(0))
        if not bqty:
            continue
        family_set = {o.get("strategy_family") for o in cycle["orders"]
                      if o["side"]=="BUY" and o["fills"]}
        family = next(iter(family_set)) if len(family_set)==1 else None
        first = min(_stamp(f["time"]) for f in buys)
        end = max((_stamp(f["time"]) for f in sells),default=None)
        cost = sum((D(f["quantity"])*D(f["price"]) for f in buys),D(0))
        proceeds = sum((D(f["quantity"])*D(f["price"]) for f in sells),D(0))
        inventory = D(0)
        chronology_valid = True
        # A same-time fill is only an observation at ledger resolution.
        for _,side,qty in sorted(
            [(_stamp(f["time"]),0,D(f["quantity"])) for f in buys]+
            [(_stamp(f["time"]),1,D(f["quantity"])) for f in sells]
        ):
            inventory += qty if side==0 else -qty
            chronology_valid = chronology_valid and inventory>=0
        closed = bqty==sqty and chronology_valid and end is not None and end>=first
        all_fills = buys+sells
        fees = sum((D(f["commission"]) for f in all_fills),D(0)) if all(
            f["commission"] is not None for f in all_fills) else None
        rows.append(dict(lifecycle_id=cycle["lifecycle_id"], symbol=cycle["symbol"],
            strategy=cycle["strategy"], strategy_family=family or "UNATTRIBUTED",
            status="CLOSED" if closed else "INCOMPLETE_OR_UNVERIFIED",
            bought_quantity=str(bqty), sold_quantity=str(sqty),
            first_buy=first.isoformat(), last_sell=end.isoformat() if end else None,
            volume_weighted_entry=str(cost/bqty),
            volume_weighted_exit=str(proceeds/sqty) if closed else None,
            holding_seconds=(end-first).total_seconds() if closed else None,
            entry_fill_count=len(buys), exit_fill_count=len(sells),
            gross_pnl=str(proceeds-cost) if closed else None,
            recorded_commissions=str(fees) if fees is not None else None,
            net_pnl=str(proceeds-cost-fees) if closed and fees is not None else None,
            exit_reasons=sorted({str(o.get("reason")) for o in cycle["orders"]
                                 if o["side"]=="SELL" and o["fills"]}),
            inventory_replay=build_inventory_replay(cycle),
            stop_liquidation={key:cycle.get(key) for key in (
                'stop_fill_count','first_stop_fill','last_stop_fill',
                'first_stop_fill_to_last_stop_fill_ms',
                'recorded_net_quantity_after_first_stop_timestamp','recorded_stop_slippage_usd')},
            entry_risk_evidence=[{key:o.get(key) for key in ('order_id','quantity','filled_quantity',
                'limit_price','structural_stop_price','recorded_risk_dollars','created_at','controlled_depth_at_dispatch')}
                for o in cycle['orders'] if o['side']=='BUY' and o['fills']],
            evidence={}))
    return rows


def _observe_quotes(root, rows, trigger_study=None):
    research = root / "localappdata" / "AtlasResearch"
    paths = sorted(research.glob("daily-research-*/journal/events-*.jsonl"))
    if (len(paths)>4096 or any(p.resolve()!=p for p in paths)
            or sum(p.stat().st_size for p in paths)>MAX_JOURNAL_BYTES):
        raise ValueError("RESEARCH_JOURNAL_BOUND")
    by_symbol = defaultdict(list)
    for row in rows:
        for order in row["entry_risk_evidence"]:
            order["entry_depth_review"] = init_entry_depth(order)
        if row["status"]=="CLOSED":
            by_symbol[row["symbol"]].append((row,_stamp(row["first_buy"]),_stamp(row["last_sell"])))
    if trigger_study is not None:
        trigger_study.prepare()
    malformed = quotes = study_quotes = 0
    for path in paths:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    event=json.loads(line)
                    if event.get("kind")!="MARKET_EVENT":
                        continue
                    payload=event.get("payload",{})
                    if payload.get("event_type")!="QUOTE":
                        continue
                    symbol = payload.get("symbol")
                    study_symbol = trigger_study is not None and trigger_study.observes_symbol(symbol)
                    if symbol not in by_symbol and not study_symbol:
                        continue
                    at=_stamp(payload["timestamp"])
                    q=payload["payload"]
                    bid,ask=D(q["bid"]),D(q["ask"])
                    if not bid.is_finite() or not ask.is_finite() or not 0<bid<=ask:
                        raise ValueError("invalid quote")
                except (ValueError,KeyError,TypeError,ArithmeticError):
                    malformed+=1
                    continue
                if study_symbol:
                    trigger_study.observe(symbol, at, bid, payload.get("received_timestamp"), ask=ask)
                    study_quotes += 1
                if symbol in by_symbol:
                    quotes += 1
                for row,start,end in by_symbol.get(symbol, ()):
                    for order in row["entry_risk_evidence"]:
                        observe_entry_depth(order, at, q, payload.get("received_timestamp"))
                    if start-PRE_ENTRY<=at<start:
                        field, price = "pre_entry_ask",ask
                    elif start<=at<=end:
                        field, price = "holding_bid",bid
                        observe_replay_quote(row, at, bid, ask, payload.get("received_timestamp"), bid_size=q.get("bid_size"))
                        observe_stop_liquidation_quote(row, at, q, payload.get('received_timestamp'))
                    elif end<at<=end+POST_EXIT:
                        field, price = "post_exit_bid",bid
                    else:
                        continue
                    stats=row["evidence"].setdefault(field,{"count":0,"min":str(price),"max":str(price)})
                    stats["count"]+=1
                    stats["min"]=str(min(D(stats["min"]),price))
                    stats["max"]=str(max(D(stats["max"]),price))
    for row in rows:
        for order in row["entry_risk_evidence"]:
            finish_entry_depth(order)
            if row["status"] != "CLOSED":
                order["entry_depth_review"]["status"] = "LIFECYCLE_NOT_VERIFIED_CLOSED"
        finish_replay(row)
        # Absence of recorded stop-window quotes is unknown, not a zero-volume market.
        row["stop_liquidation"].setdefault("quote_context", None)
        held=row["evidence"].get("holding_bid")
        if held:
            entry=D(row["volume_weighted_entry"])
            row["observed_bid_excursion_per_share"]={
                "best":str(D(held["max"])-entry),"worst":str(D(held["min"])-entry)}
        else:
            row["observed_bid_excursion_per_share"]=None
        # Price comparisons are retrospective diagnostics only. Neither an
        # observed bid nor a prior ask establishes a possible fill, especially
        # with partial exits, multi-fill entries or sparse journal coverage.
        if row["status"] == "CLOSED":
            entry = D(row["volume_weighted_entry"])
            exit_price = D(row["volume_weighted_exit"])
            pre = row["evidence"].get("pre_entry_ask")
            post = row["evidence"].get("post_exit_bid")
            row["timing_review"] = dict(
                first_buy_to_last_sell_seconds=row["holding_seconds"],
                entry_minus_lowest_observed_prior_ask=str(entry-D(pre["min"])) if pre else None,
                highest_holding_bid_minus_average_exit=str(D(held["max"])-exit_price) if held else None,
                highest_post_exit_bid_minus_average_exit=str(D(post["max"])-exit_price) if post else None,
                observed_holding_bid_above_entry=(D(held["max"]) > entry) if held else None,
                scope="OBSERVED_PRICE_COMPARISONS_NOT_EXECUTABLE_COUNTERFACTUALS")
    return dict(journal_files=len(paths), relevant_quote_events=quotes, structural_study_quote_events=study_quotes, malformed_records=malformed,
                status="PARTIAL_OR_UNAVAILABLE" if not paths or malformed else "RECORDED_QUOTES_ONLY")


def review(root: Path, *, warrior_only=False) -> dict:
    root=root.resolve(strict=True)
    timing=audit(root)  # Enforce clean closed controlled PAPER ledger before any research read.
    rows=[] if warrior_only else _trade_rows(timing)
    trigger_study = None if warrior_only else TriggerFollowthrough()
    blocks=_read_capture(root, rows, trigger_study)
    report=dict(scope="CONTROLLED_NATIVE_STRATEGY_REVIEW_V1",
        warrior_entry_diagnostics=blocks, execution_authorized=False, policy_changes_applied=False)
    report["durable_gateway_rejections"] = timing["durable_gateway_rejections"]
    if warrior_only:
        return report
    coverage=_observe_quotes(root,rows,trigger_study)
    groups=defaultdict(list)
    for row in rows:
        groups[(row["strategy"],row["strategy_family"])].append(row)
    replay_summary = summarize_replays(rows)
    report.update(trades=rows,market_evidence=coverage,
        loss_evidence=summarize_loss_evidence(rows),
        trigger_followthrough=trigger_study.report(),
        exit_reference_replay=replay_summary,
        defensive_reference_review=defensive.summarize(rows),
        exit_allocation_review=review_allocations(timing, rows),
        entry_depth_review=summarize_entry_depth(rows),
        strategy_baseline=build_strategy_baseline(root, rows, blocks, replay_summary),by_strategy=[
        dict(strategy=key[0],family=key[1],filled_lifecycles=len(items),
             closed_lifecycles=sum(row["status"]=="CLOSED" for row in items),
             known_net_pnl=(str(sum((D(row["net_pnl"]) for row in items if row["net_pnl"] is not None),D(0)))
                            if any(row["net_pnl"] is not None for row in items) else None),
             known_net_count=sum(row["net_pnl"] is not None for row in items),
             wins=sum(row["net_pnl"] is not None and D(row["net_pnl"])>0 for row in items),
             losses=sum(row["net_pnl"] is not None and D(row["net_pnl"])<0 for row in items))
        for key,items in sorted(groups.items())],
        limitations=["Quote extrema are observed prices, not hypothetical executable fills or promised profit.",
            "Legacy bid excursions use final weighted entry; inventory intervals use only prior fills and current recorded quantity. Marks ignore queue priority.",
            "Position observations require an exact lifecycle, symbol and holding interval match; unmatched rows remain unassigned.",
            "Structural exit reference replay freezes the first eligible observation per stable-inventory interval and compares only with its next sell group.",
            "Entry risk evidence is recorded metadata, not an aggregate risk guarantee; signed stop slippage is the recorded fill measure.",
            "STOP quote-size and source-to-receipt statistics are observations, not a reconstruction of executable depth, process delay or fill capacity.",
            "Pre-creation depth comparisons use strictly prior source and receipt timestamps; they are not proof of strategy consumption or executable size.",
            "Missing recorded commissions or missing quote windows remain unknown; no policy is trained or promoted."])
    return report


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root",required=True,type=Path)
    parser.add_argument("--warrior-only",action="store_true")
    args=parser.parse_args()
    try:
        print(json.dumps(review(args.root,warrior_only=args.warrior_only),indent=2))
        return 0
    except (OSError,ValueError,TypeError,KeyError,sqlite3.Error,ArithmeticError) as exc:
        print("STRATEGY_REVIEW_UNVERIFIED="+type(exc).__name__)
        return 1


if __name__=="__main__":
    raise SystemExit(main())

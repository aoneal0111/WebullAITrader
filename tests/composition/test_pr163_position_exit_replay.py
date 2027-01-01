"""Read-only structural-reference replay: no hindsight-selected marks or fills."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
import json
import sqlite3

from app.strategies.warrior_momentum.position_strategy_review import select_research_trail_reference
from tools.atlas_pr163_position_exit_replay import (
    build_inventory_replay, consider_position_snapshot, observe_replay_quote,
    observe_stop_liquidation_quote, finish_replay, summarize_replays,
)
from tools.atlas_pr163_strategy_review import review
from tests.composition.test_pr163_scalper_fill_audit import fixture

T0=datetime(2026,12,28,14,30,tzinfo=UTC)


def stamp(ms):
    return T0+timedelta(milliseconds=ms)


def structure(family="CONTINUATION", stop="10.05", trigger="10.10", **changes):
    values=dict(strategy=family, episode="episode-"+family, state="DETECTED",
        structural_stop=stop, trigger=trigger, bid_confirmed=True, tighter_structure_observed=True)
    values.update(changes)
    return values


def snapshot(ms=20, structures=None, **changes):
    values=dict(policy="POSITION_STRATEGY_OBSERVATION_V1",authority="OBSERVATION_ONLY",
        lifecycle_id="QUICK_SCALPER|TEST|x",symbol="TEST",cutoff=stamp(ms).isoformat(),
        confirmed_quantity=10,average_entry="10",existing_stop="9.90",bid="10.20",ask="10.21",
        quote_fresh=True,finding="TIGHTER_STRUCTURE_OBSERVED",original_invalidation_observed=False,
        current_structures=[structure()] if structures is None else structures,
        detector_coverage=[])
    values.update(changes)
    return values


def row(**changes):
    values=dict(lifecycle_id="QUICK_SCALPER|TEST|x",symbol="TEST",status="CLOSED",
        entry_fill_count=1,exit_fill_count=1,bought_quantity="10",sold_quantity="10",
        volume_weighted_entry="10",volume_weighted_exit="10",
        first_buy=stamp(10).isoformat(),last_sell=stamp(150).isoformat(),evidence={})
    values.update(changes)
    return values


def test_predeclared_reference_requires_room_and_never_loosens_stop():
    result=select_research_trail_reference(snapshot(structures=[
        structure("a","10.01"),structure("b","10.08"),
        structure("unconfirmed","10.09",bid_confirmed=False),
        structure("too_close","10.199","10.20"),
        structure("below_entry","9.99"),
        structure("higher_but_invalid","10.11","10.10"),
    ]))
    assert result["strategy"]=="b" and result["reference"]=="10.08"
    assert result["alternatives"]==2
    assert result["authority"]=="OBSERVATION_ONLY"
    assert select_research_trail_reference(snapshot(quote_fresh=False)) is None
    assert select_research_trail_reference(snapshot(original_invalidation_observed=True)) is None
    assert select_research_trail_reference(snapshot(existing_stop="10.06")) is None
    assert select_research_trail_reference(snapshot(ask="10.40")) is None
    assert select_research_trail_reference(snapshot(bid="NaN")) is None


def test_replay_freezes_earliest_proposal_and_earliest_strict_later_crossing():
    trade=row()
    consider_position_snapshot(trade,snapshot(80,structures=[structure("LATER","10.08")]))
    consider_position_snapshot(trade,snapshot(20))
    for ms,bid in [(100,"9.99"),(20,"9.95"),(15,"9.90"),(60,"10.04"),(150,"9.90"),(160,"9.80"),(45,"10.15")]:
        observe_replay_quote(trade,stamp(ms),D(bid),D(bid)+D(".01"))
    finish_replay(trade)
    replay=trade["evidence"]["exit_reference_replay"]
    assert replay["proposal"]["reference"]=="10.05"
    assert replay["first_crossing"]["source_timestamp"]==stamp(60).isoformat()
    assert replay["quote_events_after_proposal"]==3
    assert replay["observed_crossing_bid_minus_recorded_exit"]=="0.04"
    assert replay["comparison"]=="HIGHER_BID_MARK"
    assert replay["scope"]=="SOURCE_TIME_PRICE_MARKS_ONLY_NOT_EXECUTABLE_FILLS"


def test_replay_excludes_partial_wrong_lineage_and_outside_holding_interval():
    for trade,position in [
        (row(exit_fill_count=2),snapshot()),
        (row(),snapshot(confirmed_quantity=5)),
        (row(),snapshot(lifecycle_id="different")),
        (row(),snapshot(symbol="OTHER")),
        (row(),snapshot(average_entry="9.99")),
        (row(),snapshot(10)),
        (row(),snapshot(150)),
    ]:
        consider_position_snapshot(trade,position)
        finish_replay(trade)
        assert "exit_reference_replay" not in trade["evidence"]
        assert trade["exit_reference_replay_status"] in {"UNSUPPORTED_FILL_GEOMETRY","NO_QUALIFYING_PROPOSAL"}


def test_missing_crossing_and_ambiguous_price_do_not_produce_comparison():
    trade=row()
    consider_position_snapshot(trade,snapshot())
    finish_replay(trade)
    assert trade["exit_reference_replay_status"]=="NO_POST_PROPOSAL_QUOTES"
    observe_replay_quote(trade,stamp(50),D("10.15"),D("10.16"))
    finish_replay(trade)
    assert trade["exit_reference_replay_status"]=="NO_OBSERVED_CROSSING"
    observe_replay_quote(trade,stamp(80),D("10.04"),D("10.05"))
    observe_replay_quote(trade,stamp(80),D("10.03"),D("10.04"))
    finish_replay(trade)
    assert trade["exit_reference_replay_status"]=="AMBIGUOUS_FIRST_CROSSING"
    assert "comparison" not in trade["evidence"]["exit_reference_replay"]
    other=row()
    consider_position_snapshot(other,snapshot())
    consider_position_snapshot(other,snapshot(structures=[structure("alternative","10.06")]))
    finish_replay(other)
    assert other["exit_reference_replay_status"]=="AMBIGUOUS_PROPOSAL_AT_CUTOFF"


def test_closed_session_review_joins_actual_ledger_and_replays_source_time(tmp_path):
    root,ledger,_=fixture(tmp_path)
    forward=root/"db"/"forward-capture.sqlite3"
    with sqlite3.connect(forward) as db:
        db.execute("CREATE TABLE capture_records(record_type,symbol,timestamp,payload_json)")
        for position in (snapshot(80,structures=[structure("LATER","10.08")]),snapshot(20)):
            db.execute("INSERT INTO capture_records VALUES (?,?,?,?)",("DECISION","TEST",
                position["cutoff"],json.dumps({"position_strategy_observation":position})))
    journal=root/"localappdata"/"AtlasResearch"/"daily-research-fixture"/"journal"
    journal.mkdir(parents=True)
    file=journal/"events-00001.jsonl"
    events=[]
    for ms,bid,ask in [(100,"9.99","10.00"),(20,"9.95","9.96"),
                        (60,"10.04","10.05"),(160,"9.80","9.81")]:
        events.append(dict(kind="MARKET_EVENT",payload=dict(event_type="QUOTE",symbol="TEST",
            timestamp=stamp(ms).isoformat(),payload=dict(bid=bid,ask=ask))))
    file.write_text("\n".join(map(json.dumps,events)),encoding="utf-8")
    originals={p:p.read_bytes() for p in (ledger,forward,file)}
    result=review(root)
    assert result["trades"][0]["exit_reference_replay_status"]=="OBSERVED_FIRST_CROSSING"
    report=result["exit_reference_replay"]
    assert report["by_proposed_family"]["CONTINUATION"]["HIGHER_BID_MARK"]==1
    assert report["execution_authorized"] is False and report["policy_changes_applied"] is False
    assert all(p.read_bytes()==data for p,data in originals.items())


def test_summary_never_promotes_a_family():
    trade=row()
    consider_position_snapshot(trade,snapshot())
    observe_replay_quote(trade,stamp(50),D("9.95"),D("9.96"))
    finish_replay(trade)
    report=summarize_replays([trade])
    assert report["by_proposed_family"]["CONTINUATION"]["LOWER_BID_MARK"]==1
    assert report["policy_changes_applied"] is False


def _cycle(buys, sells):
    def order(side, fills):
        return dict(symbol="TEST", side=side, filled_quantity=str(sum((D(q) for _,q,p in fills),D(0))),
            fills=[dict(time=stamp(ms).isoformat(),quantity=q,price=p) for ms,q,p in fills])
    return dict(lifecycle_id="QUICK_SCALPER|TEST|x",symbol="TEST",
        orders=[order("BUY", buys),order("SELL", sells)])


def test_multiple_stable_inventory_periods_never_use_future_fill_cost_basis():
    cycle=_cycle([(10,"4","9.90"),(40,"6","10.10")],[(100,"3","10.03"),(150,"7","9.95")])
    trade=row(entry_fill_count=2,exit_fill_count=2,volume_weighted_entry="10.02",
        inventory_replay=build_inventory_replay(cycle))
    intervals=trade["inventory_replay"]["intervals"]
    assert [(D(i["quantity"]),D(i["average_entry"])) for i in intervals]==[(D(4),D("9.90")),(D(10),D("10.02")),(D(7),D("10.02"))]
    # Future average or quantity and exact fill-time observations are not evidence.
    consider_position_snapshot(trade,snapshot(15,confirmed_quantity=10,average_entry="10.02"))
    consider_position_snapshot(trade,snapshot(40,confirmed_quantity=10,average_entry="10.02"))
    for position in (snapshot(110,confirmed_quantity=7,average_entry="10.02"),
                     snapshot(50,confirmed_quantity=10,average_entry="10.02"),
                     snapshot(20,confirmed_quantity=4,average_entry="9.90")):
        consider_position_snapshot(trade,position)
    for ms,bid in [(120,"10.02"),(40,"9.00"),(110,"9.00"),(60,"10.04"),
                   (100,"9.00"),(30,"10.04"),(150,"9.00")]:
        observe_replay_quote(trade,stamp(ms),D(bid),D(bid)+D(".01"))
    finish_replay(trade)
    assert intervals[0]["exit_reference_replay_status"]=="OBSERVED_CROSSING_BEFORE_BUY_FILL"
    assert intervals[0]["exit_reference_replay"]["proposal_cutoff"]==stamp(20).isoformat()
    assert "comparison" not in intervals[0]["exit_reference_replay"]
    second=intervals[1]["exit_reference_replay"]
    assert second["first_crossing"]["source_timestamp"]==stamp(60).isoformat()
    assert D(second["observed_crossing_bid_minus_recorded_exit"])==D(".01")
    assert second["comparison_scope"]=="NEXT_RECORDED_SELL_GROUP_ONLY"
    third=intervals[2]["exit_reference_replay"]
    assert third["first_crossing"]["source_timestamp"]==stamp(120).isoformat()
    assert D(third["observed_crossing_bid_minus_recorded_exit"])==D(".07")
    assert intervals[1]["quote_marks"]["count"]==1
    assert D(intervals[1]["quote_marks"]["best_open_gross_bid_mark"])==D(".20")
    assert intervals[2]["quote_marks"]["count"]==2  # proposal-time mark, not a crossing
    summary=summarize_replays([trade])
    assert summary["interval_statuses"]=={"OBSERVED_CROSSING_BEFORE_BUY_FILL":1,"OBSERVED_FIRST_CROSSING":2}
    assert summary["by_interval_proposed_family"]["CONTINUATION"]["HIGHER_BID_MARK"]==2
    assert summary["execution_authorized"] is False


def test_reentry_after_partial_exit_uses_remaining_cost_and_flat_gaps_are_excluded():
    cycle=_cycle([(10,"4","10"),(40,"2","12"),(90,"1","8")],
                 [(25,"2","11"),(80,"4","11"),(150,"1","9")])
    replay=build_inventory_replay(cycle)
    assert replay["status"]=="VERIFIED_CLOSED_INVENTORY"
    periods=replay["intervals"]
    assert [(D(i["quantity"]),D(i["average_entry"])) for i in periods]==[
        (D(4),D(10)),(D(2),D(10)),(D(4),D(11)),(D(1),D(8))]
    trade=row(entry_fill_count=3,exit_fill_count=3,inventory_replay=replay)
    observe_replay_quote(trade,stamp(85),D("999"),D("1000"))
    consider_position_snapshot(trade,snapshot(85,confirmed_quantity=1,average_entry="8"))
    finish_replay(trade)
    assert all(i["quote_marks"] is None for i in periods)
    assert trade["exit_reference_replay_status"]=="NO_QUALIFYING_PROPOSAL"


def test_same_direction_fill_group_exact_vwap_and_opposite_direction_tie_refused():
    cycle=_cycle([(10,"4","9"),(10,"6","11")],[(150,"4","10"),(150,"6","12")])
    inventory=build_inventory_replay(cycle)
    assert len(inventory["intervals"])==1
    interval=inventory["intervals"][0]
    assert D(interval["average_entry"])==D("10.2")
    assert D(interval["next_fill_vwap"])==D("11.2")
    ambiguous=build_inventory_replay(_cycle([(10,"4","9"),(40,"6","11")],
                                               [(40,"4","10"),(150,"6","12")]))
    assert ambiguous=={"status":"AMBIGUOUS_MIXED_SIDE_FILL_TIMESTAMP","intervals":[]}
    incomplete=_cycle([(10,"4","9")],[(150,"4","10")])
    incomplete["orders"][0]["filled_quantity"]="5"
    assert build_inventory_replay(incomplete)["status"]=="INCOMPLETE_FILL_EVIDENCE"


def test_closed_multi_fill_report_reconciles_intervals_and_stop_evidence_read_only(tmp_path):
    root,ledger,_=fixture(tmp_path)
    with sqlite3.connect(ledger) as db:
        for key,raw in db.execute("SELECT order_id,payload FROM orders").fetchall():
            order=json.loads(raw)
            if key=="b":
                order["request"]["limit_price"]="10.10"
                order["request"]["structural_stop_price"]="9.90"
                order["request"]["metadata"]["risk_dollars"]="2"
                fills=[(10,"4","9.90"),(40,"6","10.10")]
            else:
                order["request"]["order_type"]="STOP"
                fills=[(100,"3","10.03"),(150,"7","9.95")]
            order["fills"]=[dict(timestamp=stamp(ms).isoformat(),quantity=q,price=p,
                commission="0",slippage="0.02") for ms,q,p in fills]
            order["updated_at"]=order["fills"][-1]["timestamp"]
            db.execute("UPDATE orders SET payload=? WHERE order_id=?",(json.dumps(order),key))
    forward=root/"db"/"forward-capture.sqlite3"
    with sqlite3.connect(forward) as db:
        db.execute("CREATE TABLE capture_records(record_type,symbol,timestamp,payload_json)")
        for position in (snapshot(50,confirmed_quantity=10,average_entry="10.02"),
                         snapshot(110,confirmed_quantity=7,average_entry="10.02")):
            db.execute("INSERT INTO capture_records VALUES (?,?,?,?)",("DECISION","TEST",
                position["cutoff"],json.dumps({"position_strategy_observation":position})))
    journal=root/"localappdata"/"AtlasResearch"/"daily-research-fixture"/"journal"
    journal.mkdir(parents=True)
    file=journal/"events-00001.jsonl"
    file.write_text("\n".join(json.dumps(dict(kind="MARKET_EVENT",payload=dict(event_type="QUOTE",
        symbol="TEST",timestamp=stamp(ms).isoformat(),payload=dict(bid=bid,ask="10.20"))))
        for ms,bid in [(60,"10.04"),(120,"10.02")]),encoding="utf-8")
    originals={p:p.read_bytes() for p in (ledger,forward,file)}
    report=review(root)
    trade=report["trades"][0]
    assert trade["entry_fill_count"]==trade["exit_fill_count"]==2
    assert D(trade["net_pnl"])==D("-.46")
    assert trade["inventory_replay"]["status"]=="VERIFIED_CLOSED_INVENTORY"
    assert len(trade["inventory_replay"]["intervals"])==3
    assert trade["stop_liquidation"]["first_stop_fill_to_last_stop_fill_ms"]==50
    assert D(trade["stop_liquidation"]["recorded_net_quantity_after_first_stop_timestamp"])==D(7)
    assert D(trade["stop_liquidation"]["recorded_stop_slippage_usd"])==D(".20")
    assert trade["entry_risk_evidence"][0]["recorded_risk_dollars"]=="2"
    assert report["exit_reference_replay"]["interval_statuses"]["OBSERVED_FIRST_CROSSING"]==2
    assert all(p.read_bytes()==value for p,value in originals.items())


def test_stop_quote_context_distinguishes_recorded_size_from_remaining_inventory():
    trade=row(entry_fill_count=2,exit_fill_count=2,
        inventory_replay=build_inventory_replay(_cycle([(10,"4","9.90"),(40,"6","10.10")],
                                                      [(100,"3","10.03"),(150,"7","9.95")])),
        stop_liquidation=dict(first_stop_fill=stamp(100).isoformat(),last_stop_fill=stamp(150).isoformat()))
    for ms,size,receipt_ms in [(90,"1",90),(100,"1",101),(110,"2",115),(120,"9",140),
                               (130,"0",None),(140,None,139),(150,"3",150),(160,"1",160)]:
        observe_stop_liquidation_quote(trade,stamp(ms),{"bid_size":size},
            stamp(receipt_ms).isoformat() if receipt_ms is not None else None)
    context=trade["stop_liquidation"]["quote_context"]
    assert context["observed_quote_events"]==6
    assert context["known_bid_size_events"]==5
    assert context["missing_or_invalid_bid_size_events"]==1
    assert context["zero_bid_size_events"]==1
    assert context["compared_to_remaining_events"]==3
    assert context["bid_size_below_remaining_events"]==2
    assert context["sell_fill_boundary_size_events"]==2
    assert context["boundary_bid_size_below_both_events"]==1
    assert context["boundary_bid_size_below_pre_only_events"]==1
    assert context["boundary_bid_size_at_least_pre_events"]==0
    assert context["known_source_to_receipt_events"]==4
    assert context["missing_or_invalid_source_to_receipt_events"]==2
    assert context["maximum_source_to_receipt_ms"]==20
    assert context["max_bid_size"]=="9"
    assert context["scope"]=="OBSERVED_TOP_OF_BOOK_AND_PROVIDER_RECEIPT_NOT_FILL_CAPACITY"


def test_all_families_compete_from_same_cutoff_without_later_hindsight():
    trade=row()
    consider_position_snapshot(trade,snapshot(80,structures=[structure("LATER","10.08")]))
    consider_position_snapshot(trade,snapshot(20,structures=[
        structure("TIGHT","10.08"),structure("WIDE","10.02"),
        structure("WIDE","10.01",episode="second"),
        structure("UNCONFIRMED","10.09",bid_confirmed=False),
    ]))
    for ms,bid in [(20,"9.99"),(30,"10.07"),(60,"10.15"),(80,"10.01"),(150,"9.90")]:
        observe_replay_quote(trade,stamp(ms),D(bid),D(bid)+D(".01"))
    finish_replay(trade)
    interval=trade["inventory_replay"]["intervals"][0]
    families=interval["family_reference_replays"]
    assert set(families)=={"TIGHT","WIDE"}
    assert families["WIDE"]["proposal"]["reference"]=="10.02"
    assert families["TIGHT"]["first_crossing"]["source_timestamp"]==stamp(30).isoformat()
    assert families["WIDE"]["first_crossing"]["source_timestamp"]==stamp(80).isoformat()
    assert all(r["proposal_cutoff"]==stamp(20).isoformat() for r in families.values())
    summary=summarize_replays([trade])["same_cutoff_family_competition"]
    assert summary["intervals"]=={"MULTIPLE_FAMILIES":1}
    assert summary["by_family"]["WIDE"]["PAIRED_VS_SELECTED_LOWER_MARK"]==1
    assert summary["by_family"]["WIDE"]["distinct_lifecycles"]==1


def test_same_cutoff_disagreement_excludes_family_comparison():
    trade=row()
    consider_position_snapshot(trade,snapshot(structures=[structure("TIGHT","10.08"),structure("WIDE","10.02")]))
    consider_position_snapshot(trade,snapshot(structures=[structure("TIGHT","10.08"),structure("OTHER","10.02")]))
    observe_replay_quote(trade,stamp(30),D("10.01"),D("10.02"))
    finish_replay(trade)
    assert trade["exit_reference_replay_status"]=="OBSERVED_FIRST_CROSSING"
    families=trade["inventory_replay"]["intervals"][0]["family_reference_replays"]
    assert all(r["status"]=="AMBIGUOUS_PROPOSAL_AT_CUTOFF" for r in families.values())
    summary=summarize_replays([trade])["same_cutoff_family_competition"]
    assert summary["intervals"]=={"AMBIGUOUS_CUTOFF":1}
    assert summary["by_family"]=={}


def test_family_no_crossing_is_not_a_loss_or_paired_result():
    trade=row()
    consider_position_snapshot(trade,snapshot(structures=[structure("TIGHT","10.08"),structure("WIDE","10.02")]))
    observe_replay_quote(trade,stamp(30),D("10.07"),D("10.08"))
    finish_replay(trade)
    summary=summarize_replays([trade])["same_cutoff_family_competition"]
    assert summary["by_family"]["WIDE"]["NO_OBSERVED_CROSSING"]==1
    assert not any(key.startswith("PAIRED") for key in summary["by_family"]["WIDE"])


def test_family_crossing_before_additional_buy_is_not_a_sell_comparison():
    trade=row(inventory_replay=build_inventory_replay(_cycle(
        [(10,"5","10"),(100,"5","10")],[(150,"10","10")])))
    consider_position_snapshot(trade,snapshot(20,confirmed_quantity=5,
        structures=[structure("TIGHT","10.08"),structure("WIDE","10.02")]))
    observe_replay_quote(trade,stamp(30),D("10.01"),D("10.02"))
    finish_replay(trade)
    summary=summarize_replays([trade])["same_cutoff_family_competition"]
    assert summary["by_family"]["WIDE"]["OBSERVED_CROSSING_BEFORE_BUY_FILL"]==1
    assert not any(key.startswith("PAIRED") for key in summary["by_family"]["WIDE"])


def test_offline_explains_blocked_protection_references_without_mutation():
    cases = [
        (dict(quote_fresh=False), "FRESH_QUOTE_NOT_CONFIRMED"),
        (dict(original_invalidation_observed=True), "ORIGINAL_STRUCTURE_INVALIDATED"),
        (dict(finding="NO_CURRENT_CONTINUATION_EVIDENCE"), "NO_CURRENT_CONTINUATION_EVIDENCE"),
        (dict(finding="CURRENT_CONTINUATION_EVIDENCE"), "CURRENT_CONTINUATION_EVIDENCE"),
        (dict(finding="BID_AT_OR_BELOW_EXISTING_STOP"), "BID_AT_OR_BELOW_EXISTING_STOP"),
        (dict(structures=[structure(stop="9.95")]), "STRUCTURAL_STOP_BELOW_ENTRY"),
        (dict(structures=[structure(stop="10.195",trigger="10.20")]), "INSUFFICIENT_BID_BUFFER"),
        (dict(structures=[structure(bid_confirmed=False)]), "NO_CONFIRMED_TIGHTER_STRUCTURE"),
        (dict(structures=[structure(stop="10.15",trigger="10.10")]), "INVALID_STRUCTURE_GEOMETRY"),
        (dict(confirmed_quantity=9), "RECORDED_QUANTITY_MISMATCH"),
        (dict(average_entry="10.01"), "RECORDED_COST_BASIS_MISMATCH"),
        (dict(ms=150), "OUTSIDE_STRICT_INVENTORY_INTERVAL"),
        (dict(policy="UNKNOWN"), "UNVERIFIED_SNAPSHOT_SCHEMA"),
    ]
    for changes, expected in cases:
        trade = row()
        observation = snapshot(**changes)
        before = json.dumps(observation, sort_keys=True)
        assert consider_position_snapshot(trade, observation) == expected
        finish_replay(trade)
        assert "exit_reference_replay" not in trade["evidence"]
        assert json.dumps(observation, sort_keys=True) == before
    trade = row()
    assert consider_position_snapshot(trade, snapshot()) == "ELIGIBLE_REFERENCE_OBSERVATION"


def test_review_reports_reference_blocks_only_for_matched_closed_inventory(tmp_path):
    root,_,_=fixture(tmp_path)
    capture=root/"db"/"forward-capture.sqlite3"
    observations=[
        snapshot(20, quote_fresh=False),
        snapshot(30, structures=[structure(stop="9.95")]),
        snapshot(40),
        snapshot(50, lifecycle_id="OTHER"),
    ]
    with sqlite3.connect(capture) as db:
        db.execute("CREATE TABLE capture_records(record_type,symbol,timestamp,payload_json)")
        for item in observations:
            db.execute("INSERT INTO capture_records VALUES (?,?,?,?)",
                ("DECISION","TEST",item["cutoff"],
                 json.dumps({"position_strategy_observation":item})))
    before = capture.read_bytes()
    report=review(root)
    diagnostic=report["warrior_entry_diagnostics"]["protection_reference_diagnostics"]
    expected={"FRESH_QUOTE_NOT_CONFIRMED":1,"STRUCTURAL_STOP_BELOW_ENTRY":1,
              "ELIGIBLE_REFERENCE_OBSERVATION":1}
    assert diagnostic["statuses"] == expected
    assert next(iter(diagnostic["by_entry_family"].values())) == expected
    assert report["trades"][0]["evidence"]["position_strategy_observations"]["reference_review_statuses"] == expected
    assert report["warrior_entry_diagnostics"]["position_observations_unmatched"] == 1
    assert report["policy_changes_applied"] is False
    assert capture.read_bytes() == before


def test_quantity_mismatch_details_compare_adjacent_fill_boundaries():
    from tools.atlas_pr163_position_exit_replay import quantity_mismatch_details
    trade=row()
    trade["inventory_replay"]={"status":"VERIFIED_CLOSED_INVENTORY","intervals":[
        dict(start=stamp(10).isoformat(),end=stamp(25).isoformat(),
             quantity="10",average_entry="10",next_fill_side="SELL",
             next_fill_quantity="4",next_fill_vwap="10.10",quote_marks=None),
        dict(start=stamp(25).isoformat(),end=stamp(150).isoformat(),
             quantity="6",average_entry="10",next_fill_side="SELL",
             next_fill_quantity="6",next_fill_vwap="10.10",quote_marks=None)]}
    before=snapshot(24,confirmed_quantity=6)
    after=snapshot(26,confirmed_quantity=10)
    assert consider_position_snapshot(trade,before)=="RECORDED_QUANTITY_MISMATCH"
    assert consider_position_snapshot(trade,after)=="RECORDED_QUANTITY_MISMATCH"
    earlier=quantity_mismatch_details(trade,before)
    later=quantity_mismatch_details(trade,after)
    assert earlier["adjacent_quantity_matches"]==["NEXT_RECORDED_INVENTORY"]
    assert later["adjacent_quantity_matches"]==["PRIOR_RECORDED_INVENTORY"]
    assert earlier["signed_quantity_difference"]=="-4"
    assert later["signed_quantity_difference"]=="4"
    assert earlier["seconds_before_next_fill"]==.001
    assert later["seconds_after_previous_fill"]==.001
    assert quantity_mismatch_details(trade,snapshot(25,confirmed_quantity=6)) is None

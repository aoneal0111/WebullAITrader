"""Recorded reference study must never infer a fill or future-selected setup."""
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from tools.atlas_pr163_trigger_followthrough import TriggerFollowthrough, POLICY, REASON
from tools.atlas_pr163_strategy_review import review
from tests.composition.test_pr163_scalper_fill_audit import fixture

T0 = datetime(2026,12,28,14,30,tzinfo=UTC)


def at(seconds=0):
    return T0+timedelta(seconds=seconds)


def observation(seconds=0, family="BREAKOUT", trigger="10.10", stop="9.90"):
    decision=dict(session="REGULAR", evaluation_timestamp=at(seconds).isoformat(),
                  quote_timestamp=at(seconds-.1).isoformat(), observation=dict(bid="10",ask="10.01"))
    proposal=dict(strategy=family, technical_signal=True, reasons=[REASON],
                  structural_trigger=trigger, structural_stop=stop)
    competition=dict(policy=POLICY, authority="OBSERVATION_ONLY", result="TECHNICAL_FALLBACK",
                     bid="10", ask="10.01", candidates=[proposal])
    decision["strategy_competition"]=competition
    return decision, competition, proposal


def add(study, seconds=0, symbol="TEST", **kw):
    study.consider(symbol,*observation(seconds,**kw))


def quote(study, seconds, bid, receipt=None, symbol="TEST"):
    study.observe(symbol,at(seconds),D(bid),at(seconds+.1).isoformat() if receipt is None else receipt)


def test_frozen_first_cutoff_and_later_quote_boundaries():
    study=TriggerFollowthrough()
    add(study,30,trigger="10.30")
    add(study,0)
    add(study,20,trigger="10.02")
    study.prepare()
    quote(study,-1,"11")
    quote(study,0,"11")
    quote(study,1,"10.04")
    quote(study,2,"10.11")
    quote(study,3,"9.88")
    quote(study,301,"12")
    quote(study,4,"99",receipt=at(8).isoformat())  # stale
    quote(study,5,"99",receipt="")
    quote(study,6,"99",receipt=at(5).isoformat())
    quote(study,7,"99",symbol="OTHER")
    report=study.report()
    assert report["sample_count"]==1
    sample=report["samples"][0]
    assert sample["status"]=="BOTH_REFERENCES_OBSERVED"
    assert sample["reference"]["structural_trigger"]=="10.10"
    assert sample["max_bid"]=="10.11"
    assert sample["first_trigger_source_timestamp"]==at(2).isoformat()
    assert sample["first_stop_source_timestamp"]==at(3).isoformat()
    assert sample["invalid_receipt_events"]==3
    assert sample["quote_events"]==3


def test_ambiguous_earliest_cutoff_never_chooses_best_geometry():
    study=TriggerFollowthrough()
    add(study,0)
    add(study,0,trigger="10.30")
    add(study,1)
    study.prepare()
    quote(study,2,"10.50")
    assert study.report()["statuses"]=={"AMBIGUOUS_EARLIEST_CUTOFF":1}


def test_missing_legacy_timestamp_and_mismatched_geometry_stay_unknown():
    study=TriggerFollowthrough()
    decision,competition,proposal=observation()
    del decision["evaluation_timestamp"]
    study.consider("TEST",decision,competition,proposal)
    add(study,trigger="9.99")
    add(study,stop="10")
    add(study,stop="10.20")
    decision,competition,proposal=observation()
    competition["bid"]="9.99"
    study.consider("TEST",decision,competition,proposal)
    decision,competition,proposal=observation()
    decision["quote_timestamp"]=at(-3).isoformat()
    study.consider("TEST",decision,competition,proposal)
    assert study.report()["sample_count"]==0
    assert study.report()["excluded_proposal_observations"]=={
        "MISSING_OR_INVALID_DECISION_EVIDENCE":1,
        "BID_ALREADY_AT_OR_ABOVE_STRUCTURAL_TRIGGER":1,
        "BID_AT_OR_BELOW_STRUCTURAL_STOP":1,
        "INVALID_STRUCTURAL_GEOMETRY":1,
        "DECISION_QUOTE_MISMATCH":1,
        "STALE_OR_FUTURE_DECISION_QUOTE":1,
    }


def test_sample_bound_never_reports_biased_partial_population():
    import tools.atlas_pr163_trigger_followthrough as m
    original=m.MAX_SAMPLES
    try:
        m.MAX_SAMPLES=2
        study=TriggerFollowthrough()
        for symbol in ("A","B","C"):
            add(study,symbol=symbol)
        assert study.report()["status"]=="SAMPLE_BOUND_EXCEEDED"
        assert study.report()["sample_count"]==0
    finally:
        m.MAX_SAMPLES=original


def test_study_includes_symbols_without_executed_orders(tmp_path):
    root,ledger,_=fixture(tmp_path)
    forward=root/"db"/"forward-capture.sqlite3"
    decision,_,_=observation()
    with sqlite3.connect(forward) as db:
        db.execute("CREATE TABLE capture_records(record_type,symbol,timestamp,payload_json)")
        db.execute("INSERT INTO capture_records VALUES (?,?,?,?)",
            ("DECISION","UNTRADED",at().isoformat(),json.dumps(decision)))
    journal=root/"localappdata"/"AtlasResearch"/"daily-research-fixture"/"journal"
    journal.mkdir(parents=True)
    event=dict(kind="MARKET_EVENT",payload=dict(event_type="QUOTE", symbol="UNTRADED",
        timestamp=at(2).isoformat(), received_timestamp=at(2.1).isoformat(),
        payload=dict(bid="10.15",ask="10.16")))
    file=journal/"events-00001.jsonl"
    file.write_text(json.dumps(event),encoding="utf-8")
    before={p:p.read_bytes() for p in (ledger,forward,file)}
    result=review(root)
    assert result["trigger_followthrough"]["statuses"]=={"TRIGGER_REFERENCE_OBSERVED":1}
    assert result["market_evidence"]["structural_study_quote_events"]==1
    assert result["market_evidence"]["relevant_quote_events"]==0
    assert result["execution_authorized"] is False
    assert all(p.read_bytes()==data for p,data in before.items())


def test_multiple_reasons_not_misidentified_as_trigger_only():
    study=TriggerFollowthrough()
    decision,competition,proposal=observation()
    proposal["reasons"].append("INSUFFICIENT_REMAINING_REWARD")
    study.consider("A", decision, competition, proposal)
    add(study,symbol="B")
    study.prepare()
    quote(study,10,"10.12",symbol="A")
    quote(study,10,"10.12",symbol="B")
    result=study.report()
    assert result["by_rejection_context"]=={
        "TRIGGER_ONLY":{"TRIGGER_REFERENCE_OBSERVED":1},
        "MULTIPLE_REASONS":{"TRIGGER_REFERENCE_OBSERVED":1},
    }
    assert all(s["seconds_to_first_recorded_trigger_mark"]==10 for s in result["samples"])


def test_quote_time_exclusions_and_first_source_mark_order():
    study=TriggerFollowthrough()
    for symbol, age in [("A",-1),("B",3),("C",20),("D",31)]:
        decision,competition,proposal=observation()
        decision["quote_timestamp"]=at(-age).isoformat()
        study.consider(symbol,decision,competition,proposal)
    for symbol in ("E","F","G"):
        add(study,symbol=symbol)
    study.prepare()
    quote(study,1,"10.20",symbol="E")
    quote(study,2,"9.80",symbol="E")
    quote(study,1,"9.80",symbol="F")
    quote(study,2,"10.20",symbol="F")
    quote(study,1,"10.20",symbol="G")
    quote(study,1,"9.80",symbol="G")
    report=study.report()
    assert report["decision_quote_timestamp_exclusions"]=={
        "SOURCE_AHEAD_OF_DECISION":1, "SOURCE_AGE_2_TO_5_SECONDS":1,
        "SOURCE_AGE_5_TO_30_SECONDS":1, "SOURCE_AGE_OVER_30_SECONDS":1}
    assert report["both_reference_source_mark_order"]=={
        "TRIGGER_MARK_EARLIER":1,"STOP_MARK_EARLIER":1,
        "SAME_SOURCE_TIMESTAMP_AMBIGUOUS":1}
    assert report["statuses"]=={"BOTH_REFERENCES_OBSERVED":3}

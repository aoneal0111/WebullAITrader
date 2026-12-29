"""Focused regressions for the closed-session offline research batch."""
from decimal import Decimal as D
from tools.atlas_pr163_stale_quote_lineage import StaleQuoteLineage
from tools.atlas_pr163_adapted_plan_review import AdaptedPlanReview
from tools import atlas_pr163_defensive_review as defense
from tools.atlas_pr163_crypto_review import review as crypto_review
from tools.atlas_pr163_exit_allocation_review import review_allocations
from tools.atlas_pr163_position_exit_replay import build_inventory_replay
from tests.composition.test_pr163_trigger_followthrough import at, observation


def test_full_session_trace_counts_not_limited_to_example_count():
    trace = StaleQuoteLineage()
    comp = dict(bid="10",ask="10.01")
    for i in range(31000):
        trace.consider("TEST",dict(observation=comp),comp,at(i+5),at(i))
    trace.prepare()
    report=trace.report()
    assert report["status"]=="RECORDED_TRACE"
    assert report["distinct_decisions"]==31000
    assert sum(report["statuses"].values())==31000
    assert report["omitted_examples"]==31000-64
    assert len(report["samples"])==64


def sample_plan(study, seconds=0, trigger="10.10", family="A"):
    decision,comp,prop=observation(seconds,family=family)
    prop.update(strict_ready=True,reasons=[],adapted_plan=dict(
        schema="ADAPTED_ENTRY_PLAN_OBSERVATION_V1",authority="OBSERVATION_ONLY",
        signal_timestamp=at(seconds).isoformat(),entry_trigger=trigger,comparison_trigger="10.08",
        adapted_stop="9.90",targets=["10.30","10.50"],risk_per_share=".20"))
    study.consider("TEST",decision,comp,prop)


def test_adapted_plan_freezes_first_and_excludes_late_receipt():
    s=AdaptedPlanReview()
    sample_plan(s,30,trigger="10.20")
    sample_plan(s)
    s.prepare()
    s.observe("TEST",at(1),D("10.11"),D("10.12"),at(1.1).isoformat())
    s.observe("TEST",at(2),D("10.32"),D("10.33"),at(8).isoformat())
    s.observe("TEST",at(3),D("9.89"),D("9.90"),at(3.1).isoformat())
    s.observe("TEST",at(4),D("10.32"),D("10.33"),at(4.1).isoformat())
    report=s.report()
    assert report["statuses"]=={"STOP_MARK_AFTER_ENTRY_BEFORE_TARGET":1}
    assert report["samples"][0]["reference"]["entry_trigger"]=="10.10"
    assert report["execution_authorized"] is False


def test_adapted_plan_target_and_entry_same_receipt_not_success():
    s=AdaptedPlanReview()
    sample_plan(s)
    s.prepare()
    s.observe("TEST",at(1),D("10.32"),D("10.33"),at(1.1).isoformat())
    assert s.report()["statuses"]=={"TARGET_AND_ENTRY_SAME_RECEIPT":1}


def snapshot(finding):
    return dict(policy="POSITION_STRATEGY_OBSERVATION_V1",authority="OBSERVATION_ONLY",
        quote_fresh=True,original_invalidation_observed=False,finding=finding,
        bid="9.95",ask="9.96",average_entry="10",existing_stop="9.70",
        current_structures=[dict(strategy="RECLAIM",episode="one",state="DETECTED",
            bid_confirmed=True,tighter_structure_observed=True,structural_stop="9.80",trigger="9.90")])


def test_defensive_marks_require_strict_receipts_and_never_change_stop():
    interval=dict(end=at(20).isoformat(),next_fill_side="SELL",next_fill_vwap="9.70")
    s=snapshot("TIGHTER_STRUCTURE_OBSERVED")
    defense.consider(interval,s,at(2))
    defense.consider(interval,snapshot("NO_CURRENT_CONTINUATION_EVIDENCE"),at(3))
    defense.observe(interval,at(4),D("9.95"),D("9.96"),at(4.1).isoformat())
    defense.observe(interval,at(5),D("9.79"),D("9.80"),at(20).isoformat())
    defense.observe(interval,at(6),D("9.78"),D("9.79"),at(6.1).isoformat())
    defense.finish(interval)
    replays=interval["defensive_reference_replays"]
    assert replays["TIGHTER_BELOW_ENTRY:RECLAIM"]["first_mark"]["source_timestamp"]==at(6).isoformat()
    assert replays["NO_CONTINUATION"]["first_mark"]["source_timestamp"]==at(4).isoformat()
    assert replays["TIGHTER_BELOW_ENTRY:RECLAIM"]["comparison"]=="HIGHER_MARK"
    assert s["existing_stop"]=="9.70"


def test_defensive_invalid_quote_and_stop_loosening_excluded():
    interval={}
    s=snapshot("TIGHTER_STRUCTURE_OBSERVED")
    s["current_structures"][0]["structural_stop"]="9.60"
    defense.consider(interval,s,at(2))
    s=snapshot("NO_CURRENT_CONTINUATION_EVIDENCE")
    s["quote_fresh"]=False
    defense.consider(interval,s,at(3))
    assert interval=={}


def test_exit_allocation_reconciles_actual_runner():
    cycle=dict(lifecycle_id="verified",symbol="TEST",orders=[])
    for side,reason,q,seconds in (("BUY","ENTRY",182,1),("SELL","FIRST_TARGET",91,2),
                                  ("SELL","PROFIT_HARVEST_1",45,3),("SELL","SECOND_TARGET",45,4),
                                  ("SELL","STOP",1,5)):
        cycle["orders"].append(dict(side=side,reason=reason,symbol="TEST",filled_quantity=str(q),
            fills=[dict(time=at(seconds).isoformat(),quantity=str(q),price="10")]))
    inventory=build_inventory_replay(cycle)
    result=review_allocations(dict(timelines=[cycle]),[dict(lifecycle_id="verified",
        status="CLOSED",inventory_replay=inventory)])
    r=result["lifecycles"][0]
    assert r["pre_first_stop_quantity"]=="1" and r["final_quantity"]=="0"
    assert r["target_and_harvest_both_filled"] is True


def crypto_snapshot(time, count, net):
    return dict(scope="READ_ONLY_CRYPTO_MONITOR_V1",independent_wallets=True,orders_sent=0,
        provider_requests=0,checked_at=at(time).isoformat(),engines=[dict(id="test",strategy="A",
            label="A",live_trading_enabled=False,process_liveness_verified=True,container_running=False,
            capture_error="NATIVE_PermissionError",closed_trades=count,closed_lifecycle_net_usd=net,
            closed=[],closed_exit_reasons=[dict(reason="stop_loss",count=count,net_usd=net)])])


def test_crypto_aggregate_delta_does_not_invent_trade_identity():
    result=crypto_review(crypto_snapshot(2,21,"-11"),crypto_snapshot(1,20,"-10"))
    e=result["wallets"][0]
    assert e["status"]=="STOPPED_WITH_CAPTURE_ERROR"
    assert e["closed_trade_evidence"]=="UNVERIFIED_OR_INCOMPLETE"
    assert e["snapshot_delta"] is None
    assert e["reported_aggregate_delta"]["net_usd_difference"]=="-1"
    assert result["execution_authorized"] is False


def test_adapted_review_in_closed_session_and_rejection_evidence(tmp_path):
    import json,sqlite3
    from tests.composition.test_pr163_scalper_fill_audit import fixture
    from tools.atlas_pr163_strategy_review import review
    root,ledger,_=fixture(tmp_path)
    p=root/"db"/"forward-capture.sqlite3"
    d,candidate_comp,proposal=observation(0)
    proposal.update(strict_ready=True,reasons=[],adapted_plan=dict(
        schema="ADAPTED_ENTRY_PLAN_OBSERVATION_V1",authority="OBSERVATION_ONLY",
        signal_timestamp=at().isoformat(),entry_trigger="10.10",comparison_trigger="10.08",
        adapted_stop="9.90",targets=["10.30","10.50"],risk_per_share=".20"))
    with sqlite3.connect(p) as db:
        db.execute("CREATE TABLE capture_records(record_type,symbol,timestamp,payload_json)")
        db.executemany("INSERT INTO capture_records VALUES (?,?,?,?)",[
            ("DECISION","UNTRADED",at().isoformat(),json.dumps(d)),
            ("EXECUTION_GATE_DECISION","UNTRADED",at().isoformat(),json.dumps(dict(
                final_reason="ORDER_REJECTED",gates=[dict(gate="test_gate",passed=False,observed="recorded")]))),
        ])
    journal=root/"localappdata"/"AtlasResearch"/"daily-research-fixture"/"journal"
    journal.mkdir(parents=True)
    file=journal/"events-00001.jsonl"
    file.write_text("\n".join(json.dumps(dict(kind="MARKET_EVENT",payload=dict(
        event_type="QUOTE",symbol="UNTRADED",timestamp=at(t).isoformat(),
        received_timestamp=at(t+.1).isoformat(),payload=dict(bid=bid,ask=ask))))
        for t,bid,ask in [(1,"10.11","10.12"),(2,"10.31","10.32")]),encoding="utf-8")
    before={x:x.read_bytes() for x in (ledger,p,file)}
    report=review(root)
    assert report["trigger_followthrough"]["adapted_plan_review"]["statuses"]=={
        "TARGET_MARK_AFTER_ENTRY_BEFORE_STOP":1}
    assert report["warrior_entry_diagnostics"]["order_rejection_review"]["by_symbol"]=={"UNTRADED":1}
    assert report["market_evidence"]["structural_study_quote_events"]==2
    assert all(x.read_bytes()==data for x,data in before.items())

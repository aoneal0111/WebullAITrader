"""Offline stale quote trace: strict prior receipt and no inferred execution."""
import json
import sqlite3

from tools.atlas_pr163_stale_quote_lineage import StaleQuoteLineage
from tools.atlas_pr163_strategy_review import review
from tests.composition.test_pr163_scalper_fill_audit import fixture
from tests.composition.test_pr163_trigger_followthrough import at, observation
from decimal import Decimal as D


def add(trace, symbol, cutoff=10, source=0, bid="10", ask="10.01"):
    comp=dict(bid=bid,ask=ask)
    trace.consider(symbol,dict(observation=comp),comp,at(cutoff),at(source))


def observed(trace, symbol, source, receipt, bid="10", ask="10.01"):
    trace.observe(symbol,at(source),D(bid),D(ask),None if receipt is None else at(receipt).isoformat())


def test_deduplication_and_newer_prior_receipt():
    trace=StaleQuoteLineage()
    add(trace,"A")
    add(trace,"A")
    trace.prepare()
    observed(trace,"A",0,.1)
    observed(trace,"A",8.5,8.6,bid="10.02",ask="10.03")
    observed(trace,"A",9.5,10)  # receipt at cutoff is excluded
    observed(trace,"A",9.8,11)
    observed(trace,"A",9.9,None)
    observed(trace,"A",10,10)
    result=trace.report()
    assert result["distinct_decisions"]==1
    assert result["statuses"]=={"FRESHER_CAUSAL_JOURNAL_QUOTE":1}
    assert result["proposal_observations_by_status"]=={"FRESHER_CAUSAL_JOURNAL_QUOTE":2}
    sample=result["samples"][0]
    assert sample["observed_original"] is True
    assert sample["late_or_invalid_receipts"]==3
    assert sample["latest_newer_quote"]["source_age_seconds"]==1.5


def test_missing_original_newer_stale_and_ambiguity_are_distinct():
    trace=StaleQuoteLineage()
    for symbol in ("A","B","C","D","E"):
        add(trace,symbol)
    add(trace,"E",bid="11",ask="11.01")
    trace.prepare()
    observed(trace,"A",0,.1)
    observed(trace,"B",3,3.1)
    observed(trace,"C",9,9.1)
    observed(trace,"C",9,9.2,bid="10.02",ask="10.03")
    assert trace.report()["statuses"]=={
        "ONLY_ORIGINAL_QUOTE_OBSERVED":1,
        "NEWER_BUT_STILL_STALE_JOURNAL_QUOTE":1,
        "AMBIGUOUS_NEWER_SOURCE_TIMESTAMP":1,
        "NO_VERIFIED_ORIGINAL_OR_NEWER_QUOTE":1,
        "AMBIGUOUS_DECISION_EVIDENCE":1}


def test_bound_disables_partial_trace():
    import tools.atlas_pr163_stale_quote_lineage as module
    original=module.MAX_SAMPLES
    try:
        module.MAX_SAMPLES=1
        trace=StaleQuoteLineage()
        add(trace,"A",cutoff=121)
        assert trace.report()["excluded_proposal_observations"]=={"SOURCE_OLDER_THAN_TRACE_WINDOW":1}
        add(trace,"A")
        add(trace,"B")
        trace.prepare()
        assert trace.report()["status"]=="SAMPLE_BOUND_EXCEEDED"
        assert trace.report()["distinct_decisions"]==0
    finally:
        module.MAX_SAMPLES=original


def test_read_only_stale_only_symbol_is_included_in_journal_scan(tmp_path):
    root,ledger,_=fixture(tmp_path)
    capture=root/"db"/"forward-capture.sqlite3"
    decision,_,_=observation(10)
    decision["quote_timestamp"]=at(0).isoformat()
    with sqlite3.connect(capture) as db:
        db.execute("CREATE TABLE capture_records(record_type,symbol,timestamp,payload_json)")
        db.execute("INSERT INTO capture_records VALUES (?,?,?,?)",
            ("DECISION","UNTRADED",at(10).isoformat(),json.dumps(decision)))
    journal=root/"localappdata"/"AtlasResearch"/"daily-research-fixture"/"journal"
    journal.mkdir(parents=True)
    event=dict(kind="MARKET_EVENT",payload=dict(event_type="QUOTE",symbol="UNTRADED",
        timestamp=at(9).isoformat(),received_timestamp=at(9.1).isoformat(),
        payload=dict(bid="10.02",ask="10.03")))
    file=journal/"events-00001.jsonl"
    file.write_text(json.dumps(event),encoding="utf-8")
    before={p:p.read_bytes() for p in (ledger,capture,file)}
    result=review(root)
    trace=result["trigger_followthrough"]["stale_quote_lineage"]
    assert trace["statuses"]=={"FRESHER_CAUSAL_JOURNAL_QUOTE":1}
    assert result["trigger_followthrough"]["sample_count"]==0
    assert result["market_evidence"]["structural_study_quote_events"]==1
    assert result["execution_authorized"] is False
    assert all(p.read_bytes()==data for p,data in before.items())

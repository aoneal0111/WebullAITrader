"""Read-only evidence tests for native strategy review."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
import sqlite3

from tests.composition.test_pr163_scalper_fill_audit import fixture
from tools.atlas_pr163_strategy_review import review


def test_review_separates_actual_pnl_and_quote_context(tmp_path):
    root,ledger,_=fixture(tmp_path)
    with sqlite3.connect(ledger) as db:
        for key,raw in db.execute("SELECT order_id,payload FROM orders").fetchall():
            order=json.loads(raw)
            order["request"]["metadata"]["strategy_family"]="QUICK_SCALP_STREAM"
            order["fills"][0]["commission"]="0.01"
            if key=="s":
                order["fills"][0]["price"]="10.05"
                order["average_fill_price"]="10.05"
            db.execute("UPDATE orders SET payload=? WHERE order_id=?",(json.dumps(order),key))
    forward=root/"db"/"forward-capture.sqlite3"
    at=datetime(2026,12,28,14,30,tzinfo=UTC)
    with sqlite3.connect(forward) as db:
        db.execute("CREATE TABLE capture_records(record_type,symbol,timestamp,payload_json)")
        for kind,p in [
            ("EXECUTION_GATE_DECISION",{"final_reason":"AUTHORIZATION_OUTCOME_UNAVAILABLE",
             "setup":"MICRO_PULLBACK","entry_trigger":"10","gates":[]}),
            ("SHADOW_EVALUATION",{"reason_codes":["INSUFFICIENT_REMAINING_REWARD"]}),
        ]:
            db.execute("INSERT INTO capture_records VALUES (?,?,?,?)",(kind,"TEST",at.isoformat(),json.dumps(p)))
    journal=root/"localappdata"/"AtlasResearch"/"daily-research-fixture"/"journal"
    journal.mkdir(parents=True)
    events=[]
    for ms,bid,ask in [(-500,"9.80","9.90"),(20,"9.95","10.01"),(140,"10.10","10.11"),(200,"10.30","10.31")]:
        t=at+timedelta(milliseconds=ms)
        events.append(dict(kind="MARKET_EVENT",payload=dict(event_type="QUOTE",symbol="TEST",
            timestamp=t.isoformat(),payload=dict(bid=bid,ask=ask))))
    file=journal/"events-00001.jsonl"
    file.write_text("\n".join(map(json.dumps,events)),encoding="utf-8")
    originals={p:p.read_bytes() for p in (ledger,forward,file)}
    result=review(root)
    trade=result["trades"][0]
    assert trade["strategy_family"]=="QUICK_SCALP_STREAM"
    assert Decimal(trade["net_pnl"])==Decimal(".48")
    assert trade["evidence"]["holding_bid"]["count"]==2
    assert trade["evidence"]["post_exit_bid"]["max"]=="10.30"
    assert Decimal(trade["observed_bid_excursion_per_share"]["best"])==Decimal(".10")
    assert result["warrior_entry_diagnostics"]["contemporaneous_shadow_reasons"]=={"INSUFFICIENT_REMAINING_REWARD":1}
    assert result["by_strategy"][0]["wins"]==1
    assert result["execution_authorized"] is False
    assert result["policy_changes_applied"] is False
    assert all(p.read_bytes()==data for p,data in originals.items())


def test_review_does_not_invent_missing_commissions_or_market_data(tmp_path):
    root,_,_=fixture(tmp_path)
    result=review(root)
    assert result["trades"][0]["net_pnl"] is None
    assert result["trades"][0]["observed_bid_excursion_per_share"] is None
    assert result["by_strategy"][0]["known_net_pnl"] is None
    assert result["by_strategy"][0]["known_net_count"]==0
    assert result["warrior_entry_diagnostics"]["status"]=="UNAVAILABLE"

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


def test_review_counts_exact_prebridge_and_competition_evidence(tmp_path):
    root,_,_=fixture(tmp_path)
    forward=root/"db"/"forward-capture.sqlite3"
    at=datetime(2026,12,28,14,30,tzinfo=UTC).isoformat()
    with sqlite3.connect(forward) as db:
        db.execute("CREATE TABLE capture_records(record_type,symbol,timestamp,payload_json)")
        gate={"final_reason":"AUTHORIZATION_OUTCOME_UNAVAILABLE","gates":[
            {"gate":"prebridge_stage","passed":False,"observed":"WAIT_ADAPTIVE_OPPORTUNITY"},
            {"gate":"prebridge_reason","passed":False,"observed":"INSUFFICIENT_CURRENT_REWARD"}]}
        decision={"strategy_competition":{"result":"GEOMETRY_RANKED","candidates":[
            {"strategy":"MICRO_PULLBACK","technical_signal":True,"reasons":["ENTRY_PRICE_DISPLACED"],"selected":False},
            {"strategy":"FIRST_PULLBACK","technical_signal":True,"reasons":[],"selected":True}]}}
        db.executemany("INSERT INTO capture_records VALUES (?,?,?,?)",[
            ("EXECUTION_GATE_DECISION","TEST",at,json.dumps(gate)),
            ("DECISION","TEST",at,json.dumps(decision))])
    result=review(root,warrior_only=True)
    diagnostics=result["warrior_entry_diagnostics"]
    assert diagnostics["direct_prebridge_stages"]=={"WAIT_ADAPTIVE_OPPORTUNITY":1}
    assert diagnostics["direct_prebridge_reasons"]=={"INSUFFICIENT_CURRENT_REWARD":1}
    assert diagnostics["geometry_competitions"]=={"GEOMETRY_RANKED":1}
    assert diagnostics["competition_by_family"]["FIRST_PULLBACK"]["ranked_wins"]==1
    assert diagnostics["competition_by_family"]["MICRO_PULLBACK"]=={"proposals":1}
    assert diagnostics["competition_block_reasons_by_family"]=={
        "MICRO_PULLBACK":{"ENTRY_PRICE_DISPLACED":1}}
    assert result["execution_authorized"] is False


def test_position_observations_only_join_exact_closed_trade_and_interval(tmp_path):
    root,_,_=fixture(tmp_path)
    forward=root/"db"/"forward-capture.sqlite3"
    at=datetime(2026,12,28,14,30,tzinfo=UTC)
    with sqlite3.connect(forward) as db:
        db.execute("CREATE TABLE capture_records(record_type,symbol,timestamp,payload_json)")
        for lifecycle,ms in [("QUICK_SCALPER|TEST|x",20),("another",20),("QUICK_SCALPER|TEST|x",200)]:
            stamp=(at+timedelta(milliseconds=ms)).isoformat()
            position=dict(authority="OBSERVATION_ONLY",lifecycle_id=lifecycle,symbol="TEST",
                cutoff=stamp,finding="TIGHTER_STRUCTURE_OBSERVED",
                detector_coverage=[dict(strategy="FIRST_PULLBACK",state="DETECTED")],
                supportive_families=["FIRST_PULLBACK"],tighter_structure_families=["FIRST_PULLBACK"])
            db.execute("INSERT INTO capture_records VALUES (?,?,?,?)",
                ("DECISION","TEST",stamp,json.dumps({"position_strategy_observation":position})))
    before=forward.read_bytes()
    result=review(root)
    diag=result["warrior_entry_diagnostics"]
    assert diag["position_observations_matched_to_closed_lifecycle"]==1
    assert diag["position_observations_unmatched"]==2
    assert diag["open_position_detector_coverage"]["FIRST_PULLBACK"]=={"DETECTED":3}
    trade=result["trades"][0]
    assert trade["evidence"]["position_strategy_observations"]["count"]==1
    assert trade["timing_review"]["first_buy_to_last_sell_seconds"]==.14
    assert trade["timing_review"]["highest_holding_bid_minus_average_exit"] is None
    assert forward.read_bytes()==before


def test_baseline_includes_configured_families_without_inventing_returns(tmp_path):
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
    config=root/"experiment"/"experiment.json"
    config.parent.mkdir()
    families=[f"FAMILY_{i}" for i in range(26)]
    config.write_text(json.dumps(dict(scope="NATIVE_PAPER_EXPERIMENT_V4",trial_id="fixture",
        families={"WARRIOR_MOMENTUM":families,"QUICK_SCALPER":["QUICK_SCALP_STREAM"]})))
    before=config.read_bytes()
    result=review(root)["strategy_baseline"]
    assert result["configuration_status"]=="RECORDED_CONFIG_ONLY"
    assert result["configured_families_by_owner"]=={"WARRIOR_MOMENTUM":26,"QUICK_SCALPER":1}
    entries={(r["owner"],r["family"]):r for r in result["families"]}
    assert len(entries)==27
    for family in families:
        item=entries["WARRIOR_MOMENTUM",family]
        assert item["listed_in_recorded_config"] is True
        assert item["recorded_net_samples"]==0 and item["realized_win_rate"] is None
    item=entries["QUICK_SCALPER","QUICK_SCALP_STREAM"]
    assert item["recorded_net_samples"]==1
    assert Decimal(item["mean_recorded_net_pnl"])==Decimal(".48")
    assert item["net_profit_factor"] is None  # no measured losing sample
    assert result["execution_authorized"] is False
    assert result["policy_changes_applied"] is False and config.read_bytes()==before


def test_baseline_missing_config_and_commissions_do_not_create_zero_returns(tmp_path):
    root,_,_=fixture(tmp_path)
    result=review(root)["strategy_baseline"]
    assert result["configuration_status"]=="UNAVAILABLE"
    assert result["configured_families_by_owner"]=={}
    item=result["families"][0]
    assert item["listed_in_recorded_config"] is None
    assert item["verified_closed_lifecycles"]==1
    assert item["closed_without_recorded_net"]==1
    assert item["recorded_net_pnl"] is None and item["realized_win_rate"] is None
    config=root/"experiment"/"experiment.json"
    config.parent.mkdir()
    config.write_text(json.dumps(dict(scope="NATIVE_PAPER_EXPERIMENT_V4",
        families={"WARRIOR_MOMENTUM":["A","A"]})))
    result=review(root)["strategy_baseline"]
    assert result["configuration_status"]=="UNVERIFIED_CONFIG"
    assert result["configured_families_by_owner"]=={}


def test_entry_competition_distinguishes_geometry_from_strict_readiness(tmp_path):
    root,_,_=fixture(tmp_path)
    forward=root/"db"/"forward-capture.sqlite3"
    at=datetime(2026,12,28,14,30,tzinfo=UTC).isoformat()
    def candidate(family, strict, selected=False, reasons=None):
        return dict(strategy=family, technical_signal=True, strict_ready=strict,
                    selected=selected, reasons=reasons or [])
    competitions=[
        dict(result="GEOMETRY_RANKED",candidates=[
            candidate("A", True, True), candidate("A", True),
            candidate("B", True), candidate("C", False)]),
        dict(result="GEOMETRY_RANKED",candidates=[
            candidate("B", False, True), candidate("C", None)]),
        dict(result="TECHNICAL_FALLBACK",candidates=[
            candidate("D", False, True, ["WAIT"])]),
    ]
    with sqlite3.connect(forward) as db:
        db.execute("CREATE TABLE capture_records(record_type,symbol,timestamp,payload_json)")
        for comparison in competitions:
            db.execute("INSERT INTO capture_records VALUES (?,?,?,?)",
                ("DECISION","TEST",at,json.dumps({"strategy_competition":comparison})))
    report=review(root,warrior_only=True)["warrior_entry_diagnostics"]["entry_competition_readiness"]
    assert report["comparison_counts"] == {
        "MULTIPLE_GEOMETRY_ELIGIBLE_FAMILIES":2,
        "MULTIPLE_STRICT_READY_FAMILIES":1,
        "RANKED_WINNER_STRICT_READY":1,
        "RANKED_WINNER_TECHNICAL_ONLY":1,
        "NO_GEOMETRY_ELIGIBLE_FAMILY":1,
    }
    assert report["eligible_readiness_by_family"] == {
        "A":{"STRICT_READY":2}, "B":{"STRICT_READY":1,"TECHNICAL_ONLY":1},
        "C":{"TECHNICAL_ONLY":1,"READINESS_UNRECORDED":1},
    }

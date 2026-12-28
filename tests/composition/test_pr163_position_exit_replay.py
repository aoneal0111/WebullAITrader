"""Read-only structural-reference replay: no hindsight-selected marks or fills."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
import json
import sqlite3

from app.strategies.warrior_momentum.position_strategy_review import select_research_trail_reference
from tools.atlas_pr163_position_exit_replay import (
    consider_position_snapshot, observe_replay_quote, finish_replay, summarize_replays,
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

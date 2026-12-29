"""Exact observation capture does not recalculate or replace a plan."""
from datetime import UTC, datetime
from decimal import Decimal as D
from types import SimpleNamespace
import json
import sqlite3

from app.trade_intelligence.competition_capture import freeze_adapted_plan
from tools.atlas_pr163_strategy_review import review
from tests.composition.test_pr163_scalper_fill_audit import fixture


def plan():
    return SimpleNamespace(timestamp=datetime(2026,12,28,14,30,tzinfo=UTC),
        entry_trigger=D("10.01"),structural_entry_trigger=D("10.00"),
        structural_stop_price=D("9.92"),stop_price=D("9.89"),
        target_levels=[D("10.13"),D("10.25"),D("10.37")],risk_per_share=D(".12"))


def test_adapted_snapshot_preserves_exact_plan_without_mutation():
    p=plan()
    result=freeze_adapted_plan(p)
    assert result["authority"]=="OBSERVATION_ONLY"
    assert result["entry_trigger"]==D("10.01")
    assert result["comparison_trigger"]==D("10.00")
    assert result["structural_stop"]==D("9.92")
    assert result["adapted_stop"]==D("9.89")
    assert result["targets"]==(D("10.13"),D("10.25"),D("10.37"))
    assert result["risk_per_share"]==D(".12")
    assert len(p.target_levels)==3
    p.target_levels[0]=D("99")
    assert result["targets"][0]==D("10.13")
    p.structural_entry_trigger=None
    assert freeze_adapted_plan(p)["comparison_trigger"]==p.entry_trigger


def test_review_counts_recorded_and_legacy_plan_evidence_separately(tmp_path):
    root,_,_=fixture(tmp_path)
    db=root/"db"/"forward-capture.sqlite3"
    p=plan()
    candidates=[
        dict(strategy="A",technical_signal=True,reasons=[],selected=True,
             adapted_plan=freeze_adapted_plan(p)),
        dict(strategy="B",technical_signal=True,reasons=["WAIT"]),
        dict(strategy="C",technical_signal=False,reasons=["TECHNICAL_SIGNAL_UNAVAILABLE"])]
    payload=dict(strategy_competition=dict(result="GEOMETRY_RANKED",candidates=candidates))
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE capture_records(record_type,symbol,timestamp,payload_json)")
        connection.execute("INSERT INTO capture_records VALUES (?,?,?,?)",
            ("DECISION","TEST",p.timestamp.isoformat(),json.dumps(payload,default=str)))
    diagnostic=review(root,warrior_only=True)["warrior_entry_diagnostics"]["entry_competition_readiness"]
    assert diagnostic["adapted_plan_capture_counts"]=={
        "PLAN_EVIDENCE_RECORDED":1,"PLAN_EVIDENCE_UNAVAILABLE":1}


def test_missing_observational_plan_attributes_do_not_raise():
    assert freeze_adapted_plan(SimpleNamespace()) is None

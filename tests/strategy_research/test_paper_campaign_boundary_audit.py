"""Synthetic campaign-boundary audit regression, no runtime or broker access."""
import json
import sqlite3

import pytest

from app.strategy_research.paper_campaign_boundary_audit import audit


def fixture_db(tmp_path, *, environment="PAPER", active="current"):
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "paper-execution.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT);
            CREATE TABLE paper_campaigns(
              campaign_id TEXT PRIMARY KEY,status TEXT,started_at TEXT,
              ended_at TEXT,reason TEXT);
            CREATE TABLE orders(order_id TEXT PRIMARY KEY,payload TEXT);
        """)
        db.execute("INSERT INTO metadata VALUES('environment',?)", (environment,))
        db.execute("INSERT INTO metadata VALUES('active_campaign_id',?)", (active,))
        db.execute("INSERT INTO paper_campaigns VALUES('old','HISTORICAL','2026-09-01','2026-09-10','legacy')")
        db.execute("INSERT INTO paper_campaigns VALUES('current','ACTIVE','2026-11-01',NULL,'new')")
        entries = [
            ("oldstop", "old", "ACCEPTED", "SELL", "STOP", []),
            ("oldtarget", "old", "ACCEPTED", "SELL", "LIMIT", []),
            ("newfill", "current", "FILLED", "BUY", "LIMIT", [{"fill_id":"a"}]),
        ]
        for oid, cid, state, side, kind, fills in entries:
            payload = dict(order_id=oid, paper_campaign_id=cid, status=state,
                           request=dict(side=side, order_type=kind), fills=fills)
            db.execute("INSERT INTO orders VALUES(?,?)", (oid, json.dumps(payload)))
    return path


def test_historical_accepted_orders_not_confused_with_active(tmp_path):
    path = fixture_db(tmp_path)
    before = path.read_bytes()
    result = audit(path)
    assert path.read_bytes() == before
    assert result["source_orders"] == 3
    assert result["active_campaign_consistent"] is True
    by_role = {x["role"]: x for x in result["campaign_summaries"]}
    assert by_role["ACTIVE"]["accepted_orders"] == 0
    assert by_role["ACTIVE"]["orders_with_fills"] == 1
    assert by_role["HISTORICAL"]["accepted_orders"] == 2
    assert by_role["HISTORICAL"]["accepted_stops"] == 1
    assert by_role["HISTORICAL"]["accepted_limits"] == 1
    assert result["protective_exits_verified"] is False
    assert result["historical_accepted_orders_are_active_proof"] is False
    assert result["network_requests"] == result["orders_submitted"] == 0


def test_missing_file_does_not_create_database(tmp_path):
    path = tmp_path / "absent.sqlite3"
    with pytest.raises(ValueError, match="EXISTING_BOUNDED_LEDGER_REQUIRED"):
        audit(path)
    assert not path.exists()


def test_nonpaper_and_inconsistent_active_campaign_fail_closed(tmp_path):
    with pytest.raises(ValueError, match="PAPER_ENVIRONMENT_REQUIRED"):
        audit(fixture_db(tmp_path / "live", environment="LIVE"))


def test_mismatched_active_metadata_rejected(tmp_path):
    path = fixture_db(tmp_path)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE metadata SET value='old' WHERE key='active_campaign_id'")
    with pytest.raises(ValueError, match="INCONSISTENT_ACTIVE_CAMPAIGN_METADATA"):
        audit(path)


def test_unrecognized_order_campaign_rejected(tmp_path):
    path = fixture_db(tmp_path)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE orders SET payload=? WHERE order_id='newfill'",
                   (json.dumps(dict(paper_campaign_id="unknown", status="FILLED",
                                    request=dict(side="BUY", order_type="LIMIT"),
                                    fills=[])),))
    with pytest.raises(ValueError, match="UNKNOWN_ORDER_CAMPAIGN"):
        audit(path)

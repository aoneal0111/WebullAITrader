"""Internal simulator recovery preflight is read-only and fail closed."""
import json
import sqlite3

from app.paper_gateway.pr163_simulator_recovery_preflight import (
    inspect_simulator_recovery_preflight as inspect,
)


def make_legacy(tmp_path, *, active=0, historical=True, account="paper-account"):
    path = tmp_path / "paper.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
        CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE orders(order_id TEXT PRIMARY KEY,payload TEXT NOT NULL);
        CREATE TABLE paper_campaigns(campaign_id TEXT PRIMARY KEY,
            status TEXT NOT NULL,started_at TEXT NOT NULL,
            ended_at TEXT,reason TEXT NOT NULL);
        """)
        conn.executemany("INSERT INTO metadata VALUES (?,?)", [
            ("schema_version", "1"), ("environment", "PAPER"),
            ("account_id", account), ("active_campaign_id", "current"),
        ])
        conn.execute("INSERT INTO paper_campaigns VALUES ('current','ACTIVE','now',NULL,'test')")
        if active:
            entry = {"paper_campaign_id":"current","status":"ACCEPTED",
                     "filled_quantity":"0",
                     "request":{"symbol":"A","side":"BUY","order_type":"LIMIT",
                                "quantity":"1","strategy_lifecycle_id":"current"}}
            conn.execute("INSERT INTO orders VALUES ('active',?)", (json.dumps(entry),))
        if historical:
            entry = {"status":"ACCEPTED","filled_quantity":"0",
                     "request":{"symbol":"SECRET","side":"SELL","order_type":"STOP",
                                "quantity":"1","strategy_lifecycle_id":"prior"}}
            conn.execute("INSERT INTO orders VALUES ('historical',?)", (json.dumps(entry),))
    return path


def safe(report):
    assert report["operational_start_authorized"] is False
    assert report["paper_entries_authorized"] is False
    assert report["order_mutations_authorized"] is False
    assert report["merge_authorized"] is False
    assert report["missing_claim_history_backfilled"] is False
    assert report["historical_records_quarantined_from_recovery"] is True
    assert "SECRET" not in repr(report)
    return report


def test_legacy_historical_quarantined_and_preserved(tmp_path):
    path = make_legacy(tmp_path)
    before = path.read_bytes()
    result = safe(inspect(database_path=path))
    assert result["evidence_domain"] == "ATLAS_INTERNAL_PAPER_SIMULATOR"
    assert result["historical_nonterminal_orders"] == 1
    assert result["legacy_campaign_fallback_orders"] == 1
    assert result["stop_claim_schema_missing"] is True
    assert "HISTORICAL_SIMULATOR_RECORDS_QUARANTINED" in result["issues"]
    assert "STOP_CLAIM_SCHEMA_MISSING_HISTORICAL_CLAIMS_UNKNOWN" in result["issues"]
    assert path.read_bytes() == before


def test_active_working_entry_also_blocks(tmp_path):
    result = safe(inspect(database_path=make_legacy(tmp_path, active=1)))
    assert "ACTIVE_SIMULATOR_RECOVERY_EXPOSURE" in result["issues"]


def test_flat_empty_not_authorized(tmp_path):
    result = safe(inspect(database_path=make_legacy(tmp_path, historical=False)))
    assert "HISTORICAL_STOP_DISPATCH_PROVENANCE_UNATTESTED" in result["issues"]
    assert "OPERATIONAL_PAPER_RECOVERY_NOT_AUTHORIZED" in result["issues"]


def test_wrong_identity_does_not_convert_into_webull_authority(tmp_path):
    result = safe(inspect(database_path=make_legacy(tmp_path, account="broker-account")))
    assert "SIMULATOR_IDENTITY_UNVERIFIED" in result["issues"]
    assert result["broker_order_lookup_required_for_simulator"] is False


def test_missing_schema_reports_fail_closed(tmp_path):
    result = safe(inspect(database_path=tmp_path / "missing.sqlite3"))
    assert "SIMULATOR_LEDGER_INVALID_OR_INCOMPLETE" in result["issues"]


def test_no_gateway_runtime_or_mutation_import():
    from pathlib import Path
    source = Path("app/paper_gateway/pr163_simulator_recovery_preflight.py").read_text()
    for bad in ("DurablePaperExecutionStore(", "INSERT INTO", "UPDATE ", "DELETE FROM",
                "place_order(", "cancel_order(", "dispatch_submit(", ".post("):
        assert bad not in source

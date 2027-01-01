"""Regression coverage for isolated Warrior STOP claim SQLite inspector."""
import sqlite3
from pathlib import Path

from app.paper_gateway.pr163_stop_store_readonly import (
    inspect_warrior_paper_store_readonly,
)


def store(tmp_path, *, account="paper-a", active=True, claims=(), orders=0):
    path = tmp_path / "warrior.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE orders(order_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE paper_campaigns(
              campaign_id TEXT PRIMARY KEY, status TEXT NOT NULL,
              started_at TEXT NOT NULL, ended_at TEXT, reason TEXT NOT NULL
            );
            CREATE TABLE protective_stop_intents(
              campaign_id TEXT NOT NULL, lifecycle_id TEXT NOT NULL,
              symbol TEXT NOT NULL, role TEXT NOT NULL, claimed_at TEXT NOT NULL,
              PRIMARY KEY(campaign_id,lifecycle_id,symbol,role)
            );
            INSERT INTO metadata VALUES('schema_version','1');
            INSERT INTO metadata VALUES('environment','PAPER');
            INSERT INTO paper_campaigns VALUES('active','ACTIVE','time',NULL,'ok');
            INSERT INTO paper_campaigns VALUES('old','ENDED','time','time','ok');
        """)
        db.execute("INSERT INTO metadata VALUES('account_id',?)", (account,))
        if active:
            db.execute("INSERT INTO metadata VALUES('active_campaign_id','active')")
        for index, campaign in enumerate(claims):
            db.execute(
                "INSERT INTO protective_stop_intents VALUES(?,?,?,?,?)",
                (campaign, f"private-life-{index}", "PRIVATE", "STOP", "time"),
            )
        for index in range(orders):
            db.execute("INSERT INTO orders VALUES(?,?)",
                       (f"private-order-{index}", '{"symbol":"PRIVATE"}'))
    return path


def safe(result):
    assert result["operational_start_authorized"] is False
    assert result["paper_entries_authorized"] is False
    assert result["order_mutations_authorized"] is False
    assert result["claims_reconciled_to_broker"] is False
    assert result["stop_coverage_verified"] is False
    assert "PRIVATE" not in repr(result)
    assert "private-life" not in repr(result)
    assert "paper-a" not in repr(result)
    return result


def test_empty_paper_store_never_proves_broker_absence(tmp_path):
    result = safe(inspect_warrior_paper_store_readonly(
        database_path=store(tmp_path), expected_account_id="paper-a"))
    assert result["store_identity_verified"] is True
    assert result["all_campaign_stop_claim_count"] == 0
    assert result["active_stop_claim_count"] == 0
    assert result["issues"] == (
        "PAPER_STOP_CLAIMS_ABSENT_NOT_BROKER_ATTESTATION",)


def test_active_and_historical_stop_claim_counts(tmp_path):
    path = store(tmp_path, claims=("active", "old", "active"), orders=4)
    original = path.read_bytes()
    result = safe(inspect_warrior_paper_store_readonly(
        database_path=path, expected_account_id="paper-a"))
    assert path.read_bytes() == original
    assert result["active_stop_claim_count"] == 2
    assert result["all_campaign_stop_claim_count"] == 3
    assert result["all_order_row_count"] == 4
    assert result["active_order_row_count"] is None
    assert result["issues"] == ("PAPER_STOP_CLAIMS_REQUIRE_BROKER_RECONCILIATION",)


def test_wrong_account_identity_never_discloses_account(tmp_path):
    result = safe(inspect_warrior_paper_store_readonly(
        database_path=store(tmp_path), expected_account_id="other-account"))
    assert result["issues"] == ("PAPER_STORE_ACCOUNT_BINDING_MISMATCH",)
    assert result["all_order_row_count"] is None


def test_missing_file_never_created(tmp_path):
    path = tmp_path / "missing.sqlite3"
    result = safe(inspect_warrior_paper_store_readonly(database_path=path))
    assert result["issues"] == ("PAPER_STORE_FILE_MISSING",)
    assert not path.exists()


def test_missing_active_campaign_can_still_report_historical_claims(tmp_path):
    result = safe(inspect_warrior_paper_store_readonly(
        database_path=store(tmp_path, active=False, claims=("old",))))
    assert result["active_campaign_present"] is False
    assert result["active_stop_claim_count"] == 0
    assert result["all_campaign_stop_claim_count"] == 1
    assert result["store_identity_verified"] is False


def test_invalid_schema_fails_closed(tmp_path):
    path = tmp_path / "malformed.sqlite3"
    sqlite3.connect(path).close()
    result = safe(inspect_warrior_paper_store_readonly(database_path=path))
    assert result["issues"] == ("PAPER_STORE_SCHEMA_UNVERIFIED",)


def test_record_bound_blocks_large_inventory(tmp_path):
    result = safe(inspect_warrior_paper_store_readonly(
        database_path=store(tmp_path, claims=("active", "old")),
        maximum_records=1))
    assert result["issues"] == ("PAPER_STORE_RECORD_BOUND_EXCEEDED",)


def test_no_mutation_or_operational_wiring():
    source = Path("app/paper_gateway/pr163_stop_store_readonly.py").read_text(encoding="utf-8")
    operational = Path("app/paper_gateway/durable_store.py").read_text(encoding="utf-8")
    assert "pr163_stop_store_readonly" not in operational
    assert "mode=ro" in source and "query_only=ON" in source
    for forbidden in ("INSERT INTO", "UPDATE ", "DELETE FROM", ".post(",
                      "claim_protective_stop_intent(", "reconcile_startup("):
        assert forbidden not in source

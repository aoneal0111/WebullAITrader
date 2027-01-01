"""Single PR163 batch has no implicit network or authorization."""
import json
import sqlite3
from app.paper_gateway.pr163_one_batch import collect_pr163_batch, _broker_report


def make_db(tmp_path):
    paper = tmp_path / "paper.sqlite3"
    with sqlite3.connect(paper) as db:
        db.executescript("""
        CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE orders(order_id TEXT PRIMARY KEY,payload TEXT NOT NULL);
        CREATE TABLE paper_campaigns(campaign_id TEXT PRIMARY KEY,status TEXT,started_at TEXT,ended_at TEXT,reason TEXT);
        """)
        db.executemany("INSERT INTO metadata VALUES (?,?)", [
            ("schema_version","1"),("environment","PAPER"),
            ("account_id","fake"),("active_campaign_id","a"),
        ])
    journal = tmp_path / "journal.sqlite3"
    with sqlite3.connect(journal) as db:
        db.executescript("""
        CREATE TABLE execution_metadata(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE mutations(
            mutation_id TEXT, operation TEXT, client_order_id TEXT,
            authorization_id TEXT, request_json TEXT, state TEXT,
            created_at TEXT, updated_at TEXT, broker_order_id TEXT,
            schema_version TEXT
        );
        INSERT INTO execution_metadata VALUES ('schema_version','1');
        """)
    return paper, journal


def blocked(result):
    assert result["operational_start_authorized"] is False
    assert result["paper_entries_authorized"] is False
    assert result["live_trading_enabled"] is False
    assert result["order_mutations_authorized"] is False
    assert result["merge_authorized"] is False


def test_local_only_does_not_construct_broker(tmp_path):
    paper, journal = make_db(tmp_path)
    before = paper.read_bytes()
    def forbidden(**kwargs):
        raise AssertionError("Broker must not be constructed")
    report = collect_pr163_batch(
        paper_db=paper, journal_db=journal, environ={},
        client_factory=forbidden,
    )
    blocked(report)
    assert report["broker"]["mode"] == "BROKER_NOT_REQUESTED"
    assert paper.read_bytes() == before
    assert "BROKER_OBSERVATION_MISSING" in report["readiness"]["issues"]


def test_live_environment_rejected_before_factory():
    env = {
        "WEBULL_TRADING_ENVIRONMENT": "LIVE",
        "WEBULL_TRADING_API_BASE_URL": "https://api.webull.com",
        "LIVE_TRADING_ENABLED": "true",
    }
    def forbidden(**kwargs):
        raise AssertionError("Cannot construct live broker")
    result = _broker_report(connect_readonly=True, environ=env, client_factory=forbidden)
    assert result["issues"] == ("PAPER_SANDBOX_SCOPE_UNVERIFIED",)


def test_missing_credentials_never_calls_sdk():
    result = _broker_report(connect_readonly=True, environ={
        "WEBULL_TRADING_ENVIRONMENT":"PAPER",
        "WEBULL_TRADING_API_BASE_URL":"https://api.sandbox.webull.com",
    })
    assert result["issues"] == ("BROKER_IDENTITY_INCOMPLETE",)


def test_partial_scoped_identity_blocked():
    report = _broker_report(connect_readonly=True, environ={
        "WEBULL_TRADING_ACCOUNT_ID":"fake",
    })
    assert report["issues"] == ("PARTIAL_SCOPED_IDENTITY",)


def test_no_trading_mutation_code():
    from pathlib import Path
    content = Path("app/paper_gateway/pr163_one_batch.py").read_text()
    for forbidden in ("place_order(", "cancel_order(", "dispatch_submit(", ".post(", "DurablePaperExecutionStore(", "CREATE TABLE"):
        assert forbidden not in content

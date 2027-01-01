"""Bounded historical order detail must never authorize or mutate."""
import json
import sqlite3

from app.webull.pr163_historical_detail_readonly import (
    inspect_historical_sell_details_readonly as inspect,
)

SANDBOX = "https://api.sandbox.webull.com"


def make_db(tmp_path, *, account="sandbox", ids=("Stop01", "Limit02")):
    path = tmp_path / "paper.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript("""
        CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE orders(order_id TEXT PRIMARY KEY,payload TEXT NOT NULL);
        """)
        db.executemany("INSERT INTO metadata VALUES (?,?)", [
            ("schema_version", "1"), ("environment", "PAPER"),
            ("account_id", account), ("active_campaign_id", "active"),
        ])
        for i, (client_id, kind) in enumerate(zip(ids, ("STOP", "LIMIT"))):
            item = {
                "paper_campaign_id": "old", "status": "ACCEPTED",
                "request": {"side": "SELL", "order_type": kind,
                            "client_order_id": client_id},
            }
            db.execute("INSERT INTO orders VALUES (?,?)", (str(i), json.dumps(item)))
    return path


def check(report):
    for key in ("historical_orders_reconciled", "broker_inventory_authoritative",
                "order_status_freshness_verified", "stop_coverage_verified",
                "operational_start_authorized", "paper_entries_authorized",
                "order_mutations_authorized"):
        assert report[key] is False
    return report


class NoNetwork:
    def __getattr__(self, key):
        raise AssertionError("SDK must not be used")


def test_account_mismatch_fails_before_network(tmp_path):
    path = make_db(tmp_path)
    r = check(inspect(database_path=path, endpoint=SANDBOX, environment="PAPER",
                      account_id="different", trade_client=NoNetwork()))
    assert r["issues"] == ("PAPER_STORE_ACCOUNT_BINDING_UNVERIFIED",)


def test_live_endpoint_fails_before_network(tmp_path):
    path = make_db(tmp_path)
    r = check(inspect(database_path=path, endpoint="https://api.webull.com",
                      environment="LIVE", account_id="sandbox", trade_client=NoNetwork()))
    assert r["issues"] == ("SANDBOX_SCOPE_UNVERIFIED",)


def test_invalid_client_ids_blocked_before_network(tmp_path):
    path = make_db(tmp_path, ids=("unsafe-id", "Limit02"))
    r = check(inspect(database_path=path, endpoint=SANDBOX,
                      environment="PAPER", account_id="sandbox", trade_client=NoNetwork()))
    assert r["issues"] == ("HISTORICAL_CLIENT_ORDER_IDS_UNVERIFIED",)


def test_missing_sdk_get_is_non_authorizing(tmp_path):
    path = make_db(tmp_path)
    r = check(inspect(database_path=path, endpoint=SANDBOX, environment="PAPER",
                      account_id="sandbox", trade_client=NoNetwork()))
    assert r["issues"] == ("SDK_READ_ONLY_GET_MISSING",)


def test_no_order_mutation_source():
    from pathlib import Path
    s = Path("app/webull/pr163_historical_detail_readonly.py").read_text()
    for forbidden in ("place_order(", "cancel_order(", ".post(", "dispatch_submit(", "INSERT INTO", "UPDATE orders"):
        assert forbidden not in s

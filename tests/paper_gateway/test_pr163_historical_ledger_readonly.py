"""PR163 ledger aggregation is query-only and never authorizes trading."""
import json
import sqlite3

from app.paper_gateway.pr163_historical_ledger_readonly import (
    inspect_historical_paper_ledger_readonly as inspect,
)


def make_db(tmp_path, records, active="a"):
    path = tmp_path / "paper.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            CREATE TABLE orders(order_id TEXT PRIMARY KEY,payload TEXT NOT NULL);
        """)
        db.executemany("INSERT INTO metadata VALUES (?,?)", (
            ("schema_version", "1"), ("environment", "PAPER"),
            ("active_campaign_id", active),
        ))
        for i, item in enumerate(records):
            db.execute("INSERT INTO orders VALUES (?,?)", (str(i), json.dumps(item)))
    return path


def row(campaign, side, kind, status, quantity="10", filled="0",
        symbol="X", lifecycle="L"):
    return {
        "paper_campaign_id": campaign,
        "status": status,
        "filled_quantity": filled,
        "request": {"symbol": symbol, "side": side, "order_type": kind,
                    "strategy_lifecycle_id": lifecycle, "quantity": quantity},
    }


def assert_blocked(report):
    assert report["broker_inventory_authoritative"] is False
    assert report["historical_obligations_reconciled"] is False
    assert report["stop_claim_history_reconstructed"] is False
    assert report["operational_start_authorized"] is False
    assert report["paper_entries_authorized"] is False
    assert report["order_mutations_authorized"] is False
    return report


def test_mixed_historical_stop_and_limit_distinct_lifecycles(tmp_path):
    path = make_db(tmp_path, [
        row("a", "BUY", "MARKET", "FILLED", filled="10"),
        row("a", "SELL", "MARKET", "FILLED", filled="10"),
        row("old", "BUY", "MARKET", "FILLED", filled="10", symbol="X"),
        row("old", "SELL", "STOP", "ACCEPTED", symbol="X"),
        row("old", "BUY", "MARKET", "FILLED", filled="10", symbol="Y"),
        row("old", "SELL", "LIMIT", "ACCEPTED", symbol="Y"),
    ])
    before = path.read_bytes()
    report = assert_blocked(inspect(database_path=path))
    assert report["active_order_count"] == 2
    assert report["active_nonterminal_count"] == 0
    assert report["active_positive_balance_count"] == 0
    assert report["historical_positive_balance_count"] == 2
    assert report["historical_nonterminal_count"] == 2
    assert report["issues"] == ("HISTORICAL_SIMULATOR_ACCOUNTING_REQUIRES_LOCAL_DISPOSITION",)
    assert report["historical_open_sell_stop_count"] == 1
    assert report["historical_open_sell_limit_count"] == 1
    assert report["historical_open_with_positive_lifecycle_balance_count"] == 2
    assert before == path.read_bytes()
    assert "symbol" not in str(report).lower()
    assert "account_id" not in str(report).lower()


def test_invalid_row_does_not_create_false_flatness(tmp_path):
    path = make_db(tmp_path, [row("a", "BUY", "MARKET", "FILLED", filled="NaN")])
    report = assert_blocked(inspect(database_path=path))
    assert report["invalid_order_count"] == 1
    assert report["issues"] == ("PAPER_LEDGER_INVALID_ORDERS_REQUIRE_REVIEW",)


def test_empty_store_not_broker_attestation(tmp_path):
    report = assert_blocked(inspect(database_path=make_db(tmp_path, [])))
    assert report["issues"] == ("LOCAL_SIMULATOR_LEDGER_FLAT_NOT_RECOVERY_AUTHORIZATION",)


def test_missing_schema_fails_closed(tmp_path):
    path = tmp_path / "broken.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE orders(order_id TEXT)")
    report = assert_blocked(inspect(database_path=path))
    assert report["issues"] == ("PAPER_LEDGER_SCHEMA_UNVERIFIED",)


def test_missing_file_and_invalid_bound_fail_closed(tmp_path):
    assert_blocked(inspect(database_path=tmp_path / "missing.sqlite3"))
    assert assert_blocked(inspect(database_path=tmp_path, maximum_orders=0))["issues"] == ("PAPER_LEDGER_SCOPE_INVALID",)


def test_no_trading_or_gateway_imports():
    from pathlib import Path
    src = Path("app/paper_gateway/pr163_historical_ledger_readonly.py").read_text()
    for forbidden in ("DurablePaperExecutionStore(", "place_order(", "cancel_order(", ".post(", "CREATE TABLE", "INSERT INTO", "UPDATE orders"):
        assert forbidden not in src

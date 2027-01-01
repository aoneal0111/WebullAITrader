"""PR163 execution journal reader remains isolated, bounded, and non-mutating."""
import sqlite3
from pathlib import Path

from app.live_execution.pr163_journal_readonly import inspect_execution_journal_readonly


def make_journal(tmp_path, mutations=()):
    path = tmp_path / "execution.sqlite3"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE execution_metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE mutations(
          mutation_id TEXT PRIMARY KEY, operation TEXT NOT NULL,
          client_order_id TEXT NOT NULL, authorization_id TEXT NOT NULL,
          request_json TEXT, state TEXT NOT NULL,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
          broker_order_id TEXT, schema_version INTEGER NOT NULL,
          UNIQUE(operation, client_order_id)
        );
        INSERT INTO execution_metadata VALUES('schema_version','1');
    """)
    for i, (operation, state) in enumerate(mutations):
        con.execute(
            "INSERT INTO mutations VALUES(?,?,?,?,?,?,?,?,?,?)",
            (str(i), operation, "secret-order-" + str(i), "private-auth-" + str(i),
             '{"symbol":"PRIVATE"}', state, "time", "time", None, 1),
        )
    con.commit()
    con.close()
    return path


def assert_safe(report):
    assert report["operational_start_authorized"] is False
    assert report["paper_entries_authorized"] is False
    assert report["order_mutations_authorized"] is False
    assert report["broker_inventory_authoritative"] is False
    assert report["stop_coverage_verified"] is False
    assert report["journal_reconciled"] is False
    assert "secret-order" not in repr(report)
    assert "private-auth" not in repr(report)
    assert "PRIVATE" not in repr(report)
    return report


def test_empty_journal_observed_but_not_authoritative(tmp_path):
    report = assert_safe(inspect_execution_journal_readonly(
        database_path=make_journal(tmp_path)))
    assert report["mutation_count"] == 0
    assert report["pending_mutation_count"] == 0
    assert report["issues"] == ("JOURNAL_COUNTS_OBSERVED_NOT_BROKER_ATTESTATION",)


def test_pending_operations_reported_without_ids(tmp_path):
    path = make_journal(tmp_path, [
        ("SUBMIT", "ACKNOWLEDGED"),
        ("SUBMIT", "UNRESOLVED"),
        ("CANCEL", "DISPATCHING"),
        ("REPLACE", "AUTHORIZED"),
        ("REPLACE", "PREPARED"),
    ])
    before = path.read_bytes()
    report = assert_safe(inspect_execution_journal_readonly(database_path=path))
    assert path.read_bytes() == before
    assert report["mutation_count"] == 5
    assert report["pending_mutation_count"] == 4
    assert report["mutation_counts"]["SUBMIT"]["UNRESOLVED"] == 1
    assert report["mutation_counts"]["CANCEL"]["DISPATCHING"] == 1
    assert report["mutation_counts"]["REPLACE"]["AUTHORIZED"] == 1
    assert report["issues"] == (
        "UNRESOLVED_JOURNAL_MUTATIONS_REQUIRE_BROKER_RECONCILIATION",
    )


def test_invalid_category_refuses_complete_classification(tmp_path):
    path = make_journal(tmp_path, [("SUBMIT", "UNKNOWN")])
    report = assert_safe(inspect_execution_journal_readonly(database_path=path))
    assert report["issues"] == ("JOURNAL_MUTATION_CATEGORY_INVALID",)
    assert report["pending_mutation_count"] is None


def test_row_bound_fails_closed(tmp_path):
    path = make_journal(tmp_path, [
        ("SUBMIT", "AUTHORIZED"), ("CANCEL", "UNRESOLVED")
    ])
    report = assert_safe(inspect_execution_journal_readonly(
        database_path=path, maximum_rows=1))
    assert report["issues"] == ("JOURNAL_MUTATION_ROW_BOUND_EXCEEDED",)


def test_missing_file_not_created(tmp_path):
    path = tmp_path / "missing.sqlite3"
    report = assert_safe(inspect_execution_journal_readonly(database_path=path))
    assert report["issues"] == ("JOURNAL_FILE_MISSING_OR_UNSUPPORTED",)
    assert not path.exists()


def test_wrong_schema_not_accepted(tmp_path):
    path = tmp_path / "wrong.sqlite3"
    sqlite3.connect(path).close()
    report = assert_safe(inspect_execution_journal_readonly(database_path=path))
    assert report["issues"] == ("JOURNAL_MUTATIONS_SCHEMA_UNVERIFIED",)


def test_no_operational_imports_or_mutation_methods():
    source = Path("app/live_execution/pr163_journal_readonly.py").read_text(
        encoding="utf-8")
    for forbidden in ("reconcile_startup(", ".transition(", ".prepare(",
                      ".post(", "submit_order(", "cancel_order(", "replace_order("):
        assert forbidden not in source
    assert "mode=ro" in source
    assert "query_only=ON" in source

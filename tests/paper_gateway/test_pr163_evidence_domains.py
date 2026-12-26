"""No simulator evidence may be promoted to Webull brokerage proof."""
import sqlite3

from app.paper_gateway.pr163_evidence_domains import (
    INTERNAL_PAPER_ACCOUNT, inspect_paper_evidence_domain_readonly as inspect,
)


def make_store(tmp_path, account):
    path = tmp_path / "paper.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
        db.executemany("INSERT INTO metadata VALUES (?,?)", (
            ("schema_version", "1"), ("environment", "PAPER"),
            ("account_id", account), ("active_campaign_id", "campaign"),
        ))
    return path


def test_internal_account_matches_runtime_default():
    from app.paper_trading.command_composition import PAPER_ACCOUNT_ID
    assert INTERNAL_PAPER_ACCOUNT == PAPER_ACCOUNT_ID


def test_simulator_distinct_from_webull_and_never_authorizes(tmp_path):
    path = make_store(tmp_path, INTERNAL_PAPER_ACCOUNT)
    before = path.read_bytes()
    report = inspect(database_path=path, broker_account_id="broker-id")
    assert report["classification"] == "ATLAS_INTERNAL_PAPER_SIMULATOR"
    assert report["internal_simulator_account_verified"] is True
    assert report["webull_account_binding_verified"] is False
    assert report["broker_order_lookup_applicable_to_simulator"] is False
    assert report["operational_start_authorized"] is False
    assert report["paper_entries_authorized"] is False
    assert path.read_bytes() == before
    assert "broker-id" not in repr(report)


def test_account_match_is_not_broker_proof(tmp_path):
    report = inspect(database_path=make_store(tmp_path, "broker-id"),
                     broker_account_id="broker-id")
    assert report["classification"] == "BROKER_ACCOUNT_ID_MATCH_NOT_ATTESTATION"
    assert report["operational_start_authorized"] is False


def test_unrecognized_identity_remains_unverified(tmp_path):
    report = inspect(database_path=make_store(tmp_path, "third-account"),
                     broker_account_id="broker-id")
    assert report["classification"] == "UNVERIFIED"
    assert report["issues"] == ("UNKNOWN_PAPER_ACCOUNT_PROVENANCE",)


def test_missing_file_stays_blocked(tmp_path):
    report = inspect(database_path=tmp_path / "missing.sqlite3")
    assert report["internal_simulator_account_verified"] is False
    assert report["operational_start_authorized"] is False

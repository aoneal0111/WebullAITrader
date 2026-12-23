"""Verify disposable migration preserves original PAPER history and quarantine."""
import sqlite3

from app.paper_gateway.durable_store import DurablePaperExecutionStore
from app.paper_gateway.pr163_disposable_migration import (
    inspect_disposable_simulator_migration as inspect,
)


def make_store(tmp_path, *, remove_stop_schema=False):
    path = tmp_path / "source.sqlite3"
    durable = DurablePaperExecutionStore(path, account_id="paper-account")
    durable.close()
    if remove_stop_schema:
        with sqlite3.connect(path) as conn:
            conn.execute("DROP TABLE protective_stop_intents")
    return path


def safety(report):
    for name in ("original_store_modified", "historical_stop_protection_verified",
                 "missing_claim_history_reconstructed", "operational_start_authorized",
                 "paper_entries_authorized", "order_mutations_authorized",
                 "merge_authorized"):
        assert report[name] is False
    return report


def test_old_schema_initializes_only_disposable_copy(tmp_path):
    path = make_store(tmp_path, remove_stop_schema=True)
    before = path.read_bytes()
    result = safety(inspect(database_path=path))
    assert result["active_campaign_recovery_isolated"] is True
    assert result["temporary_copy_initialized"] is True
    assert result["source_stop_claim_schema_present"] is False
    assert result["disposable_stop_claim_schema_present"] is True
    assert result["source_evidence_preserved"] is True
    assert path.read_bytes() == before
    with sqlite3.connect(path) as conn:
        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='protective_stop_intents'"
        ).fetchone()


def test_current_schema_does_not_grant_history_attestation(tmp_path):
    path = make_store(tmp_path)
    result = safety(inspect(database_path=path))
    assert result["active_campaign_recovery_isolated"] is True
    assert result["historical_stop_protection_verified"] is False
    assert result["missing_claim_history_reconstructed"] is False


def test_missing_source_never_created(tmp_path):
    path = tmp_path / "missing.sqlite3"
    result = safety(inspect(database_path=path))
    assert result["active_campaign_recovery_isolated"] is False
    assert not path.exists()

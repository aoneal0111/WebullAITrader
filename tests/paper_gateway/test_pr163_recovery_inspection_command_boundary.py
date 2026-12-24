"""PR163 dedicated PAPER recovery command factory never issues mutation authority."""
import sqlite3
from contextlib import closing

import pytest

from app.paper_gateway.durable_store import DurablePaperExecutionStore
from app.paper_trading.recovery_inspection import (
    open_recovery_inspection_composition,
)


def disposable(tmp_path):
    folder = tmp_path / "atlas-pr163-recovery-verified"
    folder.mkdir()
    db = folder / "recovery.sqlite3"
    store = DurablePaperExecutionStore(db, account_id="paper-account")
    store.close()
    # Close the WAL writer before taking a byte-for-byte inspection snapshot.
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DROP TABLE protective_stop_intents")
    return db


def test_existing_legacy_stop_schema_is_not_migrated_or_changed(tmp_path):
    db = disposable(tmp_path)
    before = db.read_bytes()
    commands = open_recovery_inspection_composition(database_path=db)
    try:
        assert commands.gateway.order_mutations_enabled is False
        assert commands.durable_store.orders() == ()
        assert commands.durable_store.events() == ()
        with pytest.raises(RuntimeError, match="PAPER_GATEWAY_ORDER_MUTATIONS_DISABLED"):
            commands.gateway.reconcile_temporal_validity()
        with pytest.raises(RuntimeError, match="PAPER_GATEWAY_ORDER_MUTATIONS_DISABLED"):
            with commands.gateway._mutation():
                raise AssertionError("never entered mutation scope")
        with pytest.raises(sqlite3.OperationalError):
            commands.durable_store.start_new_paper_campaign(
                operation_key="not-authorized",
                campaign_id="new",
                started_at=__import__("datetime").datetime.now(
                    __import__("datetime").timezone.utc),
                reason="test",
            )
    finally:
        commands.close()
    assert db.read_bytes() == before
    with sqlite3.connect(db) as conn:
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='protective_stop_intents'"
        ).fetchone() is None


@pytest.mark.parametrize("invalid_name", [
    "paper-execution.sqlite3", "paper.sqlite3", "other.sqlite3",
])
def test_source_name_must_be_disposable_recovery(tmp_path, invalid_name):
    folder = tmp_path / "atlas-pr163-recovery-test"
    folder.mkdir()
    db = folder / invalid_name
    db.write_bytes(b"SQLite format 3\\x00")
    with pytest.raises(ValueError, match="PR163_EXISTING_DISPOSABLE_RECOVERY_STORE_REQUIRED"):
        open_recovery_inspection_composition(database_path=db)


def test_original_paper_database_location_rejected(tmp_path):
    db = tmp_path / "paper-execution.sqlite3"
    db.write_bytes(b"SQLite format 3\\x00")
    before = db.read_bytes()
    with pytest.raises(ValueError, match="PR163_EXISTING_DISPOSABLE_RECOVERY_STORE_REQUIRED"):
        open_recovery_inspection_composition(database_path=db)
    assert db.read_bytes() == before


def test_disposable_missing_file_and_invalid_header_blocked(tmp_path):
    folder = tmp_path / "atlas-pr163-recovery-test"
    folder.mkdir()
    db = folder / "recovery.sqlite3"
    with pytest.raises(ValueError, match="PR163_EXISTING_DISPOSABLE_RECOVERY_STORE_REQUIRED"):
        open_recovery_inspection_composition(database_path=db)
    db.write_bytes(b"not a sqlite file")
    with pytest.raises(ValueError, match="PR163_RECOVERY_SQLITE_HEADER_REQUIRED"):
        open_recovery_inspection_composition(database_path=db)


def test_symlinked_candidate_rejected(tmp_path):
    actual = disposable(tmp_path)
    alias = actual.parent / "recovery-alias.sqlite3"
    try:
        alias.symlink_to(actual)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation unavailable without Windows developer privileges")
    with pytest.raises(ValueError, match="PR163_EXISTING_DISPOSABLE_RECOVERY_STORE_REQUIRED"):
        open_recovery_inspection_composition(database_path=alias)

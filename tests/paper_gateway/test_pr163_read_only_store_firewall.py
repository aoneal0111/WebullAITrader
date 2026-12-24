"""PR163 strict read-only store proof for inspection-only PAPER recovery."""
import sqlite3
from contextlib import closing

import pytest

from app.paper_gateway.durable_store import DurablePaperExecutionStore
from app.paper_trading.command_composition import (
    create_paper_trading_command_composition,
)


def make_legacy_store(tmp_path):
    path = tmp_path / "paper.sqlite3"
    store = DurablePaperExecutionStore(path, account_id="paper-account")
    store.close()
    # SQLite connection context manager commits but does not close. In WAL
    # mode, its later finalization can checkpoint the database after the byte
    # snapshot and falsely attribute the header change to the read-only reader.
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DROP TABLE protective_stop_intents")
    return path


def test_inspection_composition_never_recreates_missing_stop_schema(tmp_path):
    path = make_legacy_store(tmp_path)
    original = path.read_bytes()
    commands = create_paper_trading_command_composition(
        persistence_path=str(path),
        order_mutations_enabled=False,
        store_read_only=True,
    )
    try:
        assert commands.gateway.order_mutations_enabled is False
        assert commands.durable_store.orders() == ()
        assert commands.durable_store.events() == ()
        with pytest.raises(sqlite3.OperationalError):
            commands.durable_store.start_new_paper_campaign(
                operation_key="should-not-write",
                campaign_id="nope",
                started_at=__import__("datetime").datetime.now(
                    __import__("datetime").timezone.utc
                ),
                reason="test",
            )
    finally:
        commands.close()
    assert path.read_bytes() == original
    with sqlite3.connect(path) as conn:
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='protective_stop_intents'"
        ).fetchone() is None


def test_read_only_inspection_missing_source_never_created(tmp_path):
    missing = tmp_path / "missing.sqlite3"
    with pytest.raises(ValueError, match="must already exist"):
        create_paper_trading_command_composition(
            persistence_path=str(missing),
            order_mutations_enabled=False,
            store_read_only=True,
        )
    assert not missing.exists()


def test_read_only_store_cannot_be_combined_with_mutating_gateway(tmp_path):
    path = tmp_path / "missing.sqlite3"
    with pytest.raises(ValueError, match="REQUIRES_DISABLED_MUTATIONS"):
        create_paper_trading_command_composition(
            persistence_path=str(path),
            order_mutations_enabled=True,
            store_read_only=True,
        )
    assert not path.exists()


def test_read_only_inspection_rejects_wrong_account_without_modifying_db(tmp_path):
    path = make_legacy_store(tmp_path)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="identity mismatch"):
        create_paper_trading_command_composition(
            persistence_path=str(path),
            account_id="not-paper-account",
            order_mutations_enabled=False,
            store_read_only=True,
        )
    assert path.read_bytes() == before

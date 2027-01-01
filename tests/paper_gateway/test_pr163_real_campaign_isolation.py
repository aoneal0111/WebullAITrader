"""Disposable-database proof that old PAPER orders never join active recovery."""
from datetime import datetime, timezone
from decimal import Decimal
import sqlite3

from app.paper_gateway.durable_store import DurablePaperExecutionStore
from app.strategies.warrior_momentum.autonomous_paper import AutonomousPaperExecutionBridge
from tests.test_support.session_clock import create_session_paper_composition


class Entry:
    symbol = "ISOLATION"
    entry_trigger = Decimal("10")
    lifecycle_id = "old-life"


def test_rollover_keeps_old_working_order_out_of_active_recovery(tmp_path):
    path = tmp_path / "disposable.sqlite3"
    first = create_session_paper_composition(persistence_path=str(path))
    first_campaign = first.durable_store.active_campaign_id
    bridge = AutonomousPaperExecutionBridge(
        first.trading_service, first.order_command_factory,
        order_book=first.order_book,
    )
    assert bridge.submit_entry(Entry(), 10, Decimal("50"))
    old_order_id = first.order_book.history()[0].order_id
    first.close()

    store = DurablePaperExecutionStore(path, account_id="paper-account")
    assert len(store.orders()) == 1
    new_campaign = store.start_new_paper_campaign(
        operation_key="explicit-disposable-isolation-test",
        campaign_id="fresh-campaign",
        started_at=datetime.now(timezone.utc),
        reason="fixture-isolation-test",
    )
    assert first_campaign != new_campaign
    assert store.active_campaign_id == "fresh-campaign"
    assert store.orders() == ()
    assert any(x.order_id == old_order_id for x in store.historical_orders())
    store.close()

    reopened = DurablePaperExecutionStore(path, account_id="paper-account")
    assert reopened.orders() == ()
    assert any(x.order_id == old_order_id for x in reopened.historical_orders())
    reopened.close()
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1


def test_legacy_paper_order_never_active_after_disposable_rollover(tmp_path):
    path = tmp_path / "disposable-legacy.sqlite3"
    first = create_session_paper_composition(persistence_path=str(path))
    bridge = AutonomousPaperExecutionBridge(
        first.trading_service, first.order_command_factory,
        order_book=first.order_book,
    )
    assert bridge.submit_entry(Entry(), 10, Decimal("50"))
    first.close()
    with sqlite3.connect(path) as db:
        row = db.execute("SELECT order_id,payload FROM orders").fetchone()
        import json
        data = json.loads(row[1])
        data.pop("paper_campaign_id", None)
        db.execute("UPDATE orders SET payload=? WHERE order_id=?", (json.dumps(data),row[0]))
    store = DurablePaperExecutionStore(path, account_id="paper-account")
    assert store.orders() == ()
    assert len(store.historical_orders()) == 1
    store.close()

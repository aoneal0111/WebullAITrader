"""PR163 restart proof: historical STOP and filled equity never enter active PAPER runtime.

Mutating setup is confined to a disposable tmp_path fixture. The restored
command graph is inspection-only; it cannot submit, cancel or replace orders.
"""
from datetime import datetime, timezone
from decimal import Decimal
import sqlite3

from app.market_data.models import MarketEvent, MarketEventType, QuotePayload
from app.paper_gateway.durable_store import DurablePaperExecutionStore
from app.strategies.warrior_momentum.autonomous_paper import AutonomousPaperExecutionBridge
from tests.test_support.session_clock import create_session_paper_composition, session_timestamp


class Entry:
    symbol = "HISTORY"
    entry_trigger = Decimal("10")
    lifecycle_id = "prior-stop-lifecycle"


def _quote():
    return MarketEvent(
        1, session_timestamp(1), "HISTORY", "test", MarketEventType.QUOTE,
        QuotePayload(Decimal("9.99"), Decimal("10"), Decimal("100"), Decimal("100")),
    )


def _order_rows(path):
    with sqlite3.connect(path) as db:
        return db.execute("SELECT order_id,payload FROM orders ORDER BY order_id").fetchall()


def test_historical_pending_stop_cannot_reenter_new_campaign_on_restart(tmp_path):
    path = tmp_path / "disposable-stop.sqlite3"
    original = create_session_paper_composition(
        persistence_path=str(path),
        position_average_cost_source=lambda _symbol: Decimal("10"),
        position_quantity_source=lambda _symbol: Decimal("10"),
    )
    bridge = AutonomousPaperExecutionBridge(
        original.trading_service, original.order_command_factory,
        order_book=original.order_book,
    )
    assert bridge.submit_entry(Entry(), 10, Decimal("50"))
    original.gateway.process_market_event(_quote())
    assert bridge.submit_exit("HISTORY", 10, Decimal("9.50"), "STOP")
    assert len(original.order_book.open_orders()) == 1
    old_orders = original.order_book.history()
    original.close()

    store = DurablePaperExecutionStore(path, account_id="paper-account")
    store.start_new_paper_campaign(
        operation_key="PR163_DISPOSABLE_TEST_ONLY",
        campaign_id="isolated-new-campaign",
        started_at=datetime.now(timezone.utc),
        reason="test-legacy-quarantine",
    )
    assert store.orders() == ()
    assert len(store.historical_orders()) == len(old_orders)
    store.close()
    rows_before = _order_rows(path)

    for _ in range(2):
        replayed = []
        inspection = create_session_paper_composition(
            persistence_path=str(path),
            order_mutations_enabled=False,
            event_sink=replayed.append,
        )
        try:
            assert inspection.gateway.order_mutations_enabled is False
            assert inspection.paper_campaign_id == "isolated-new-campaign"
            assert inspection.order_book.history() == ()
            assert inspection.order_book.open_orders() == ()
            assert inspection.durable_store.orders() == ()
            assert len(inspection.durable_store.historical_orders()) == len(old_orders)
            assert replayed == []
        finally:
            inspection.close()
        assert _order_rows(path) == rows_before


def test_real_gui_operational_launch_refuses_even_for_legacy_stop_fixture(tmp_path):
    from app.composition.desktop import create_desktop_composition
    import pytest
    path = tmp_path / "disposable-only.sqlite3"
    with pytest.raises(RuntimeError, match="OPERATIONAL_ATLAS_START_NOT_AUTHORIZED"):
        create_desktop_composition(
            operational_launcher=True, paper_persistence_path=path,
        )
    assert not path.exists()

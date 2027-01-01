"""PR163: startup BUY quarantine must fail closed against read-only PAPER gateway.

The seed order is synthetic, in disposable SQLite. No Webull or account state.
"""
from decimal import Decimal

from app.equity_overhaul.admission import (
    QualifiedEquityTradingService,
    production_policy,
)
from app.services.order_command_factory import OrderEntryCommand
from tests.test_support.session_clock import create_session_paper_composition


def _unqualified_buy(commands):
    request = commands.order_command_factory.create_placement_request(
        OrderEntryCommand(
            symbol="PMI", side="BUY", quantity=Decimal("25"),
            order_type="LIMIT", limit_price=Decimal("10"), stop_price=None,
            time_in_force="DAY",
            strategy_lifecycle_id="WARRIOR_MOMENTUM|PMI|startup",
            metadata={"source": "disposable-startup-fixture"},
        )
    )
    result = commands.trading_service.place_order(request)
    assert result.success


def test_startup_quarantine_fails_closed_with_readonly_gateway(tmp_path):
    path = tmp_path / "startup-quarantine.sqlite3"
    seed = create_session_paper_composition(persistence_path=path)
    try:
        _unqualified_buy(seed)
        assert len(seed.order_book.open_orders()) == 1
    finally:
        seed.close()

    recovered = create_session_paper_composition(
        persistence_path=path,
        order_mutations_enabled=False,
    )
    try:
        before = recovered.order_book.history()
        service = QualifiedEquityTradingService(
            recovered.trading_service, production_policy(),
        )
        quarantine_ok = service.quarantine_working_buys(
            recovered.order_book, recovered.order_command_factory,
        )
        # Rejected cancellation may be returned as a result or raised;
        # neither outcome can open entry readiness or erase the BUY.
        assert quarantine_ok is False
        assert recovered.order_book.history() == before
        assert len(recovered.order_book.open_orders()) == 1
    finally:
        recovered.close()
